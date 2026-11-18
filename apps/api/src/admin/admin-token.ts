/**
 * The per-installation admin token of single-user mode (ADR 0011).
 *
 * With sign-in off there is no identity provider to say who is an admin, so the gateway makes
 * its own proof: a random token that only someone who can read the gateway's state directory
 * knows. The gateway never logs it; `tools/admin-url.py` reads it and prints the claim URL, and
 * opening that URL sets the `polder_admin` cookie (admin-session.service.ts).
 *
 * Where the token comes from, first match wins. tools/admin-url.py mirrors this rule; the one
 * documented place for it is "Where the token lives" in docs/operations/settings.md, so change
 * all three together:
 *   1. `POLDER_ADMIN_TOKEN`: at least 32 characters of A-Z a-z 0-9 _ -; never written to disk.
 *   2. The token file `admin-token` in `POLDER_DATA_DIR` when that is set, else next to the
 *      threads database (`threads.databasePath`, `data/` by default: the gateway's state
 *      directory, gitignored).
 *   3. Neither exists: 32 random bytes, base64url, written to that file with mode 0600
 *      (exclusive create; the directory is created with 0700). On Windows the mode is ignored
 *      and the file inherits the directory's ACL.
 * With an in-memory database and no POLDER_DATA_DIR there is no state directory: the token is
 * generated in memory and changes on every restart.
 *
 * Rotation: delete the file and restart. A token change invalidates every admin cookie, because
 * the cookie's HMAC key is derived from the token.
 *
 * A token file readable by group or others is tightened to 0600 with a warning. A file that is
 * not a regular file (a symlink, a directory) or holds an invalid token stops the boot: the
 * operator decides, not the gateway.
 */

import { spawnSync } from 'node:child_process';
import { randomBytes } from 'node:crypto';
import {
  closeSync,
  constants,
  fchmodSync,
  fstatSync,
  lstatSync,
  mkdirSync,
  openSync,
  readFileSync,
  writeFileSync,
} from 'node:fs';
import { dirname, join, resolve, win32 } from 'node:path';

export const ADMIN_TOKEN_ENV = 'POLDER_ADMIN_TOKEN';
export const DATA_DIR_ENV = 'POLDER_DATA_DIR';
export const ADMIN_TOKEN_FILE = 'admin-token';
/** Shortest accepted token; a generated one is 43 characters (32 bytes, base64url). */
export const ADMIN_TOKEN_MIN_LENGTH = 32;
const TOKEN_PATTERN = /^[A-Za-z0-9_-]+$/;

export interface AdminToken {
  value: string;
  /** Where the value came from, for the startup log (never the value itself). */
  source: 'env' | 'file' | 'generated' | 'memory';
  /** The token file; null for `env` and `memory`. */
  path: string | null;
}

/** Runs a program without a shell (spawnSync's shape); injectable for specs. */
export type RunProgram = (
  command: string,
  args: readonly string[],
) => { status: number | null; error?: Error };

export interface AdminTokenOptions {
  env: NodeJS.ProcessEnv;
  /** The resolved `threads.databasePath` (absolute, or ':memory:'). */
  databasePath: string;
  platform?: NodeJS.Platform;
  warn?: (message: string) => void;
  /** Windows only: runs `icacls.exe` by absolute path (default: spawnSync without a shell). */
  run?: RunProgram;
  /** POSIX only: the current user id (default: process.getuid()). */
  uid?: number;
}

const runWithoutShell: RunProgram = (command, args) =>
  spawnSync(command, [...args], { shell: false, windowsHide: true, stdio: 'ignore' });

/** Where Windows lives when the environment does not say (or says something odd). */
const DEFAULT_SYSTEM_ROOT = 'C:\\Windows'; // hygiene: allow

/**
 * `icacls.exe` by absolute path (`<SystemRoot>\System32\icacls.exe`), never through PATH, so
 * a program called `icacls` in the working directory or on PATH is not run instead.
 * `SystemRoot` (or `windir`) must be a plain drive-letter path; anything else falls back to
 * DEFAULT_SYSTEM_ROOT.
 */
export function icaclsPath(env: NodeJS.ProcessEnv): string {
  const raw = (env['SystemRoot'] ?? env['SYSTEMROOT'] ?? env['windir'] ?? '').trim();
  // A drive letter and a root, no control or wildcard characters, no `..` segment.
  const usable = /^[A-Za-z]:\\[^\u0000-\u001f"*?<>|]*$/.test(raw) && !/(^|\\)\.\.(\\|$)/.test(raw);
  return win32.join(usable ? raw : DEFAULT_SYSTEM_ROOT, 'System32', 'icacls.exe');
}

/**
 * Windows: limit `path` to the current user (`icacls <path> /inheritance:r /grant:r
 * <USERDOMAIN>\<USERNAME>:<rights>`), without a shell and by absolute path (icaclsPath). A
 * failure is a warning, never a crash: the file then keeps the permissions of its folder.
 */
export function restrictToOwner(
  path: string,
  rights: string,
  env: NodeJS.ProcessEnv,
  run: RunProgram,
  warn: (message: string) => void,
): void {
  const user = (env['USERNAME'] ?? '').trim();
  const domain = (env['USERDOMAIN'] ?? '').trim();
  if (!user) {
    warn(`could not limit ${path} to its owner: USERNAME is not set`);
    return;
  }
  const principal = domain ? `${domain}\\${user}` : user;
  const result = run(icaclsPath(env), [
    path,
    '/inheritance:r',
    '/grant:r',
    `${principal}:${rights}`,
  ]);
  if (result.error || result.status !== 0) {
    warn(`could not limit ${path} to its owner with icacls; it keeps its folder's permissions`);
  }
}

/** The token file's path, or null when there is no state directory (in-memory database). */
export function adminTokenPath(env: NodeJS.ProcessEnv, databasePath: string): string | null {
  const dataDir = (env[DATA_DIR_ENV] ?? '').trim();
  if (dataDir.length > 0) return join(resolve(dataDir), ADMIN_TOKEN_FILE);
  if (databasePath === ':memory:') return null;
  return join(dirname(resolve(databasePath)), ADMIN_TOKEN_FILE);
}

/** Throws when `value` is not an acceptable token; `where` names its origin in the message. */
function checkToken(value: string, where: string): string {
  if (value.length < ADMIN_TOKEN_MIN_LENGTH || !TOKEN_PATTERN.test(value)) {
    throw new Error(
      `${where} must hold at least ${ADMIN_TOKEN_MIN_LENGTH} characters of A-Z, a-z, 0-9, _ and -`,
    );
  }
  return value;
}

/** A fresh token: 32 random bytes, base64url (43 characters). */
export function generateAdminToken(): string {
  return randomBytes(32).toString('base64url');
}

/** Resolves the admin token as described in the header comment. */
export function loadOrCreateAdminToken(options: AdminTokenOptions): AdminToken {
  const { env } = options;
  const platform = options.platform ?? process.platform;
  const warn = options.warn ?? ((): void => undefined);
  const run = options.run ?? runWithoutShell;
  const uid = options.uid ?? process.getuid?.();

  const fromEnv = (env[ADMIN_TOKEN_ENV] ?? '').trim();
  if (fromEnv.length > 0) {
    return { value: checkToken(fromEnv, ADMIN_TOKEN_ENV), source: 'env', path: null };
  }

  const path = adminTokenPath(env, options.databasePath);
  if (path === null) {
    warn(
      `no state directory (in-memory database, ${DATA_DIR_ENV} unset): the admin token lives ` +
        'in memory and changes on every restart',
    );
    return { value: generateAdminToken(), source: 'memory', path: null };
  }

  const existing = readTokenFile(path, platform, uid, warn);
  if (existing !== null) return { value: existing, source: 'file', path };

  const createdDir = mkdirSync(dirname(path), { recursive: true, mode: 0o700 });
  if (platform === 'win32' && createdDir !== undefined) {
    restrictToOwner(dirname(path), '(OI)(CI)F', env, run, warn);
  }
  const value = generateAdminToken();
  try {
    // 'wx': fail when the file appeared meanwhile (another process), never follow a symlink.
    writeFileSync(path, `${value}\n`, { encoding: 'utf-8', mode: 0o600, flag: 'wx' });
  } catch (err) {
    if ((err as NodeJS.ErrnoException).code === 'EEXIST') {
      const raced = readTokenFile(path, platform, uid, warn);
      if (raced !== null) return { value: raced, source: 'file', path };
    }
    throw err;
  }
  // Windows ignores the mode: give the file an owner-only ACL instead.
  if (platform === 'win32') restrictToOwner(path, 'F', env, run, warn);
  return { value, source: 'generated', path };
}

/**
 * The token in `path`, null when the file does not exist; throws when it is unusable.
 *
 * POSIX: opened with O_NOFOLLOW (a symlink is refused, also one swapped in after a check), then
 * checked on the open descriptor: a regular file, owned by the current user (else a warning and
 * a refusal), mode tightened to 0600 when group or others could read it. Windows has no
 * O_NOFOLLOW: lstat refuses a symlink there.
 */
function readTokenFile(
  path: string,
  platform: NodeJS.Platform,
  uid: number | undefined,
  warn: (message: string) => void,
): string | null {
  const unusable = (why: string): Error =>
    new Error(`admin token ${path} ${why}; remove it and restart`);
  const check = (value: string): string =>
    checkToken(value, `admin token ${path} (delete it and restart to generate a new one)`);

  if (platform === 'win32' || constants.O_NOFOLLOW === undefined) {
    let stat;
    try {
      stat = lstatSync(path);
    } catch (err) {
      if ((err as NodeJS.ErrnoException).code === 'ENOENT') return null;
      throw err;
    }
    if (!stat.isFile()) throw unusable('is not a regular file');
    return check(readFileSync(path, { encoding: 'utf-8' }).trim());
  }

  let fd: number;
  try {
    fd = openSync(path, constants.O_RDONLY | constants.O_NOFOLLOW);
  } catch (err) {
    const code = (err as NodeJS.ErrnoException).code;
    if (code === 'ENOENT') return null;
    if (code === 'ELOOP' || code === 'EMLINK') throw unusable('is a symlink, not a regular file');
    throw err;
  }
  try {
    const stat = fstatSync(fd);
    if (!stat.isFile()) throw unusable('is not a regular file');
    if (uid !== undefined && stat.uid !== uid) {
      warn(`admin token ${path} belongs to user id ${stat.uid}, not to this user; refused`);
      throw unusable(`belongs to another user (uid ${stat.uid})`);
    }
    if ((stat.mode & 0o077) !== 0) {
      fchmodSync(fd, 0o600);
      warn(`admin token ${path} was readable by others; its mode is now 0600`);
    }
    return check(readFileSync(fd, { encoding: 'utf-8' }).trim());
  } finally {
    closeSync(fd);
  }
}
