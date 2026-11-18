/**
 * LogoService: the uploaded logo's files (ADR 0012).
 *
 * The browser draws the logo on a canvas and sends one PNG per LogoVariant (POST
 * /api/settings/logo, logo.controller.ts). This service:
 *
 *   - checks every file again (png-check.ts: structure, CRC, chunk allow-list, exact size, byte
 *     cap); one bad or missing file refuses the whole set with 400 `invalid_logo`, naming each
 *     variant;
 *   - stores the set under a fresh random id (32 hex digits; never a name the client chose):
 *     written to `<branding>/.tmp-<id>/` first, then renamed to `<branding>/<id>/` in one step,
 *     so a reader never sees half a set. `<branding>` is BRANDING_DIR: `<data>/branding`, or
 *     `data/branding` in a checkout (config/data-dir.ts). Folders it creates are owner-only on
 *     POSIX (0700, files 0600), as polder_sdk.paths.ensure_private_dir does; on Windows they
 *     inherit the user's ACL;
 *   - makes it the current logo through SettingsService.setLogo (row + audit row in one
 *     transaction), and only after that commit deletes every other set: one set is kept. A
 *     failed commit deletes the new set instead;
 *   - DELETE: back to the default logo, then the same clean-up;
 *   - serves only the current set's files (GET /api/branding/assets/:id/:variant.png); any
 *     other id is a 404. The current set is kept in memory (at most the sum of the per-variant
 *     caps, about 8 MB): an upload swaps in the files it just checked, a reset or a sweep
 *     empties the cache, and after a restart the first request reads the set from disk once,
 *     checks it again, and keeps it. A set that is no longer complete or valid on disk is
 *     forgotten (the default logo shows), so a request never reaches the disk twice for it;
 *   - at boot, forgets a stored id whose set is incomplete (the default logo shows) and removes
 *     leftovers of an interrupted upload.
 *
 * Uploads and resets run one at a time. Logs name ids and variants, never file contents.
 */

import { randomBytes } from 'node:crypto';
import { chmodSync, existsSync, mkdirSync, readdirSync, rmSync } from 'node:fs';
import { mkdir, readFile, rename, rm, writeFile } from 'node:fs/promises';
import { dirname, join } from 'node:path';

import { Inject, Injectable, Logger, OnApplicationBootstrap } from '@nestjs/common';
import {
  type AppSettingsResponse,
  type BrandingResponse,
  LOGO_ID_PATTERN,
  LOGO_VARIANTS,
  type LogoVariant,
} from '@polder-ai/shared-types';

import type { AccessActor } from '../access/access.types';
import { checkTheme } from '../common/palette';

import { checkLogoPng } from './png-check';

/** The current asset set, in memory. */
interface CachedSet {
  id: string;
  files: ReadonlyMap<LogoVariant, Buffer>;
}
import { SettingsException } from './settings.errors';
import { SettingsService } from './settings.service';

/** Injection token: the folder that holds the asset sets (config/data-dir.ts `brandingDir`). */
export const BRANDING_DIR = Symbol('BRANDING_DIR');

/** Owner-only, as polder_sdk.paths.PRIVATE_MODE. */
const PRIVATE_DIR_MODE = 0o700;
const PRIVATE_FILE_MODE = 0o600;
const TMP_PREFIX = '.tmp-';

/** The parts of a multer file this service reads (memory storage). */
export interface LogoUploadFile {
  fieldname: string;
  size: number;
  buffer: Buffer;
}

/** What FileFieldsInterceptor puts on the request: files by field name. */
export type LogoUploadFiles = Partial<Record<string, LogoUploadFile[]>>;

/** The file name of a variant inside its set. */
export function variantFile(variant: LogoVariant): string {
  return `${variant}.png`;
}

/** The URL path of a variant of the set `id`. */
export function assetPath(id: string, variant: LogoVariant): string {
  return `/api/branding/assets/${id}/${variantFile(variant)}`;
}

export function isLogoVariant(value: string): value is LogoVariant {
  return (LOGO_VARIANTS as readonly string[]).includes(value);
}

/**
 * Creates `path` and missing parents; on POSIX each folder it created gets mode 0700 whatever
 * the umask (polder_sdk.paths.ensure_private_dir). An existing folder is left as it is.
 */
export function ensurePrivateDir(path: string): void {
  const missing: string[] = [];
  for (let p = path; !existsSync(p); p = dirname(p)) {
    missing.push(p);
    if (dirname(p) === p) break;
  }
  mkdirSync(path, { recursive: true, mode: PRIVATE_DIR_MODE });
  if (process.platform !== 'win32') {
    for (const created of missing) chmodSync(created, PRIVATE_DIR_MODE);
  }
}

@Injectable()
export class LogoService implements OnApplicationBootstrap {
  private readonly logger = new Logger(LogoService.name);
  /** Tail of the upload/reset queue. */
  private queue: Promise<unknown> = Promise.resolve();
  /** The current set's files; null until an upload or the first request after a boot. */
  private cache: CachedSet | null = null;
  /** The disk read of the current set after a boot, shared by the requests that wait for it. */
  private loading: { id: string; done: Promise<CachedSet | null> } | null = null;

  constructor(
    @Inject(BRANDING_DIR) private readonly dir: string,
    private readonly settings: SettingsService,
  ) {}

  /** After every module's init, so SettingsService has read the stored id. */
  onApplicationBootstrap(): void {
    const id = this.settings.logoId();
    if (id !== null && !this.complete(id)) this.settings.forgetLogo(id);
    this.sweep(this.settings.logoId());
  }

  /** Checks, stores and applies an uploaded set; answers what GET /api/settings would. */
  async upload(
    files: LogoUploadFiles | undefined,
    actor: AccessActor,
  ): Promise<AppSettingsResponse> {
    if (this.settings.locked) throw SettingsException.locked();
    const pngs = checkedFiles(files);
    return this.serial(async () => {
      const id = randomBytes(16).toString('hex');
      const target = join(this.dir, id);
      await this.store(id, pngs);
      let result: AppSettingsResponse;
      try {
        result = await this.settings.setLogo(id, actor);
      } catch (err) {
        await rm(target, { recursive: true, force: true });
        throw err;
      }
      this.logger.log(`logo ${id} stored (${pngs.size} files)`);
      this.cache = { id, files: pngs };
      this.sweep(id);
      return result;
    });
  }

  /** Back to the default logo; answers what GET /api/settings would. */
  async reset(actor: AccessActor): Promise<AppSettingsResponse> {
    if (this.settings.locked) throw SettingsException.locked();
    return this.serial(async () => {
      const result = await this.settings.setLogo(null, actor);
      this.sweep(null);
      return result;
    });
  }

  /** The bytes of `variant` of the current set `id`, from memory; null for any other id. */
  async asset(id: string, variant: LogoVariant): Promise<Buffer | null> {
    if (!LOGO_ID_PATTERN.test(id) || id !== this.settings.logoId()) return null;
    const set = this.cache?.id === id ? this.cache : await this.load(id);
    return set?.files.get(variant) ?? null;
  }

  /** The set `id` from disk, once: concurrent requests share the read. */
  private load(id: string): Promise<CachedSet | null> {
    if (this.loading?.id !== id) {
      const done = this.readSet(id).finally(() => {
        if (this.loading?.done === done) this.loading = null;
      });
      this.loading = { id, done };
    }
    return this.loading.done;
  }

  /**
   * Reads and checks every file of the set `id`; caches it while `id` is still current. A
   * missing or invalid file makes the gateway forget the id: the default logo shows.
   */
  private async readSet(id: string): Promise<CachedSet | null> {
    const files = new Map<LogoVariant, Buffer>();
    try {
      for (const variant of LOGO_VARIANTS) {
        const buffer = await readFile(join(this.dir, id, variantFile(variant)));
        checkLogoPng(variant, buffer);
        files.set(variant, buffer);
      }
    } catch (err) {
      this.logger.warn(`logo ${id}: ${(err as Error).message.slice(0, 100)}`);
      this.settings.forgetLogo(id);
      return null;
    }
    // An upload or a reset may have come in meanwhile.
    if (this.settings.logoId() !== id) return null;
    this.cache = { id, files };
    return this.cache;
  }

  private serial<T>(task: () => Promise<T>): Promise<T> {
    const run = this.queue.then(task);
    this.queue = run.catch(() => undefined);
    return run;
  }

  /** Writes the set to a temporary folder, then renames it into place. */
  private async store(id: string, pngs: ReadonlyMap<LogoVariant, Buffer>): Promise<void> {
    ensurePrivateDir(this.dir);
    const tmp = join(this.dir, `${TMP_PREFIX}${id}`);
    try {
      await mkdir(tmp, { mode: PRIVATE_DIR_MODE });
      for (const [variant, buffer] of pngs) {
        // 'wx': a fresh file, never one that is already there.
        await writeFile(join(tmp, variantFile(variant)), buffer, {
          mode: PRIVATE_FILE_MODE,
          flag: 'wx',
        });
      }
      await rename(tmp, join(this.dir, id));
    } catch (err) {
      await rm(tmp, { recursive: true, force: true });
      throw err;
    }
  }

  /** True when every variant of the set `id` is on disk. */
  private complete(id: string): boolean {
    return LOGO_VARIANTS.every((v) => existsSync(join(this.dir, id, variantFile(v))));
  }

  /**
   * Removes every asset set but `keep`, and leftovers of interrupted uploads. Only names this
   * service creates are touched; a failure is a warning, never an error (the commit is done).
   */
  private sweep(keep: string | null): void {
    if (this.cache?.id !== keep) this.cache = null;
    let names: string[];
    try {
      names = readdirSync(this.dir);
    } catch (err) {
      if ((err as NodeJS.ErrnoException).code !== 'ENOENT') {
        this.logger.warn(`cannot list ${this.dir}: ${(err as Error).message}`);
      }
      return;
    }
    for (const name of names) {
      const ours = LOGO_ID_PATTERN.test(name) || name.startsWith(TMP_PREFIX);
      if (!ours || name === keep) continue;
      try {
        rmSync(join(this.dir, name), { recursive: true, force: true });
      } catch (err) {
        this.logger.warn(`cannot remove the old logo files ${name}: ${(err as Error).message}`);
      }
    }
  }
}

/** The PNG per variant of an upload, each checked; 400 `invalid_logo` naming every problem. */
export function checkedFiles(files: LogoUploadFiles | undefined): Map<LogoVariant, Buffer> {
  const pngs = new Map<LogoVariant, Buffer>();
  // A Map, not an object: a field name is client input.
  const errors = new Map<string, string>();
  for (const name of Object.keys(files ?? {})) {
    if (!isLogoVariant(name)) errors.set(name.slice(0, 32), 'is not a logo file');
  }
  for (const variant of LOGO_VARIANTS) {
    const list = files?.[variant] ?? [];
    if (list.length !== 1) {
      errors.set(variant, list.length === 0 ? 'is missing' : 'was sent more than once');
      continue;
    }
    const buffer = (list[0] as LogoUploadFile).buffer;
    try {
      checkLogoPng(variant, buffer);
      pngs.set(variant, buffer);
    } catch (err) {
      errors.set(variant, err instanceof Error ? err.message : 'is invalid');
    }
  }
  if (errors.size > 0) throw SettingsException.invalidLogo(Object.fromEntries(errors));
  return pngs;
}

/** One icon entry of a web app manifest. */
export interface ManifestIcon {
  src: string;
  sizes: string;
  type: string;
  purpose?: string;
}

/** The web app manifest (GET /api/branding/manifest.webmanifest) for the current branding. */
export function webManifest(branding: BrandingResponse): Record<string, unknown> {
  const light = checkTheme('light', branding.colors.light);
  const id = branding.logoId;
  const icons: ManifestIcon[] =
    id === undefined
      ? [
          { src: '/favicon.svg', sizes: 'any', type: 'image/svg+xml' },
          { src: '/apple-touch-icon.png', sizes: '180x180', type: 'image/png' },
        ]
      : [
          { src: assetPath(id, 'icon-192'), sizes: '192x192', type: 'image/png', purpose: 'any' },
          { src: assetPath(id, 'icon-512'), sizes: '512x512', type: 'image/png', purpose: 'any' },
          {
            src: assetPath(id, 'icon-maskable-512'),
            sizes: '512x512',
            type: 'image/png',
            purpose: 'maskable',
          },
        ];
  return {
    name: branding.productName,
    short_name: branding.productName,
    start_url: '/',
    scope: '/',
    display: 'standalone',
    background_color: light.neutrals.bg,
    theme_color: light.colors.accent,
    icons,
  };
}
