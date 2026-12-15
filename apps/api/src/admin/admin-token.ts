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
 *      (exclusive create; the directory is created with 0700). Windows ignores the mode, so
 *      there the token is written through a private staging folder (writeWindowsTokenFile): a
 *      new folder with a random name, limited to the user's SID with icacls while empty, holds
 *      the temporary file, which is then hard-linked into place (a file that appeared meanwhile
 *      is never overwritten).
 * With an in-memory database and no POLDER_DATA_DIR there is no state directory: the token is
 * generated in memory and changes on every restart.
 *
 * Rotation: delete the file and restart. A token change invalidates every admin cookie, because
 * the cookie's HMAC key is derived from the token.
 *
 * A file that is not a regular file (a symlink, a directory), belongs to another user, or holds
 * an invalid token stops the boot: the operator decides, not the gateway. On Windows the owner
 * must be the user's SID or, for a member of Administrators, that group (an elevated process's
 * files belong to it). A token file that others could read (POSIX: group or other bits; Windows:
 * an allow entry for any other account) is never used again: the gateway writes a new token in
 * its place, with a SECURITY warning.
 *
 * The token is never used from a file that others can read or that cannot be checked (ADR 0011:
 * "readable by the current user only"). On Windows, when the owner-only access list cannot be
 * set, or the owner and access list of an existing file cannot be read (whoami or PowerShell
 * blocked), the gateway warns (SECURITY) and keeps a token in memory for this run instead.
 */

import { spawnSync } from 'node:child_process';
import { randomBytes } from 'node:crypto';
import {
  closeSync,
  constants,
  fchmodSync,
  fstatSync,
  linkSync,
  lstatSync,
  mkdirSync,
  openSync,
  readFileSync,
  readdirSync,
  renameSync,
  rmdirSync,
  rmSync,
  unlinkSync,
  writeFileSync,
  writeSync,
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

/**
 * Runs a program without a shell (spawnSync's shape); injectable for specs. `extraEnv` is added
 * to the gateway's environment for this one program; `stdout` is its output as text.
 */
export type RunProgram = (
  command: string,
  args: readonly string[],
  extraEnv?: Readonly<Record<string, string>>,
) => { status: number | null; error?: Error; stdout?: string };

export interface AdminTokenOptions {
  env: NodeJS.ProcessEnv;
  /** The resolved `threads.databasePath` (absolute, or ':memory:'). */
  databasePath: string;
  platform?: NodeJS.Platform;
  warn?: (message: string) => void;
  /**
   * Windows only: runs `icacls.exe`, `whoami.exe` and `powershell.exe` by absolute path
   * (default: runWithoutShell).
   */
  run?: RunProgram;
  /** POSIX only: the current user id (default: process.getuid()). */
  uid?: number;
}

/** The default RunProgram: spawnSync without a shell, stdout as UTF-8 text, at most 30 s. */
export const runWithoutShell: RunProgram = (command, args, extraEnv) => {
  const result = spawnSync(command, [...args], {
    shell: false,
    windowsHide: true,
    stdio: ['ignore', 'pipe', 'ignore'],
    encoding: 'utf-8',
    timeout: 30_000,
    env: extraEnv === undefined ? process.env : { ...process.env, ...extraEnv },
  });
  return { status: result.status, error: result.error, stdout: result.stdout };
};

/** Where Windows lives when the environment does not say (or says something odd). */
const DEFAULT_SYSTEM_ROOT = 'C:\\Windows'; // hygiene: allow

/**
 * `SystemRoot` (or `windir`) when it is a plain drive-letter path, else DEFAULT_SYSTEM_ROOT.
 * The Windows tools below run from there by absolute path, never through PATH, so a program
 * called `icacls` in the working directory or on PATH is not run instead.
 */
function systemRoot(env: NodeJS.ProcessEnv): string {
  const raw = (env['SystemRoot'] ?? env['SYSTEMROOT'] ?? env['windir'] ?? '').trim();
  // A drive letter and a root, no control or wildcard characters, no `..` segment.
  const usable = /^[A-Za-z]:\\[^\u0000-\u001f"*?<>|]*$/.test(raw) && !/(^|\\)\.\.(\\|$)/.test(raw);
  return usable ? raw : DEFAULT_SYSTEM_ROOT;
}

/** `icacls.exe` by absolute path (`<SystemRoot>\System32\icacls.exe`); see systemRoot. */
export function icaclsPath(env: NodeJS.ProcessEnv): string {
  return win32.join(systemRoot(env), 'System32', 'icacls.exe');
}

/** `whoami.exe` by absolute path; see systemRoot. */
export function whoamiPath(env: NodeJS.ProcessEnv): string {
  return win32.join(systemRoot(env), 'System32', 'whoami.exe');
}

/** Windows PowerShell by absolute path; see systemRoot. */
export function powershellPath(env: NodeJS.ProcessEnv): string {
  return win32.join(systemRoot(env), 'System32', 'WindowsPowerShell', 'v1.0', 'powershell.exe');
}

/** The well-known SID of the local Administrators group (`BA` in SDDL). */
export const ADMINISTRATORS_SID = 'S-1-5-32-544';
const SID_PATTERN = /^S-1-\d+(?:-\d+)+$/;

/** The account the gateway runs as, on Windows. */
export interface WindowsUser {
  /** The user's SID (`S-1-5-21-…`). */
  sid: string;
  /** A member of the local Administrators group (enabled or deny-only). */
  admin: boolean;
  /**
   * The SDDL aliases Windows writes for this account instead of its SID (see USER_ALIASES):
   * `['LA']` for the computer's built-in Administrator, else empty.
   */
  aliases: readonly string[];
}

/**
 * SDDL writes the computer's built-in Administrator (RID 500) as `LA` and its Guest (RID 501)
 * as `LG`, never by SID. Someone who runs as one of them (the Administrator of Windows Server
 * and of many cloud images) would not recognize their own entries in an access list without
 * this, and their token file would never count as private.
 */
const USER_ALIASES: Readonly<Record<string, string>> = { '500': 'LA', '501': 'LG' };

/**
 * The SID Windows gives the SDDL alias `alias` (ConvertStringSidToSid through .NET's
 * SecurityIdentifier), from Windows PowerShell; null when PowerShell fails or prints no SID.
 * The alias travels in an environment variable, never in the command text.
 */
function resolveAlias(alias: string, env: NodeJS.ProcessEnv, run: RunProgram): string | null {
  const result = run(
    powershellPath(env),
    [
      '-NoLogo',
      '-NoProfile',
      '-NonInteractive',
      '-Command',
      '[System.Security.Principal.SecurityIdentifier]::new($env:POLDER_SID_ALIAS).Value',
    ],
    { POLDER_SID_ALIAS: alias },
  );
  const sid = (result.stdout ?? '').trim();
  if (result.error || result.status !== 0 || !SID_PATTERN.test(sid)) return null;
  return sid;
}

/**
 * The current user's SID, and whether it is in Administrators, from `whoami /user /groups /fo
 * csv /nh`: SIDs read the same in every display language, names and attributes do not. Null
 * when whoami fails or prints no SID. Only for an account SDDL may write as an alias (RID 500
 * or 501, see USER_ALIASES) does Windows also say which account that alias stands for here; the
 * alias counts as the user only when it resolves to the user's own SID (a domain's
 * Administrator is not this computer's).
 */
export function windowsUser(env: NodeJS.ProcessEnv, run: RunProgram): WindowsUser | null {
  const result = run(whoamiPath(env), ['/user', '/groups', '/fo', 'csv', '/nh']);
  if (result.error || result.status !== 0 || !result.stdout) return null;
  let sid: string | null = null;
  let admin = false;
  for (const line of result.stdout.split(/\r?\n/)) {
    const fields = [...line.matchAll(/"([^"]*)"/g)].map((m) => m[1] ?? '');
    // The /user line has two fields (name, SID), a /groups line four (name, type, SID, attributes).
    if (fields.length === 2 && sid === null && SID_PATTERN.test(fields[1] ?? '')) {
      sid = fields[1] ?? null;
    } else if (fields.length === 4 && fields[2] === ADMINISTRATORS_SID) {
      admin = true;
    }
  }
  if (sid === null) return null;
  const alias = USER_ALIASES[/-(\d+)$/.exec(sid)?.[1] ?? ''];
  const aliases =
    alias !== undefined && resolveAlias(alias, env, run)?.toUpperCase() === sid.toUpperCase()
      ? [alias]
      : [];
  return { sid, admin, aliases };
}

/**
 * The accounts restrictToOwner removes (`/remove:g`) besides the inherited entries: SYSTEM,
 * Administrators and OWNER RIGHTS. Keep this list equal to `MKDIR_TRUSTEES` in
 * packages/sdk/src/polder_sdk/runfile.py, whose `icacls_owner_only` makes the same call. Needed
 * because `icacls /inheritance:r` on a new folder in %TEMP% or in the user profile (a parent that
 * only passes on entries it inherited itself) keeps SYSTEM and Administrators as explicit
 * entries instead of removing them (seen on windows-latest, Windows Server 2025).
 */
export const MKDIR_TRUSTEES: readonly string[] = ['S-1-5-18', 'S-1-5-32-544', 'S-1-3-4'];

/**
 * Windows: limit `path` to the current user (`icacls <path> /inheritance:r /remove:g *S-1-5-18
 * *S-1-5-32-544 *S-1-3-4 /grant:r *<SID>:<rights>`), without a shell and by absolute path
 * (icaclsPath); the user's own SID is never removed (a gateway that runs as SYSTEM). Without a
 * SID (whoami failed) the user is named `<USERDOMAIN>\<USERNAME>` instead. Returns whether it
 * worked. A failure is a warning, never a crash: the caller decides what an unprotected path
 * means, and the token's staging folder is checked afterwards (stagingProblem).
 */
export function restrictToOwner(
  path: string,
  rights: string,
  env: NodeJS.ProcessEnv,
  run: RunProgram,
  warn: (message: string) => void,
  sid: string | null = null,
): boolean {
  let principal: string;
  if (sid !== null) {
    principal = `*${sid}`;
  } else {
    const user = (env['USERNAME'] ?? '').trim();
    const domain = (env['USERDOMAIN'] ?? '').trim();
    if (!user) {
      warn(`could not limit ${path} to its owner: USERNAME is not set`);
      return false;
    }
    principal = domain ? `${domain}\\${user}` : user;
  }
  // Never the user's own SID (a gateway that runs as SYSTEM).
  const removed = MKDIR_TRUSTEES.filter((other) => other !== sid?.toUpperCase());
  const result = run(icaclsPath(env), [
    path,
    '/inheritance:r',
    '/remove:g',
    ...removed.map((other) => `*${other}`),
    '/grant:r',
    `${principal}:${rights}`,
  ]);
  if (result.error || result.status !== 0) {
    warn(`could not limit ${path} to its owner with icacls; it keeps its folder's permissions`);
    return false;
  }
  return true;
}

/** Owner and access list of a file, read from its security descriptor in SDDL. */
export interface WindowsAcl {
  /** A SID; an SDDL alias when it is neither one of SDDL_ALIASES nor one of the user's. */
  owner: string;
  /** An entry of the access list grants a trustee other than the user, or the DACL is null. */
  grantsOthers: boolean;
}

/** LocalSystem: the gateway may run as it (a service), and it can read every file anyway. */
export const SYSTEM_SID = 'S-1-5-18';
/** CREATOR OWNER: an inheritable placeholder for whoever creates a file in a folder. */
export const CREATOR_OWNER_SID = 'S-1-3-0';

/**
 * SDDL writes these accounts as aliases. The gateway may run as one of them (a service), and an
 * elevated process's files belong to Administrators.
 */
const SDDL_ALIASES: Readonly<Record<string, string>> = {
  SY: SYSTEM_SID,
  LS: 'S-1-5-19',
  NS: 'S-1-5-20',
  BA: ADMINISTRATORS_SID,
  CO: CREATOR_OWNER_SID,
};

/** Access-allowed ACE types of a DACL. Deny entries (D, OD, XD) grant nothing. */
const ALLOW_ACE_TYPES = new Set(['A', 'OA', 'XA', 'ZA']);

/**
 * Reads an SDDL string (`O:<owner>G:<group>D:<flags>(<ace>)…`) as far as the token check needs
 * it. Null when it has no owner or no DACL. `grantsOthers` is true when an allow entry names a
 * trustee other than `userSid` (and `alsoAllowed`), for a null DACL (`NO_ACCESS_CONTROL`), and
 * whenever the entries cannot all be read: a conditional or callback ACE with nested
 * parentheses, or anything else between the last entry and the end (or the SACL, `S:`), fails
 * closed instead of hiding the entries after it. `userAliases` (WindowsUser.aliases) are the
 * SDDL aliases that stand for the user, as owner or trustee.
 */
export function parseSddl(
  sddl: string,
  userSid: string,
  alsoAllowed: readonly string[] = [],
  userAliases: readonly string[] = [],
): WindowsAcl | null {
  const sid = (trustee: string): string =>
    userAliases.includes(trustee) ? userSid : (SDDL_ALIASES[trustee] ?? trustee);
  const text = sddl.trim();
  const owner = /^O:(S-1-[0-9-]+|[A-Z]{2})(?=G:|D:|S:|$)/.exec(text)?.[1];
  const dacl = /D:([A-Z_]*)/.exec(text);
  if (owner === undefined || dacl === null) return null;
  let rest = text.slice(dacl.index + dacl[0].length);
  const aces: string[][] = [];
  for (let ace = /^\(([^()]*)\)/.exec(rest); ace !== null; ace = /^\(([^()]*)\)/.exec(rest)) {
    aces.push((ace[1] ?? '').split(';'));
    rest = rest.slice(ace[0].length);
  }
  const allowed = new Set([userSid, ...alsoAllowed]);
  const grantsOthers =
    (rest !== '' && !rest.startsWith('S:')) ||
    (dacl[1] ?? '').includes('NO_ACCESS_CONTROL') ||
    aces.some((ace) => ALLOW_ACE_TYPES.has(ace[0] ?? '') && !allowed.has(sid(ace[5] ?? '')));
  return { owner: sid(owner), grantsOthers };
}

/**
 * Owner and access list of `path` for `user` (see readSddl); null when they cannot be
 * read: no SID, PowerShell blocked or failing, or SDDL that does not parse.
 */
export function windowsAcl(
  path: string,
  user: WindowsUser | null,
  env: NodeJS.ProcessEnv,
  run: RunProgram,
  alsoAllowed: readonly string[] = [],
): WindowsAcl | null {
  if (user === null) return null;
  const sddl = readSddl(path, env, run);
  return sddl === null ? null : parseSddl(sddl, user.sid, alsoAllowed, user.aliases);
}

/**
 * Windows PowerShell reads the owner, group and access list of `$env:POLDER_ACL_PATH` and prints
 * them as SDDL, with .NET types only (what `Get-Acl` returns, without the cmdlet). A cmdlet such
 * as Get-Acl is loaded from a module found through PSModulePath, and a gateway started from
 * PowerShell 7 inherits a PSModulePath that lists PowerShell 7's own modules first: Windows
 * PowerShell then fails to load Microsoft.PowerShell.Security ("CouldNotAutoloadMatchingModule").
 */
const READ_SDDL_COMMAND = [
  "$ErrorActionPreference = 'Stop'",
  '$p = $env:POLDER_ACL_PATH',
  "$s = [System.Security.AccessControl.AccessControlSections]'Owner, Group, Access'",
  '$a = if ([System.IO.Directory]::Exists($p)) ' +
    '{ [System.Security.AccessControl.DirectorySecurity]::new($p, $s) } ' +
    'else { [System.Security.AccessControl.FileSecurity]::new($p, $s) }',
  '$a.GetSecurityDescriptorSddlForm($s)',
].join('; ');

/**
 * The SDDL of `path` (owner, group, access list) from Windows PowerShell, without a cmdlet (see
 * READ_SDDL_COMMAND). The path travels in an environment variable, never in the command text.
 * Null when PowerShell fails or prints no SDDL.
 */
export function readSddl(path: string, env: NodeJS.ProcessEnv, run: RunProgram): string | null {
  const result = run(
    powershellPath(env),
    ['-NoLogo', '-NoProfile', '-NonInteractive', '-Command', READ_SDDL_COMMAND],
    { POLDER_ACL_PATH: path },
  );
  const sddl = (result.stdout ?? '').trim();
  if (result.error || result.status !== 0 || !sddl.startsWith('O:')) return null;
  return sddl;
}

/** What the Windows checks of one loadOrCreateAdminToken call share; whoami runs once. */
interface WindowsContext {
  env: NodeJS.ProcessEnv;
  run: RunProgram;
  warn: (message: string) => void;
  user: () => WindowsUser | null;
}

function windowsContext(
  env: NodeJS.ProcessEnv,
  run: RunProgram,
  warn: (message: string) => void,
): WindowsContext {
  let user: WindowsUser | null | undefined;
  return {
    env,
    run,
    warn,
    user: () => {
      if (user === undefined) {
        user = windowsUser(env, run);
        if (user === null) warn("could not read this account's SID with whoami");
      }
      return user;
    },
  };
}

/** Windows: give the file `path` an access list that grants only this user. */
function limitFileToUser(path: string, ctx: WindowsContext): boolean {
  return restrictToOwner(path, 'F', ctx.env, ctx.run, ctx.warn, ctx.user()?.sid ?? null);
}

/**
 * Windows: the state of the existing token file `path`. `private`: owned by this user and
 * readable by this user only. `exposed`: owned by this user, but others may read it. `unknown`:
 * its owner and access list cannot be read (no SID, PowerShell blocked or failing); the caller
 * then does not trust the file, since a token planted by someone else would pass unseen. Throws
 * when the file belongs to someone else.
 */
function existingWindowsFile(path: string, ctx: WindowsContext): 'private' | 'exposed' | 'unknown' {
  const user = ctx.user();
  const acl = windowsAcl(path, user, ctx.env, ctx.run);
  if (user === null || acl === null) return 'unknown';
  if (!ownedBy(acl.owner, user)) {
    ctx.warn(`admin token ${path} belongs to ${acl.owner}, not to this user; refused`);
    throw new Error(`admin token ${path} belongs to another user; remove it and restart`);
  }
  return acl.grantsOthers ? 'exposed' : 'private';
}

/**
 * Windows: write `value` to `path` without it ever being readable by others.
 *
 * A temporary file created straight in the data folder would inherit the folder's access list,
 * and anyone that list lets in could open it before icacls narrows it, and keep that handle to
 * read the token or write their own. So a fresh staging folder with a random name is created
 * first (fails when the name exists), limited to this user while it is still empty, and the
 * temporary file is created inside it, where it inherits the owner-only list at creation. The
 * file also gets that list explicitly (so it stays private when moved), then the token is
 * written and the file is hard-linked into place (EEXIST when `path` appeared meanwhile: never
 * overwritten) or, with `replace`, renamed over the old file. The temporary file and the
 * staging folder are removed on every path, never through a link.
 *
 * Until icacls has run, an account with Modify on the data folder can rename the new folder away
 * and put a junction (or a folder of its own) in its place, so the temporary file would land in
 * its folder. So whoami runs before the folder exists (a shorter window), and after icacls the
 * folder must be a real directory (lstat: a junction reads as a link), owned by this user and
 * private to it (readSddl), before anything is created in it. Once it is private, Modify on the
 * data folder no longer allows renaming it; Full Control there (delete child) still would.
 *
 * Returns null when the token was written, else why not (for memoryToken); nothing is written
 * then.
 */
function writeWindowsTokenFile(
  path: string,
  value: string,
  ctx: WindowsContext,
  replace = false,
): string | null {
  const user = ctx.user();
  if (user === null) {
    return "this account's SID cannot be read (whoami failed or is blocked)";
  }
  const staging = join(
    dirname(path),
    `.${ADMIN_TOKEN_FILE}.${randomBytes(8).toString('hex')}.staging`,
  );
  // Not recursive: EEXIST when something already has this name.
  mkdirSync(staging, { mode: 0o700 });
  const temporary = join(staging, ADMIN_TOKEN_FILE);
  let createdTemporary = false;
  try {
    if (!restrictToOwner(staging, '(OI)(CI)F', ctx.env, ctx.run, ctx.warn, user.sid)) {
      return CANNOT_LIMIT;
    }
    const swapped = stagingProblem(staging, user, ctx);
    if (swapped !== null) return swapped;
    // 'wx': a new file (CREATE_NEW), never an existing one or a link planted under this name.
    const fd = openSync(temporary, 'wx', 0o600);
    createdTemporary = true;
    try {
      if (!limitFileToUser(temporary, ctx)) return CANNOT_LIMIT;
      writeSync(fd, `${value}\n`, null, 'utf-8');
    } finally {
      closeSync(fd);
    }
    if (replace) {
      renameSync(temporary, path);
    } else {
      linkSync(temporary, path);
    }
    return null;
  } finally {
    // Only a file this call created, in a folder it checked: never a path behind a link.
    if (createdTemporary) rmSync(temporary, { force: true });
    try {
      // Removes a real (empty) folder, or a junction or link itself: rmdir does not follow it.
      rmdirSync(staging);
    } catch (err) {
      ctx.warn(`could not remove ${staging} (${(err as NodeJS.ErrnoException).code ?? 'error'})`);
    }
  }
}

/**
 * Null when the staging folder is still the one this call made private: a real directory (not
 * a junction or link), owned by `user` (or by Administrators for a member) and readable by it
 * only. Else why it is not, with SECURITY weight: it may have been swapped.
 */
function stagingProblem(staging: string, user: WindowsUser, ctx: WindowsContext): string | null {
  const stat = lstatSync(staging);
  if (stat.isSymbolicLink() || !stat.isDirectory()) {
    return `its staging folder ${staging} was replaced by a link or a file`;
  }
  const acl = windowsAcl(staging, user, ctx.env, ctx.run);
  if (acl === null) {
    return (
      `the owner and permissions of its staging folder ${staging} cannot be read ` +
      '(PowerShell failed or is blocked)'
    );
  }
  if (!ownedBy(acl.owner, user) || acl.grantsOthers) {
    return `its staging folder ${staging} is not private to this account (it may have been swapped)`;
  }
  return null;
}

/** The owner rule: the user's SID, or Administrators for a member (elevated processes). */
function ownedBy(owner: string, user: WindowsUser): boolean {
  return owner === user.sid || (user.admin && owner === ADMINISTRATORS_SID);
}

/** Exactly the staging folders writeWindowsTokenFile makes. */
const STAGING_NAME = /^\.admin-token\.[0-9a-f]{16}\.staging$/;
/** A staging folder younger than this may belong to a gateway that is starting right now. */
const STALE_STAGING_MS = 60_000;

/**
 * Windows: removes staging folders a crashed gateway left in `dir`. Only entries whose name
 * matches STAGING_NAME exactly, that lstat reads as real directories (a link or junction is
 * skipped, never followed), and that are older than STALE_STAGING_MS. Inside, only a regular file
 * named `admin-token` is removed; the folder itself with a non-recursive rmdir.
 */
function removeStaleStaging(dir: string, warn: (message: string) => void, now = Date.now()): void {
  let names: string[];
  try {
    names = readdirSync(dir);
  } catch {
    return;
  }
  for (const name of names.filter((n) => STAGING_NAME.test(n))) {
    const staging = join(dir, name);
    try {
      const stat = lstatSync(staging);
      if (stat.isSymbolicLink() || !stat.isDirectory()) {
        warn(`left ${staging} alone: it is not a real folder`);
        continue;
      }
      if (now - stat.mtimeMs < STALE_STAGING_MS) continue;
      const temporary = join(staging, ADMIN_TOKEN_FILE);
      try {
        const inner = lstatSync(temporary);
        if (inner.isFile() && !inner.isSymbolicLink()) unlinkSync(temporary);
      } catch (err) {
        if ((err as NodeJS.ErrnoException).code !== 'ENOENT') throw err;
      }
      rmdirSync(staging);
    } catch (err) {
      warn(`could not remove ${staging} (${(err as NodeJS.ErrnoException).code ?? 'error'})`);
    }
  }
}

/**
 * POSIX: replace the token file `path` with a new file holding `value`, created with mode 0600
 * (exclusive, next to it) and renamed over it. A process that opened the old file keeps only
 * the old token.
 */
function replacePosixTokenFile(path: string, value: string): void {
  const temporary = join(
    dirname(path),
    `.${ADMIN_TOKEN_FILE}.${randomBytes(8).toString('hex')}.tmp`,
  );
  try {
    writeFileSync(temporary, `${value}\n`, { encoding: 'utf-8', mode: 0o600, flag: 'wx' });
    renameSync(temporary, path);
  } finally {
    rmSync(temporary, { force: true });
  }
}

/**
 * The fallback when the token file cannot be trusted or kept private: a token for this run only,
 * with a SECURITY warning that says why (`why`).
 */
function memoryToken(path: string, warn: (message: string) => void, why: string): AdminToken {
  warn(
    `SECURITY: admin token ${path}: ${why}, so the gateway does not use that file: the admin ` +
      'token lives in memory for this run only, and sign-in links from tools/admin-url.py will ' +
      `not work. Fix the folder's permissions, or set ${ADMIN_TOKEN_ENV}`,
  );
  return { value: generateAdminToken(), source: 'memory', path: null };
}

const CANNOT_LIMIT = 'its access cannot be limited to this user';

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

  const windows = platform === 'win32' ? windowsContext(env, run, warn) : null;
  if (windows !== null) removeStaleStaging(dirname(path), warn);

  /** A token that others could read is never used again: a new one replaces it. */
  const rotate = (): AdminToken => {
    warn(
      `SECURITY: admin token ${path} could be read by other accounts; it is replaced by a new ` +
        'token, and the old one no longer works',
    );
    const value = generateAdminToken();
    try {
      if (windows !== null) {
        const problem = writeWindowsTokenFile(path, value, windows, true);
        if (problem !== null) return memoryToken(path, warn, problem);
      } else {
        replacePosixTokenFile(path, value);
      }
    } catch (err) {
      const code = (err as NodeJS.ErrnoException).code ?? 'error';
      const held =
        code === 'EPERM' || code === 'EBUSY'
          ? ': another process holds the old token file open; close it (or restart that program)'
          : '';
      return memoryToken(path, warn, `it could not be replaced (${code}${held})`);
    }
    return { value, source: 'generated', path };
  };

  /**
   * Windows: the token of the existing file, read only once its owner and access list passed
   * (existingWindowsFile), and only from the same file that was checked (same volume and file
   * id as before the check). Null when there is no file.
   */
  const fromWindowsFile = (ctx: WindowsContext): AdminToken | null => {
    let before;
    try {
      before = lstatSync(path, { bigint: true });
    } catch (err) {
      if ((err as NodeJS.ErrnoException).code === 'ENOENT') return null;
      throw err;
    }
    if (!before.isFile()) {
      throw new Error(`admin token ${path} is not a regular file; remove it and restart`);
    }
    const state = existingWindowsFile(path, ctx);
    if (state === 'unknown') {
      return memoryToken(
        path,
        warn,
        'its owner and permissions cannot be read (whoami or PowerShell failed or is blocked)',
      );
    }
    if (state === 'exposed') return rotate();
    const fd = openSync(path, 'r');
    try {
      const after = fstatSync(fd, { bigint: true });
      if (after.ino !== before.ino || after.dev !== before.dev || !after.isFile()) {
        return memoryToken(path, warn, 'it was replaced while its permissions were checked');
      }
      const value = checkToken(
        readFileSync(fd, { encoding: 'utf-8' }).trim(),
        `admin token ${path} (delete it and restart to generate a new one)`,
      );
      return { value, source: 'file', path };
    } finally {
      closeSync(fd);
    }
  };

  /** The token of an existing file; null when there is none. */
  const fromFile = (): AdminToken | null => {
    if (windows !== null) return fromWindowsFile(windows);
    const existing = readTokenFile(path, uid, warn);
    if (existing === null) return null;
    return existing.exposed ? rotate() : { value: existing.value, source: 'file', path };
  };

  const existing = fromFile();
  if (existing !== null) return existing;

  const createdDir = mkdirSync(dirname(path), { recursive: true, mode: 0o700 });
  if (windows !== null && createdDir !== undefined) {
    restrictToOwner(dirname(path), '(OI)(CI)F', env, run, warn, windows.user()?.sid ?? null);
  }
  const value = generateAdminToken();
  try {
    if (windows !== null) {
      // Windows ignores the mode: an owner-only access list, set before the token is written.
      const problem = writeWindowsTokenFile(path, value, windows);
      if (problem !== null) return memoryToken(path, warn, problem);
    } else {
      // 'wx': fail when the file appeared meanwhile (another process), never follow a symlink.
      writeFileSync(path, `${value}\n`, { encoding: 'utf-8', mode: 0o600, flag: 'wx' });
    }
  } catch (err) {
    if ((err as NodeJS.ErrnoException).code === 'EEXIST') {
      const raced = fromFile();
      if (raced !== null) return raced;
    }
    throw err;
  }
  return { value, source: 'generated', path };
}

/**
 * The token in `path`, null when the file does not exist; throws when it is unusable.
 * `exposed`: group or others could read it (POSIX); the caller rotates it.
 *
 * POSIX: opened with O_NOFOLLOW (a symlink is refused, also one swapped in after a check), then
 * checked on the open descriptor: a regular file, owned by the current user (else a warning and
 * a refusal), mode tightened to 0600 at once when group or others could read it. A platform
 * without O_NOFOLLOW gets lstat instead. Windows does not come here: fromWindowsFile checks the
 * owner and access list before it reads the token.
 */
function readTokenFile(
  path: string,
  uid: number | undefined,
  warn: (message: string) => void,
): { value: string; exposed: boolean } | null {
  const unusable = (why: string): Error =>
    new Error(`admin token ${path} ${why}; remove it and restart`);
  const check = (value: string): string =>
    checkToken(value, `admin token ${path} (delete it and restart to generate a new one)`);

  if (constants.O_NOFOLLOW === undefined) {
    let stat;
    try {
      stat = lstatSync(path);
    } catch (err) {
      if ((err as NodeJS.ErrnoException).code === 'ENOENT') return null;
      throw err;
    }
    if (!stat.isFile()) throw unusable('is not a regular file');
    return { value: check(readFileSync(path, { encoding: 'utf-8' }).trim()), exposed: false };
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
    const exposed = (stat.mode & 0o077) !== 0;
    if (exposed) {
      fchmodSync(fd, 0o600);
      warn(`admin token ${path} was readable by others; its mode is now 0600`);
    }
    return { value: check(readFileSync(fd, { encoding: 'utf-8' }).trim()), exposed };
  } finally {
    closeSync(fd);
  }
}
