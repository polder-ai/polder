/**
 * SettingsService: the runtime settings of ADR 0011.
 *
 * Effective value of a key = its stored override (table `app_settings`) ?? polder.yaml ?? the
 * code default. The last two are already merged by the config loader (`branding`, `assistant`,
 * `language`, `projects.maxFileSizeMb`, `feedback.enabled`), so this service only layers the overrides on top.
 *
 *   - The overrides are read once at boot and kept in memory; every write goes through
 *     `update()`, which commits to the database first and then swaps the cache. One gateway
 *     process owns the database, so the cache cannot go stale; a row edited by hand takes
 *     effect on the next restart.
 *   - A stored row with an unknown key or a value that breaks its rule (a rule tightened in a
 *     later release) is skipped with a warning naming the key, never the value: the file
 *     default applies until an admin saves the key again.
 *   - `settings.locked: true` makes `update()` throw 409 `locked`; reads keep working.
 *   - A change to a brand color must leave that theme's palette above the WCAG 2.2 AA contrast
 *     of common/palette.ts (400 `invalid`, a field error per failing color, possibly one the
 *     body did not name: the neutrals follow the accent). polder.yaml values and stored rows
 *     are not gated; the settings page shows their contrast.
 *   - Every successful update writes one audit row to `access_audit_log` in the same
 *     transaction (target_type `settings`, action `settings.updated`, before/after snapshots of
 *     the changed keys). The access-admin change log lists role and import rows only, so these
 *     rows do not change its contract.
 *   - The uploaded logo (ADR 0012) is one more row, LOGO_SETTING_KEY, holding the asset id of
 *     the current set; it is not an AppSettingKey, so a PUT cannot name it. LogoService writes
 *     the files and then calls `setLogo()`, which commits the row and its audit row (same
 *     queue, same lock, same audit as `update()`); LogoService deletes the old set after that
 *     commit. The id shows in the snapshot and the public branding as `logoId`.
 *
 * The values are product branding, the assistant persona, the language, the largest upload
 * (`projects.maxFileSizeMb`, read per upload by ProjectsService and sent on to the filesystem
 * agent) and whether answers can be rated (`feedback.enabled`, FeedbackService): never question or answer text, nothing secret. The log names keys, not values.
 */

import { randomUUID } from 'node:crypto';
import { Inject, Injectable, Logger, OnModuleInit } from '@nestjs/common';
import { ConfigService } from '@nestjs/config';
import type {
  AppSettingKey,
  AppSettings,
  AppSettingsResponse,
  BrandingResponse,
} from '@polder-ai/shared-types';
import { APP_SETTING_KEYS, LOGO_ID_PATTERN } from '@polder-ai/shared-types';
import { Repository } from 'typeorm';

import type { AccessActor } from '../access/access.types';
import { contrastFieldErrors } from '../common/palette';
import type { PolderConfig } from '../config/configuration';
import { AccessAuditEntity } from '../persistence/entities/access-audit.entity';
import { AppSettingEntity } from '../persistence/entities/app-setting.entity';
import { APP_SETTING_REPOSITORY } from '../persistence/persistence.module';

import { SettingsException } from './settings.errors';
import {
  colorThemes,
  isAppSettingKey,
  SETTING_RULES,
  settingValue,
  withSetting,
} from './settings-rules';

/** Keys of internal rows in `app_settings` (AdminSessionService's `admin.sessionEpoch`). */
const INTERNAL_KEY_PREFIX = 'admin.';

/** The row of the uploaded logo: its asset id, JSON-encoded (ADR 0012's `branding.logo`). */
export const LOGO_SETTING_KEY = 'branding.logo';

/** Most keys one PUT may name: every key once. */
const MAX_KEYS_PER_UPDATE = APP_SETTING_KEYS.length;

@Injectable()
export class SettingsService implements OnModuleInit {
  private readonly logger = new Logger(SettingsService.name);
  /** polder.yaml merged with the code defaults. */
  private readonly defaults: AppSettings;
  /** Validated overrides by key. */
  private overrides = new Map<AppSettingKey, string>();
  private current: AppSettings;
  /** The uploaded logo's asset id; null: the default logo. */
  private logo: string | null = null;
  /** Tail of the update queue: one update at a time, so none is lost from the cache. */
  private updates: Promise<unknown> = Promise.resolve();
  readonly locked: boolean;

  constructor(
    cfg: ConfigService,
    @Inject(APP_SETTING_REPOSITORY) private readonly rows: Repository<AppSettingEntity>,
  ) {
    const branding = cfg.getOrThrow<PolderConfig['branding']>('branding');
    const assistant = cfg.getOrThrow<PolderConfig['assistant']>('assistant');
    this.defaults = {
      branding: structuredClone(branding),
      assistant: { name: assistant.name, gender: assistant.gender },
      language: cfg.getOrThrow<PolderConfig['language']>('language'),
      projects: {
        maxFileSizeMb: cfg.getOrThrow<PolderConfig['projects']>('projects').maxFileSizeMb,
      },
      feedback: { enabled: cfg.getOrThrow<PolderConfig['feedback']>('feedback').enabled },
    };
    this.current = this.defaults;
    this.locked = cfg.get<PolderConfig['settings']>('settings')?.locked === true;
  }

  async onModuleInit(): Promise<void> {
    await this.reload();
  }

  /** Reads the stored overrides again (boot; specs). */
  async reload(): Promise<void> {
    const overrides = new Map<AppSettingKey, string>();
    let logo: string | null = null;
    for (const row of await this.rows.find()) {
      // Internal rows (the admin revocation epoch) share the table; they are not settings.
      if (row.key.startsWith(INTERNAL_KEY_PREFIX)) continue;
      if (row.key === LOGO_SETTING_KEY) {
        logo = parseLogoId(row.value);
        if (logo === null) {
          this.logger.warn(`ignoring stored setting "${LOGO_SETTING_KEY}": not an asset id`);
        }
        continue;
      }
      if (!isAppSettingKey(row.key)) {
        this.logger.warn(`ignoring stored setting with unknown key "${row.key.slice(0, 64)}"`);
        continue;
      }
      try {
        overrides.set(row.key, SETTING_RULES[row.key](JSON.parse(row.value)));
      } catch {
        this.logger.warn(`ignoring stored setting "${row.key}": its value is no longer valid`);
      }
    }
    this.apply(overrides);
    this.logo = logo;
    if (overrides.size > 0) {
      this.logger.log(`runtime settings overridden: ${[...overrides.keys()].join(', ')}`);
    }
  }

  /** The effective settings: override ?? polder.yaml ?? code default. Synchronous and cheap. */
  effective(): AppSettings {
    return this.current;
  }

  /** The uploaded logo's asset id, or null while the default logo applies. */
  logoId(): string | null {
    return this.logo;
  }

  /** Whether `key` has a stored override (an admin saved it), rather than polder.yaml's value. */
  isOverridden(key: AppSettingKey): boolean {
    return this.overrides.has(key);
  }

  /** What GET /api/settings answers. */
  snapshot(): AppSettingsResponse {
    return {
      settings: structuredClone(this.current),
      overridden: APP_SETTING_KEYS.filter((k) => this.overrides.has(k)),
      locked: this.locked,
      ...(this.logo === null ? {} : { logoId: this.logo }),
    };
  }

  /** What the public GET /api/branding answers: no gender, no language, nothing else. */
  branding(): BrandingResponse {
    const { branding, assistant } = this.current;
    return {
      productName: branding.productName,
      colors: structuredClone(branding.colors),
      assistantName: assistant.name,
      mascot: branding.mascot,
      ...(this.logo === null ? {} : { logoId: this.logo }),
    };
  }

  /**
   * Makes `id` the current logo, or null the default one (LogoService, once the files are in
   * place): commits the row and an audit row, then swaps the cache. Throws 409 `locked`.
   * Setting the logo it already has writes nothing. Runs in the update queue, after any PUT
   * before it.
   */
  async setLogo(id: string | null, actor: AccessActor): Promise<AppSettingsResponse> {
    if (this.locked) throw SettingsException.locked();
    if (id !== null && !LOGO_ID_PATTERN.test(id)) throw new Error('not a logo asset id');
    const run = this.updates.then(() => this.writeLogo(id, actor));
    this.updates = run.catch(() => undefined);
    return run;
  }

  /**
   * Forgets the logo `id` in memory, without touching the database: its files are gone
   * (LogoService checks at boot). The default logo shows until an admin uploads one again.
   */
  forgetLogo(id: string): void {
    if (this.logo !== id) return;
    this.logo = null;
    this.logger.warn('the stored logo files are missing or incomplete; the default logo applies');
  }

  private async writeLogo(id: string | null, actor: AccessActor): Promise<AppSettingsResponse> {
    const before = this.logo;
    if (before === id) return this.snapshot();
    const now = Date.now();
    await this.rows.manager.transaction(async (m) => {
      const repo = m.getRepository(AppSettingEntity);
      if (id === null) {
        await repo.delete({ key: LOGO_SETTING_KEY });
      } else {
        await repo.save({
          key: LOGO_SETTING_KEY,
          value: JSON.stringify(id),
          updatedAt: now,
          updatedBy: actor.sub,
        });
      }
      await m.getRepository(AccessAuditEntity).insert({
        id: randomUUID(),
        createdAt: now,
        actorSub: actor.sub,
        actorName: actor.name,
        action: 'settings.updated',
        targetType: 'settings',
        targetId: '',
        targetLabel: LOGO_SETTING_KEY,
        beforeJson: JSON.stringify({ [LOGO_SETTING_KEY]: before }),
        afterJson: JSON.stringify({ [LOGO_SETTING_KEY]: id }),
        requestId: actor.requestId,
      });
    });
    this.logo = id;
    const what = id === null ? 'reset to the default' : 'new upload';
    this.logger.log(`settings updated by ${actor.sub}: ${LOGO_SETTING_KEY} (${what})`);
    return this.snapshot();
  }

  /**
   * Applies a partial update (PUT /api/settings): a string sets a key's override, null removes
   * it. Throws 409 `locked` or 400 `invalid` with per-key `fieldErrors`; nothing is written
   * unless every key is valid. Updates run one after the other.
   */
  async update(body: unknown, actor: AccessActor): Promise<AppSettingsResponse> {
    if (this.locked) throw SettingsException.locked();
    const changes = parseUpdate(body);
    // Serialized: each update starts from the overrides the previous one left.
    const run = this.updates.then(() => this.write(changes, actor));
    this.updates = run.catch(() => undefined);
    return run;
  }

  private async write(
    requested: Map<AppSettingKey, string | null>,
    actor: AccessActor,
  ): Promise<AppSettingsResponse> {
    // Only what differs from the stored overrides is written and audited; a body that changes
    // nothing is a 400, with no transaction and no audit row.
    const changes = new Map(
      [...requested].filter(([key, value]) =>
        value === null ? this.overrides.has(key) : this.overrides.get(key) !== value,
      ),
    );
    if (changes.size === 0) throw SettingsException.invalid({}, 'The body changes nothing');
    const keys = [...changes.keys()];

    const next = new Map(this.overrides);
    for (const [key, value] of changes) {
      if (value === null) next.delete(key);
      else next.set(key, value);
    }
    const before = this.current;
    const after = merge(this.defaults, next);
    // The contrast gate (ADR 0012) on the colors that would apply, for each theme whose colors
    // change: the settings page checks the same before it sends, this is the boundary.
    const contrastErrors = contrastFieldErrors(after.branding.colors, colorThemes(keys));
    if (Object.keys(contrastErrors).length > 0) throw SettingsException.invalid(contrastErrors);
    const now = Date.now();

    await this.rows.manager.transaction(async (m) => {
      const repo = m.getRepository(AppSettingEntity);
      for (const [key, value] of changes) {
        if (value === null) {
          await repo.delete({ key });
        } else {
          await repo.save({
            key,
            value: JSON.stringify(value),
            updatedAt: now,
            updatedBy: actor.sub,
          });
        }
      }
      await m.getRepository(AccessAuditEntity).insert({
        id: randomUUID(),
        createdAt: now,
        actorSub: actor.sub,
        actorName: actor.name,
        action: 'settings.updated',
        targetType: 'settings',
        targetId: '',
        targetLabel: keys.join(','),
        beforeJson: JSON.stringify(pick(before, keys)),
        afterJson: JSON.stringify(pick(after, keys)),
        requestId: actor.requestId,
      });
    });

    this.apply(next);
    this.logger.log(`settings updated by ${actor.sub}: ${keys.join(', ')}`);
    return this.snapshot();
  }

  private apply(overrides: Map<AppSettingKey, string>): void {
    this.overrides = overrides;
    this.current = merge(this.defaults, overrides);
  }
}

/** The asset id a logo row holds, or null when the row holds anything else. */
function parseLogoId(value: string): string | null {
  try {
    const id: unknown = JSON.parse(value);
    return typeof id === 'string' && LOGO_ID_PATTERN.test(id) ? id : null;
  } catch {
    return null;
  }
}

function merge(defaults: AppSettings, overrides: Map<AppSettingKey, string>): AppSettings {
  let settings = defaults;
  for (const [key, value] of overrides) settings = withSetting(settings, key, value);
  return settings;
}

function pick(settings: AppSettings, keys: AppSettingKey[]): Record<string, string> {
  return Object.fromEntries(keys.map((k) => [k, settingValue(settings, k)]));
}

/** The body of PUT /api/settings as validated changes, or a 400 naming every bad key. */
function parseUpdate(body: unknown): Map<AppSettingKey, string | null> {
  if (typeof body !== 'object' || body === null || Array.isArray(body)) {
    throw SettingsException.invalid({}, 'The body must be a JSON object of setting keys');
  }
  const entries = Object.entries(body as Record<string, unknown>);
  if (entries.length === 0) {
    throw SettingsException.invalid({}, 'The body names no setting');
  }
  if (entries.length > MAX_KEYS_PER_UPDATE) {
    throw SettingsException.invalid({}, `The body names more than ${MAX_KEYS_PER_UPDATE} keys`);
  }
  const changes = new Map<AppSettingKey, string | null>();
  // A Map, not an object: a client key such as `__proto__` must stay a plain key.
  const fieldErrors = new Map<string, string>();
  for (const [key, raw] of entries) {
    // The key is client input: cap it before it lands in an error body. `__proto__`,
    // `constructor` and `prototype` are unknown keys like any other.
    if (!isAppSettingKey(key)) {
      fieldErrors.set(key.slice(0, 64), 'is not a known setting');
      continue;
    }
    if (raw === null) {
      changes.set(key, null);
      continue;
    }
    try {
      changes.set(key, SETTING_RULES[key](raw));
    } catch (err) {
      fieldErrors.set(key, err instanceof Error ? err.message : 'is invalid');
    }
  }
  // Object.fromEntries defines own properties, so `__proto__` stays a key, never a prototype.
  if (fieldErrors.size > 0) throw SettingsException.invalid(Object.fromEntries(fieldErrors));
  return changes;
}
