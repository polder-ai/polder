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
 *      there the installation's own Python writes the token (writeWindowsTokenFile): a temporary
 *      file created owner-only from the start (a security descriptor at creation, no sharing),
 *      checked, written and renamed into place through its one handle (a file that appeared
 *      meanwhile is never overwritten).
 * With an in-memory database and no POLDER_DATA_DIR there is no state directory: the token is
 * generated in memory and changes on every restart.
 *
 * Rotation: delete the file and restart. A token change invalidates every admin cookie, because
 * the cookie's HMAC key is derived from the token.
 *
 * A file that is not a regular file (a symlink, a directory), belongs to another user, or holds
 * an invalid token stops the boot: the operator decides, not the gateway. On Windows the owner
 * must be the user's SID, or Administrators when the user is a member of that group (enabled or
 * deny-only: a file an elevated run wrote belongs to Administrators, and a later run that is not
 * elevated must still accept it; see ownedBy). A token file that others could read (POSIX: group
 * or other bits; Windows: an allow entry for any other account) is never used again: the gateway
 * writes a new token in its place, with a SECURITY warning.
 *
 * The token is never used from a file that others can read or that cannot be checked (ADR 0011:
 * "readable by the current user only"). On Windows, when the file cannot be written owner-only,
 * or the owner and access list of an existing file cannot be read (whoami or the Python check
 * failing or blocked, no usable POLDER_PYTHON), the gateway warns (SECURITY, with what each step
 * printed) and keeps a token in memory for this run instead.
 *
 * Windows tools: `whoami.exe` and `icacls.exe` by absolute path (the account, and the data folder
 * the gateway creates), and for the token file itself the installation's own Python:
 * `POLDER_PYTHON -I -m polder_sdk.winacl read|write|replace <file>`, which reads the owner and
 * access list, and writes the file owner-only, in-process with ctypes (icacls prints no owner, and
 * Node.js cannot create a file with a security descriptor). tools/run-all.py sets POLDER_PYTHON
 * for the gateway only; it must be an absolute path with a drive letter (pythonPath), and the
 * Python starts with a minimal environment (pythonEnv). A gateway started without it keeps a
 * token in memory. No other program is started for the token file, and no script host (#453;
 * admin-token.spec.ts fails on any mention of one in the gateway's sources).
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
  mkdtempSync,
  openSync,
  readFileSync,
  readdirSync,
  renameSync,
  rmdirSync,
  rmSync,
  unlinkSync,
  writeFileSync,
} from 'node:fs';
import { tmpdir } from 'node:os';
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
 * How to run one program: `env` replaces the gateway's environment for it (default: the
 * gateway's own), `input` is written to its stdin (default: none).
 */
export interface RunOptions {
  env?: NodeJS.ProcessEnv;
  input?: string;
}

/**
 * Runs a program without a shell (spawnSync's shape); injectable for specs. `stdout` and
 * `stderr` are its output as text.
 */
export type RunProgram = (
  command: string,
  args: readonly string[],
  options?: RunOptions,
) => { status: number | null; error?: Error; stdout?: string; stderr?: string };

export interface AdminTokenOptions {
  env: NodeJS.ProcessEnv;
  /** The resolved `threads.databasePath` (absolute, or ':memory:'). */
  databasePath: string;
  platform?: NodeJS.Platform;
  warn?: (message: string) => void;
  /**
   * Windows only: runs `icacls.exe` and `whoami.exe` by absolute path, and POLDER_PYTHON for the
   * token file (default: runWithoutShell).
   */
  run?: RunProgram;
  /** POSIX only: the current user id (default: process.getuid()). */
  uid?: number;
}

/**
 * The default RunProgram: spawnSync without a shell, hidden, stdout and stderr as UTF-8 text, at
 * most 30 s.
 */
export const runWithoutShell: RunProgram = (command, args, options = {}) => {
  const result = spawnSync(command, [...args], {
    shell: false,
    windowsHide: true,
    stdio: [options.input === undefined ? 'ignore' : 'pipe', 'pipe', 'pipe'],
    encoding: 'utf-8',
    timeout: 30_000,
    env: options.env ?? process.env,
    ...(options.input === undefined ? {} : { input: options.input }),
  });
  return {
    status: result.status,
    error: result.error,
    stdout: result.stdout,
    stderr: result.stderr,
  };
};

/** Where Windows lives when the environment does not say (or says something odd). */
const DEFAULT_SYSTEM_ROOT = 'C:\\Windows'; // hygiene: allow

/**
 * Whether `raw` is a plain absolute path with a drive letter (`C:\…`): no UNC or device path
 * (`\\server\share`, `\\?\…`), no forward slashes, no control, wildcard or stream (`:`)
 * characters after the drive, no `..` segment.
 */
function isDriveLetterPath(raw: string): boolean {
  return /^[A-Za-z]:\\[^\u0000-\u001f"*?<>|:/]*$/.test(raw) && !/(^|\\)\.\.(\\|$)/.test(raw);
}

/**
 * `SystemRoot` (or `windir`) when it is a plain drive-letter path, else DEFAULT_SYSTEM_ROOT.
 * The Windows tools below run from there by absolute path, never through PATH, so a program
 * called `icacls` in the working directory or on PATH is not run instead.
 */
function systemRoot(env: NodeJS.ProcessEnv): string {
  const raw = (env['SystemRoot'] ?? env['SYSTEMROOT'] ?? env['windir'] ?? '').trim();
  return isDriveLetterPath(raw) ? raw : DEFAULT_SYSTEM_ROOT;
}

/** `icacls.exe` by absolute path (`<SystemRoot>\System32\icacls.exe`); see systemRoot. */
export function icaclsPath(env: NodeJS.ProcessEnv): string {
  return win32.join(systemRoot(env), 'System32', 'icacls.exe');
}

/** `whoami.exe` by absolute path; see systemRoot. */
export function whoamiPath(env: NodeJS.ProcessEnv): string {
  return win32.join(systemRoot(env), 'System32', 'whoami.exe');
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
   * `['LA']` for the computer's built-in Administrator, `['LG']` for its Guest, else empty.
   */
  aliases: readonly string[];
}

/**
 * SDDL writes the computer's built-in Administrator (RID 500) as `LA` and its Guest (RID 501)
 * as `LG`, never by SID. Someone who runs as one of them (the Administrator of Windows Server
 * and of many cloud images) would not recognize their own entries in an access list without
 * this, and their token file would never count as private. Only for an account SID
 * (`S-1-5-21-…`, LOCAL_ACCOUNT_SID) of this computer: see windowsUser.
 */
const USER_ALIASES: Readonly<Record<string, string>> = { '500': 'LA', '501': 'LG' };
/** The prefix of a computer's or a domain's account SIDs; LA and LG name only these. */
const LOCAL_ACCOUNT_SID = 'S-1-5-21-';

/**
 * The current user's SID, and whether it is in Administrators, from `whoami /user /groups /fo
 * csv /nh`: SIDs read the same in every display language, names and attributes do not. Null
 * when whoami fails or prints no SID.
 *
 * An account SDDL may write as an alias (RID 500 or 501, see USER_ALIASES) gets that alias only
 * when its SID starts with `S-1-5-21-` and it is this computer's own account: the domain part of
 * its name (`COMPUTER\name` on the /user line) equals `COMPUTERNAME`, ignoring case. A domain's
 * Administrator, an account whose name has no domain part, or a missing COMPUTERNAME gets none
 * (fail closed: its entries then read as someone else's).
 *
 * On a domain controller there are no local accounts and SDDL writes the domain's Administrator
 * as `LA`, but its /user line names the domain, not the computer: it gets no alias, its own
 * entries read as someone else's, and the token stays in memory (fails closed, with a SECURITY
 * warning). Set POLDER_ADMIN_TOKEN there.
 */
export function windowsUser(env: NodeJS.ProcessEnv, run: RunProgram): WindowsUser | null {
  const result = run(whoamiPath(env), ['/user', '/groups', '/fo', 'csv', '/nh']);
  if (result.error || result.status !== 0 || !result.stdout) return null;
  let sid: string | null = null;
  let name = '';
  let admin = false;
  for (const line of result.stdout.split(/\r?\n/)) {
    const fields = [...line.matchAll(/"([^"]*)"/g)].map((m) => m[1] ?? '');
    // The /user line has two fields (name, SID), a /groups line four (name, type, SID, attributes).
    if (fields.length === 2 && sid === null && SID_PATTERN.test(fields[1] ?? '')) {
      sid = fields[1] ?? null;
      name = fields[0] ?? '';
    } else if (fields.length === 4 && fields[2] === ADMINISTRATORS_SID) {
      admin = true;
    }
  }
  if (sid === null) return null;
  const alias = USER_ALIASES[/-(\d+)$/.exec(sid)?.[1] ?? ''];
  const separator = name.indexOf('\\');
  const domain = separator > 0 ? name.slice(0, separator) : '';
  const computer = (env['COMPUTERNAME'] ?? '').trim();
  const local =
    sid.startsWith(LOCAL_ACCOUNT_SID) &&
    computer !== '' &&
    domain.toUpperCase() === computer.toUpperCase();
  return { sid, admin, aliases: alias !== undefined && local ? [alias] : [] };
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
 * means.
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
 * Whether the DACL at the start of `dacl` (`D:<flags>(<ace>)…`) lets in a trustee other than
 * `userSid` (and `alsoAllowed`); null when `dacl` does not start with `D:`. True for an allow
 * entry that names another trustee, for a null DACL (`NO_ACCESS_CONTROL`), and whenever the
 * entries cannot all be read: a conditional or callback ACE with nested parentheses, or anything
 * else between the last entry and the end (or the SACL, `S:`), fails closed instead of hiding the
 * entries after it. `userAliases` (WindowsUser.aliases) are the SDDL aliases that stand for the
 * user.
 */
function daclGrantsOthers(
  dacl: string,
  userSid: string,
  alsoAllowed: readonly string[],
  userAliases: readonly string[],
): boolean | null {
  const head = /^D:([A-Z_]*)/.exec(dacl);
  if (head === null) return null;
  let rest = dacl.slice(head[0].length);
  const aces: string[][] = [];
  for (let ace = /^\(([^()]*)\)/.exec(rest); ace !== null; ace = /^\(([^()]*)\)/.exec(rest)) {
    aces.push((ace[1] ?? '').split(';'));
    rest = rest.slice(ace[0].length);
  }
  const allowed = new Set([userSid, ...alsoAllowed]);
  return (
    (rest !== '' && !rest.startsWith('S:')) ||
    (head[1] ?? '').includes('NO_ACCESS_CONTROL') ||
    aces.some(
      (ace) =>
        ALLOW_ACE_TYPES.has(ace[0] ?? '') &&
        !allowed.has(trusteeSid(ace[5] ?? '', userSid, userAliases)),
    )
  );
}

/** The SID an SDDL trustee stands for: the user for one of `userAliases`, else SDDL_ALIASES. */
function trusteeSid(trustee: string, userSid: string, userAliases: readonly string[]): string {
  return userAliases.includes(trustee) ? userSid : (SDDL_ALIASES[trustee] ?? trustee);
}

/**
 * Reads an SDDL string (`O:<owner>G:<group>D:<flags>(<ace>)…`) as far as the token check needs
 * it. Null when it has no owner or no DACL. `grantsOthers` follows daclGrantsOthers (the same
 * fail-closed rules as parseDacl). `userAliases` (WindowsUser.aliases) are the SDDL aliases that
 * stand for the user, as owner or trustee.
 */
export function parseSddl(
  sddl: string,
  userSid: string,
  alsoAllowed: readonly string[] = [],
  userAliases: readonly string[] = [],
): WindowsAcl | null {
  const text = sddl.trim();
  const owner = /^O:(S-1-[0-9-]+|[A-Z]{2})(?=G:|D:|S:|$)/.exec(text)?.[1];
  const dacl = /D:[A-Z_]*/.exec(text);
  if (owner === undefined || dacl === null) return null;
  const grantsOthers = daclGrantsOthers(text.slice(dacl.index), userSid, alsoAllowed, userAliases);
  if (grantsOthers === null) return null;
  return { owner: trusteeSid(owner, userSid, userAliases), grantsOthers };
}

/**
 * Reads a DACL on its own (`D:<flags>(<ace>)…`, what `icacls /save` writes; see readDacl), with
 * the rules of parseSddl but without an owner. Null when the text does not start with `D:`.
 */
export function parseDacl(
  dacl: string,
  userSid: string,
  alsoAllowed: readonly string[] = [],
  userAliases: readonly string[] = [],
): { grantsOthers: boolean } | null {
  const grantsOthers = daclGrantsOthers(dacl.trim(), userSid, alsoAllowed, userAliases);
  return grantsOthers === null ? null : { grantsOthers };
}

/**
 * The DACL in the output of `icacls <path> /save <file>`: one line with the object's name, one
 * with its DACL in SDDL (`D:…`). icacls writes UTF-16LE, with or without a byte order mark (FF
 * FE). The bytes are read as UTF-16LE first and kept when a line then starts with `D:` (a name
 * outside Latin-1, such as Cyrillic or CJK, has no 0x00 byte that would tell UTF-16LE apart);
 * else as UTF-8. Null unless there are exactly two non-empty lines, a name and a `D:` line: an
 * empty file, a missing DACL, or the lines of more than one object fail closed.
 */
export function parseIcaclsSave(buffer: Buffer): string | null {
  const decode = (encoding: 'utf16le' | 'utf-8'): string =>
    buffer.toString(encoding).replace(/^\uFEFF/, '');
  const utf16 = decode('utf16le');
  const text = /^\s*D:/m.test(utf16) ? utf16 : decode('utf-8');
  const lines = text.split(/\r?\n/).filter((line) => line.trim() !== '');
  if (lines.length !== 2) return null;
  const [name, dacl] = lines.map((line) => line.trim());
  if (!name || name.startsWith('D:') || !dacl?.startsWith('D:')) return null;
  return dacl;
}

/**
 * The DACL of `path` in SDDL (`D:…`), from `icacls <path> /save <file> /q` (icacls by absolute
 * path, without a shell). The file lives in a new private folder under the temp folder, removed
 * afterwards. Null when icacls fails, when the saved file is not a regular file with one link
 * (lstat: a symbolic link or a hard link to another file is never read), or when its output is
 * not exactly one object with a DACL (see parseIcaclsSave). icacls saves no owner: see
 * ownerAndDaclWithPython for that.
 */
export function readDacl(path: string, env: NodeJS.ProcessEnv, run: RunProgram): string | null {
  let folder: string | null = null;
  try {
    folder = mkdtempSync(join(tmpdir(), 'polder-acl-'));
    const saved = join(folder, 'acl.txt');
    const result = run(icaclsPath(env), [path, '/save', saved, '/q']);
    if (result.error || result.status !== 0) return null;
    const stat = lstatSync(saved);
    if (!stat.isFile() || stat.nlink !== 1) return null;
    return parseIcaclsSave(readFileSync(saved));
  } catch {
    return null;
  } finally {
    if (folder !== null) {
      try {
        rmSync(folder, { recursive: true, force: true });
      } catch {
        // A scanner may hold the file a moment; a leftover in the temp folder holds SIDs only.
      }
    }
  }
}

/**
 * Whether the access list of `path` lets in an account other than `user` (and `alsoAllowed`),
 * read with icacls (readDacl, parseDacl); null when it cannot be read: no SID, icacls failing or
 * blocked, or output that does not parse.
 */
export function daclGrantsOthersOf(
  path: string,
  user: WindowsUser | null,
  env: NodeJS.ProcessEnv,
  run: RunProgram,
  alsoAllowed: readonly string[] = [],
): boolean | null {
  if (user === null) return null;
  const dacl = readDacl(path, env, run);
  if (dacl === null) return null;
  return parseDacl(dacl, user.sid, alsoAllowed, user.aliases)?.grantsOthers ?? null;
}

/** The variable that names the installation's own Python (absolute; set by tools/run-all.py). */
export const PYTHON_ENV = 'POLDER_PYTHON';

/**
 * POLDER_PYTHON when it is a plain absolute path with a drive letter (`C:\…\python.exe`, see
 * isDriveLetterPath), else null: unset, relative, padded, a UNC or device path (`\\server\…`,
 * `\\?\…`), or with a `..` segment. Never looked up through PATH or the working directory. A
 * path that does not exist fails when it is started (fail closed, like a Python that fails).
 */
export function pythonPath(env: NodeJS.ProcessEnv): string | null {
  const raw = env[PYTHON_ENV] ?? '';
  return isDriveLetterPath(raw) ? raw : null;
}

/**
 * The whole environment the Python check starts with: only `SystemRoot` (systemRoot), which
 * Windows programs expect. None of the gateway's own variables (tokens, keys, PYTHON*): it needs
 * none, and `-I` ignores PYTHON* variables anyway.
 */
export function pythonEnv(env: NodeJS.ProcessEnv): Record<string, string> {
  return { SystemRoot: systemRoot(env) };
}

/** Exit codes of `polder_sdk.winacl` besides 0 and 2 (see packages/sdk/src/polder_sdk/winacl.py). */
export const WINACL_EXISTS = 3;
export const WINACL_IN_USE = 4;

/** What `python -m polder_sdk.winacl write|replace <path>` prints: exactly these keys. */
export interface WinaclAnswer {
  /** The file's owner as a SID (`S-1-…`), never an SDDL alias. */
  owner: string;
  /** Its DACL in SDDL (`D:…`), for messages only. */
  dacl: string;
  /** Whether an allow entry names anyone but `sid`, compared by SID in-process. */
  grants_others: boolean;
  /** The account the check ran as. */
  sid: string;
}

/**
 * What `read` prints: the keys of WinaclAnswer, and which file they were read from, through the
 * one handle polder_sdk.winacl opened (a reparse point at the path is refused, never followed).
 */
export interface WinaclReadAnswer extends WinaclAnswer {
  /** The volume serial number (`dwVolumeSerialNumber` of GetFileInformationByHandle, 32 bits). */
  volume: bigint;
  /** The file index (`nFileIndexHigh << 32 | nFileIndexLow`, 64 bits). */
  file_id: bigint;
}

const SID_TEXT = /^S-1-[0-9]+(-[0-9]+)+$/;
/** A decimal string without a sign or leading zeros (JSON numbers lose digits above 2**53). */
const DECIMAL = /^(0|[1-9][0-9]{0,19})$/;
const MAX_VOLUME = 0xffff_ffffn;
const MAX_FILE_ID = 0xffff_ffff_ffff_ffffn;

/** `value` as a bigint when it is a decimal string of at most `max`, else null. */
function decimal(value: unknown, max: bigint): bigint | null {
  if (typeof value !== 'string' || !DECIMAL.test(value)) return null;
  const number = BigInt(value);
  return number <= max ? number : null;
}

/**
 * Reads the one JSON line of polder_sdk.winacl strictly: a single object, nothing else on the
 * output, with exactly the keys `dacl` (SDDL starting with `D:`), `grants_others` (boolean),
 * `owner` and `sid` (`S-1-…`), and for `read` also `volume` and `file_id` (decimal strings of at
 * most 32 and 64 bits). Null on anything else (fail closed).
 */
export function parseWinacl(stdout: string, command: 'read'): WinaclReadAnswer | null;
export function parseWinacl(stdout: string, command: 'write' | 'replace'): WinaclAnswer | null;
export function parseWinacl(
  stdout: string,
  command: 'read' | 'write' | 'replace',
): WinaclAnswer | WinaclReadAnswer | null {
  const text = stdout.trim();
  if (text === '' || /[\r\n]/.test(text)) return null;
  let raw: unknown;
  try {
    raw = JSON.parse(text);
  } catch {
    return null;
  }
  if (typeof raw !== 'object' || raw === null || Array.isArray(raw)) return null;
  const keys =
    command === 'read'
      ? 'dacl,file_id,grants_others,owner,sid,volume'
      : 'dacl,grants_others,owner,sid';
  if (Object.keys(raw).sort().join(',') !== keys) return null;
  const fields = raw as Record<string, unknown>;
  const { owner, dacl, grants_others: others, sid } = fields;
  if (
    typeof owner !== 'string' ||
    typeof dacl !== 'string' ||
    typeof others !== 'boolean' ||
    typeof sid !== 'string'
  ) {
    return null;
  }
  if (!dacl.startsWith('D:') || !SID_TEXT.test(owner) || !SID_TEXT.test(sid)) return null;
  const answer: WinaclAnswer = { owner, dacl, grants_others: others, sid };
  if (command !== 'read') return answer;
  const volume = decimal(fields['volume'], MAX_VOLUME);
  const fileId = decimal(fields['file_id'], MAX_FILE_ID);
  if (volume === null || fileId === null) return null;
  return { ...answer, volume, file_id: fileId };
}

/**
 * Whether `stats` (Node.js, read with `{ bigint: true }`) describe the file polder_sdk.winacl
 * read: same volume serial number and same file index. libuv (src/win/fs.c, fs__stat_handle and
 * fs__stat_path) fills `dev` with the volume's 32-bit serial number (FileFsVolumeInformation, or
 * the low part of FILE_STAT_BASIC_INFORMATION's) and `ino` with the 64-bit file index
 * (FileInternalInformation, or FILE_STAT_BASIC_INFORMATION's FileId): the values
 * GetFileInformationByHandle reports as dwVolumeSerialNumber and nFileIndexHigh/Low. A file index
 * of 0 identifies nothing (a file system without one), so it never matches.
 */
export function sameFile(
  checked: Pick<WinaclReadAnswer, 'volume' | 'file_id'>,
  stats: { dev: bigint; ino: bigint },
): boolean {
  return checked.file_id !== 0n && stats.dev === checked.volume && stats.ino === checked.file_id;
}

/** The most of a program's output a warning quotes. */
const MAX_QUOTED = 4000;

/**
 * How a run went, for a warning: the command line, the exit status (or why it did not start),
 * and its stderr and stdout on one line each, control characters replaced and cut at MAX_QUOTED.
 * Only for runs whose output holds no secret (polder_sdk.winacl never prints the token).
 */
export function describeRun(
  command: string,
  args: readonly string[],
  result: ReturnType<RunProgram>,
): string {
  const quote = (text: string | undefined): string => {
    const flat = (text ?? '')
      .split(/\r?\n/)
      .map((line) => line.replace(/[\u0000-\u001f\u007f]/g, ' ').trim())
      .filter((line) => line !== '')
      .join(' | ');
    return flat.length > MAX_QUOTED ? `${flat.slice(0, MAX_QUOTED)}…` : flat || '(nothing)';
  };
  const how = result.error
    ? `did not run (${(result.error as NodeJS.ErrnoException).code ?? result.error.message})`
    : `exited with ${result.status === null ? 'no status (timed out or killed)' : result.status}`;
  return `${[command, ...args].join(' ')} ${how}; stderr: ${quote(result.stderr)}; stdout: ${quote(result.stdout)}`;
}

/**
 * Owner and access list of an existing token file for `user`, read by the installation's own
 * Python (pythonPath): `<POLDER_PYTHON> -I -m polder_sdk.winacl read <path>`, without a shell,
 * hidden, with a minimal environment (pythonEnv) and the usual timeout (runWithoutShell). Null
 * when they cannot be read: no SID, no usable POLDER_PYTHON, Python failing or blocked (then
 * `warn` gets what it printed; also when `path` is a reparse point, which it refuses), output
 * that does not parse (parseWinacl), or a `sid` other than whoami's (the check ran as another
 * account). The answer names the file it was read from (`volume`, `file_id`; see sameFile).
 */
export function ownerAndDaclWithPython(
  path: string,
  user: WindowsUser | null,
  env: NodeJS.ProcessEnv,
  run: RunProgram,
  warn: (message: string) => void = () => undefined,
): WinaclReadAnswer | null {
  if (user === null) return null;
  const python = pythonPath(env);
  if (python === null) return null;
  const args = ['-I', '-m', 'polder_sdk.winacl', 'read', path];
  const result = run(python, args, { env: pythonEnv(env) });
  const answer =
    result.error || result.status !== 0 ? null : parseWinacl(result.stdout ?? '', 'read');
  if (answer === null || answer.sid !== user.sid) {
    warn(`could not check admin token ${path}: ${describeRun(python, args, result)}`);
    return null;
  }
  return answer;
}

/**
 * The owner rule: the user's SID, or Administrators when the user is a member (enabled or
 * deny-only, whoami's `admin`). An elevated process's files belong to Administrators by default,
 * so a gateway that is not elevated accepts a token file its elevated run wrote. Files this
 * gateway writes are owned by the user's SID itself (polder_sdk.winacl sets the owner).
 */
export function ownedBy(owner: string, user: WindowsUser): boolean {
  return owner === user.sid || (user.admin && owner === ADMINISTRATORS_SID);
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

/** What existingWindowsFile found; `checked`: the answer for the private file it checked. */
type ExistingWindowsFile =
  | { state: 'unknown' }
  | { state: 'replaced' }
  | { state: 'exposed' }
  | { state: 'private'; checked: WinaclReadAnswer };

/**
 * Windows: the state of the existing token file `path`, which lstat read as `before`.
 * `private`: owned by this user (ownedBy) and readable by this user only. `exposed`: owned by
 * this user, but others may read it. `unknown`: its owner and access list cannot be read (no SID,
 * no usable POLDER_PYTHON, the Python check failing or blocked, a reparse point); the caller then
 * does not trust the file, since a token planted by someone else would pass unseen. `replaced`:
 * the Python checked another file than `before` (sameFile), so nothing is known about this one.
 * Throws when the checked file is `before` and belongs to someone else.
 */
function existingWindowsFile(
  path: string,
  ctx: WindowsContext,
  before: { dev: bigint; ino: bigint },
): ExistingWindowsFile {
  const user = ctx.user();
  const acl = ownerAndDaclWithPython(path, user, ctx.env, ctx.run, ctx.warn);
  if (user === null || acl === null) return { state: 'unknown' };
  if (!sameFile(acl, before)) return { state: 'replaced' };
  if (!ownedBy(acl.owner, user)) {
    ctx.warn(`admin token ${path} belongs to ${acl.owner}, not to this user; refused`);
    throw new Error(`admin token ${path} belongs to another user; remove it and restart`);
  }
  return acl.grants_others ? { state: 'exposed' } : { state: 'private', checked: acl };
}

/**
 * Windows: write `value` to `path` without it ever being readable by others, with the
 * installation's own Python: `<POLDER_PYTHON> -I -m polder_sdk.winacl write|replace <path>`, the
 * token on stdin (never on the command line or in the environment), a minimal environment
 * (pythonEnv). It creates a temporary file next to `path` owner-only from the start (owner this
 * account, an access list that grants only this account, no sharing), marked for deletion until
 * the end, checks that owner and list through the handle, writes the token, and renames the file
 * to `path` through the same handle: `write` never over an existing file (exit 3: EEXIST here),
 * `replace` over the old one (exit 4: EBUSY here, a sharing violation: another process holds it
 * open; an access-denied rename is exit 2, a plain failure, since permissions can cause it too).
 * No other account can open the temporary file at any moment, and the file that was checked is
 * the one written and renamed, whatever happens to names in the folder meanwhile. What is left:
 * an account with Full Control on the data folder (delete child) can still delete or replace the
 * finished token file, like any file there; the gateway warns about such a data folder at start
 * (ensurePrivateDataDir).
 *
 * Returns null when the token was written, else why not (for memoryToken); a failed run's steps
 * (each with its win32 error code, and the temporary file's owner and access list as read back)
 * are in a warning before. Throws EEXIST or EBUSY as above.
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
  const python = pythonPath(ctx.env);
  if (python === null) {
    return (
      `${PYTHON_ENV} is not the absolute path (with a drive letter) of Polder's Python, which ` +
      'writes the file owner-only'
    );
  }
  const args = ['-I', '-m', 'polder_sdk.winacl', replace ? 'replace' : 'write', path];
  const result = ctx.run(python, args, { env: pythonEnv(ctx.env), input: `${value}\n` });
  if (!result.error && (result.status === WINACL_EXISTS || result.status === WINACL_IN_USE)) {
    const code = result.status === WINACL_EXISTS ? 'EEXIST' : 'EBUSY';
    throw Object.assign(new Error(`${code}: admin token ${path}`), { code });
  }
  const answer =
    result.error || result.status !== 0
      ? null
      : parseWinacl(result.stdout ?? '', replace ? 'replace' : 'write');
  if (
    answer === null ||
    answer.sid !== user.sid ||
    answer.owner !== user.sid ||
    answer.grants_others
  ) {
    ctx.warn(`could not write admin token ${path}: ${describeRun(python, args, result)}`);
    return replace
      ? "Polder's Python could not replace it with a new owner-only file (see the warning " +
          'before; win32 error 5 there means access was denied: another process may hold the ' +
          "old file open, or the folder's permissions refuse the rename)"
      : "Polder's Python could not write it owner-only (see the warning before)";
  }
  return null;
}

/** Exactly the staging folders earlier gateways made (before #453 they wrote through one). */
const STAGING_NAME = /^\.admin-token\.[0-9a-f]{16}\.staging$/;
/**
 * Exactly the temporary files polder_sdk.winacl writes the token to. One is left only when its
 * Python stops in the instant between clearing the file's deletion mark and the rename.
 */
const TEMPORARY_NAME = /^\.admin-token\.[0-9a-f]{16}\.tmp$/;
/** A leftover younger than this may belong to a gateway that is starting right now. */
const STALE_STAGING_MS = 60_000;

/**
 * Windows: removes what a crashed gateway left in `dir`: staging folders of earlier versions and
 * temporary token files. Only entries whose name matches STAGING_NAME or TEMPORARY_NAME exactly,
 * that lstat reads as a real directory or a regular file, as the name says (a link or junction
 * is skipped, never followed), and that are older than STALE_STAGING_MS. Inside a staging folder,
 * only a regular file named `admin-token` is removed; the folder itself with a non-recursive
 * rmdir.
 */
function removeStaleStaging(dir: string, warn: (message: string) => void, now = Date.now()): void {
  let names: string[];
  try {
    names = readdirSync(dir);
  } catch {
    return;
  }
  for (const name of names.filter((n) => TEMPORARY_NAME.test(n))) {
    const temporary = join(dir, name);
    try {
      const stat = lstatSync(temporary);
      if (stat.isSymbolicLink() || !stat.isFile()) {
        warn(`left ${temporary} alone: it is not a regular file`);
        continue;
      }
      if (now - stat.mtimeMs >= STALE_STAGING_MS) unlinkSync(temporary);
    } catch (err) {
      warn(`could not remove ${temporary} (${(err as NodeJS.ErrnoException).code ?? 'error'})`);
    }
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
      // EBUSY: polder_sdk.winacl's exit 4, a sharing violation (never access denied).
      const held =
        code === 'EBUSY'
          ? ': another process holds the old token file open; close it (or restart that program)'
          : '';
      return memoryToken(path, warn, `it could not be replaced (${code}${held})`);
    }
    return { value, source: 'generated', path };
  };

  /**
   * Windows: the token of the existing file. Read only when all three name the same file (same
   * volume serial number and file index, sameFile): lstat of the path before the check (a plain
   * file, not a link); polder_sdk.winacl's `read`, which opens the path without following a
   * reparse point and reads the identity, owner and access list through that one handle; and
   * fstat of the descriptor the token is then read from. And only when that owner and access
   * list passed (existingWindowsFile). So the token comes from the file that was checked, even if
   * names in the folder change meanwhile. Null when there is no file.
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
    const replaced = 'it was replaced while its permissions were checked';
    const existing = existingWindowsFile(path, ctx, before);
    if (existing.state === 'unknown') {
      return memoryToken(
        path,
        warn,
        'its owner and permissions cannot be read (whoami or the Python check failed or is ' +
          `blocked, or ${PYTHON_ENV} is not an absolute path with a drive letter)`,
      );
    }
    if (existing.state === 'replaced') return memoryToken(path, warn, replaced);
    if (existing.state === 'exposed') return rotate();
    const fd = openSync(path, 'r');
    try {
      const after = fstatSync(fd, { bigint: true });
      if (!after.isFile() || !sameFile(existing.checked, after)) {
        return memoryToken(path, warn, replaced);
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
      // Windows ignores the mode: Polder's Python writes the file owner-only from the start.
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
