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
 *   `<data>/db/threads.db`. Absolute paths never move.
 *
 * Node built-ins only: the TypeORM CLI loads this file too (through data-source.ts).
 */

import { homedir } from 'node:os';
import { isAbsolute, join, resolve } from 'node:path';

export const ENV_DATA_DIR = 'POLDER_DATA_DIR';

const CONFIG_DIR = 'config';
const DB_DIR = 'db';
const LOGS_DIR = 'logs';
const PLATFORM_CONFIG_NAME = 'polder.yaml';

function expandHome(path: string): string {
  return path === '~' || path.startsWith('~/') ? join(homedir(), path.slice(1)) : path;
}

/**
 * `POLDER_DATA_DIR` as an absolute path, or null in checkout mode. A relative value is an
 * error: every process would resolve it against its own working directory.
 */
export function dataDir(env: NodeJS.ProcessEnv = process.env): string | null {
  const raw = (env[ENV_DATA_DIR] ?? '').trim();
  if (!raw) {
    return null;
  }
  const path = expandHome(raw);
  if (!isAbsolute(path)) {
    throw new Error(`${ENV_DATA_DIR} must be an absolute path, not ${JSON.stringify(raw)}`);
  }
  return path;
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

/** The segments of a relative path, as Python's `Path.parts` sees them on this platform. */
function segments(path: string): string[] {
  const separator = process.platform === 'win32' ? /[\\/]+/ : /\/+/;
  return path.split(separator).filter((part) => part !== '' && part !== '.');
}

/**
 * Resolve a relative state path from `polder.yaml` (`polder_sdk.paths.relocate`).
 *
 * `:memory:` and absolute paths are returned unchanged. With `target` null (checkout mode) the
 * path resolves against `root` exactly as before; otherwise a leading `folder` segment is
 * dropped and the rest lands under `target`.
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
  const parts = segments(path);
  return join(target, ...(parts[0] === folder ? parts.slice(1) : parts));
}
