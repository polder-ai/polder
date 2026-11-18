/**
 * The per-user data directory (ADR 0007), with the same rules as the Python SDK
 * (`polder_sdk.paths`), so the gateway and the agents agree on where state lives.
 *
 * - **Checkout mode**: `POLDER_DATA_DIR` unset or empty. Nothing moves: relative paths in
 *   `polder.yaml` resolve against the project root exactly as before.
 * - **Data-directory mode**: `POLDER_DATA_DIR` names an absolute directory. `polder.yaml` is
 *   looked up in `<data>/config/` first, the threads database moves to `<data>/db/`, and the
 *   rotated log file to `<data>/logs/api/`. A leading `data/` segment of a relative path names
 *   the checkout folder that directory replaces: `data/threads.db` becomes
 *   `<data>/db/threads.db`. A relative path that would leave that directory is refused (write
 *   an absolute path for a location outside the data directory). Absolute paths never move.
 *
 * `POLDER_DATA_DIR` must be absolute: on Windows a drive letter with a root, or a UNC share;
 * `C:x` and `\foo` are refused, as in Python. Only `~`, `~/` (and `~\` on Windows) expand to
 * the home directory. `packages/sdk/tests/path_cases.json` holds the cases both languages must
 * agree on.
 *
 * Node built-ins only: the TypeORM CLI loads this file too (through data-source.ts).
 */

import { homedir } from 'node:os';
import { isAbsolute, join, normalize, posix, relative, resolve, sep, win32 } from 'node:path';

export const ENV_DATA_DIR = 'POLDER_DATA_DIR';

const CONFIG_DIR = 'config';
const DB_DIR = 'db';
const LOGS_DIR = 'logs';
const BRANDING_DIR = 'branding';
/** The checkout folder `<data>` replaces: the gateway's state lives in `<root>/data/`. */
const CHECKOUT_DATA_DIR = 'data';
const PLATFORM_CONFIG_NAME = 'polder.yaml';

function expandHome(path: string, windows: boolean): string {
  const prefixed = path.startsWith('~/') || (windows && path.startsWith('~\\'));
  return path === '~' || prefixed ? homedir() + path.slice(1) : path;
}

/**
 * Validate a configured absolute folder (`polder_sdk.paths.absolute_dir_value`). `platform`
 * picks the path rules (default: this machine's); with an explicit platform no `~` expands, so
 * a test can check the Windows rules anywhere.
 */
export function absoluteDirValue(raw: string, what: string, platform?: NodeJS.Platform): string {
  const windows = (platform ?? process.platform) === 'win32';
  const value = platform === undefined ? expandHome(raw, windows) : raw;
  const shown = JSON.stringify(raw);
  if (windows) {
    const root = win32.parse(value).root;
    const drive = /^[A-Za-z]:/.test(value);
    const unc = /^[\\/]{2}/.test(root);
    if ((drive && !/^[A-Za-z]:[\\/]/.test(value)) || (root !== '' && !drive && !unc)) {
      throw new Error(
        `${what} must be an absolute path with a drive letter and a root (or a ` +
          `\\\\server\\share path), not ${shown}`,
      );
    }
    if (!win32.isAbsolute(value)) {
      throw new Error(`${what} must be an absolute path, not ${shown}`);
    }
  } else if (!posix.isAbsolute(value)) {
    throw new Error(`${what} must be an absolute path, not ${shown}`);
  }
  return value;
}

/**
 * `POLDER_DATA_DIR` as an absolute path, or null in checkout mode. A relative value is an
 * error: every process would resolve it against its own working directory.
 */
export function dataDir(env: NodeJS.ProcessEnv = process.env): string | null {
  const raw = (env[ENV_DATA_DIR] ?? '').trim();
  return raw ? absoluteDirValue(raw, ENV_DATA_DIR) : null;
}

/** `<data>/config/polder.yaml` (whether or not it exists), or null in checkout mode. */
export function dataPlatformConfigFile(env: NodeJS.ProcessEnv = process.env): string | null {
  const data = dataDir(env);
  return data === null ? null : join(data, CONFIG_DIR, PLATFORM_CONFIG_NAME);
}

/** `<data>/db`: where the threads database goes; null in checkout mode. */
export function dbDir(data: string | null): string | null {
  return data === null ? null : join(data, DB_DIR);
}

/** `<data>/logs/<component>`; null in checkout mode. */
export function logsDir(data: string | null, component: string): string | null {
  return data === null ? null : join(data, LOGS_DIR, component);
}

/**
 * Where the uploaded logo's asset sets live (`polder_sdk.paths.branding_dir`): `<data>/branding`,
 * or `<root>/data/branding` in checkout mode (gitignored, next to the threads database).
 */
export function brandingDir(data: string | null, root: string): string {
  return data === null ? resolve(root, CHECKOUT_DATA_DIR, BRANDING_DIR) : join(data, BRANDING_DIR);
}

/** The segments of a relative path, as Python's `Path.parts` sees them on this platform. */
function segments(path: string): string[] {
  const separator = process.platform === 'win32' ? /[\\/]+/ : /\/+/;
  return path.split(separator).filter((part) => part !== '' && part !== '.');
}

/**
 * Resolve a relative state path from `polder.yaml` (`polder_sdk.paths.relocate`).
 *
 * `:memory:` and absolute paths are returned unchanged. With `target` null (checkout mode) the
 * path resolves against `root` exactly as before. Otherwise the path is normalized, a leading
 * `folder` segment is dropped, and the rest lands under `target`; a result outside `target`
 * throws.
 */
export function relocate(
  path: string,
  root: string,
  target: string | null,
  folder: string,
): string {
  if (path === ':memory:' || isAbsolute(path)) {
    return path;
  }
  if (target === null) {
    return resolve(root, path);
  }
  const parts = segments(normalize(path));
  const base = normalize(target);
  const result = join(base, ...(parts[0] === folder ? parts.slice(1) : parts));
  const inside = relative(base, result);
  if (inside === '..' || inside.startsWith(`..${sep}`) || isAbsolute(inside)) {
    throw new Error(
      `${JSON.stringify(path)} leaves ${base}: use an absolute path for a location outside ` +
        'the data directory',
    );
  }
  return result;
}
