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
 *      meanwhile is never overwritten), in a directory it creates private from the start
 *      (createDataFolder) when there is none.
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
 * or the owner and access list of an existing file cannot be read (the Python check failing or
 * blocked, no usable POLDER_PYTHON), the gateway warns (SECURITY, with what each step printed)
 * and keeps a token in memory for this run instead.
 *
 * Windows: the gateway starts one program only, the installation's own Python, once per check:
 * `POLDER_PYTHON -I -m polder_sdk.winacl read|write|replace <file>` for the token file, and
 * `mkdir|folder <folder>` for a data folder (createDataFolder, checkDataFolder). It reads the
 * account (its SID and whether it is in Administrators, from the process token), owners and
 * access lists, writes the token file owner-only, and creates a new data folder private from the
 * start, all in-process with ctypes (Node.js cannot create a file or folder with a security
 * descriptor, and no in-box tool but a script host prints a file's owner). tools/run-all.py sets
 * POLDER_PYTHON for the gateway only; it must be an absolute path with a drive letter
 * (pythonPath), and the Python starts with a minimal environment (pythonEnv). A gateway started
 * without it (`pnpm --filter @polder-ai/api dev` or `start` without the variable) keeps a token
 * in memory, creates no token folder, and warns (SECURITY) that it cannot check or create its
 * data folders. No other program is started: no script host, and none of the Windows
 * tools for accounts and access lists that earlier versions ran (#453; admin-token.spec.ts fails
 * on any mention of one in the gateway's sources).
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
  readdirSync,
  renameSync,
  rmdirSync,
  rmSync,
  unlinkSync,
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
  /** Windows only: runs POLDER_PYTHON for the token file and its folder (default: runWithoutShell). */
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
 * `SystemRoot` (or `windir`) when it is a plain drive-letter path, else DEFAULT_SYSTEM_ROOT: the
 * one variable the Python check gets (pythonEnv).
 */
function systemRoot(env: NodeJS.ProcessEnv): string {
  const raw = (env['SystemRoot'] ?? env['SYSTEMROOT'] ?? env['windir'] ?? '').trim();
  return isDriveLetterPath(raw) ? raw : DEFAULT_SYSTEM_ROOT;
}

/** The well-known SID of the local Administrators group (`BA` in SDDL). */
export const ADMINISTRATORS_SID = 'S-1-5-32-544';

/** The account the gateway runs as, on Windows, as polder_sdk.winacl `read` reports it. */
export interface WindowsUser {
  /** The user's SID (`S-1-5-21-…`), from the process token (TokenUser). */
  sid: string;
  /** A member of the local Administrators group (enabled or deny-only, from TokenGroups). */
  admin: boolean;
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

/**
 * The commands of polder_sdk.winacl: `read`, `write` and `replace` for the token file, `folder`
 * (check), `mkdir` (create private) and `limit` (make private, then check; the gateway no longer
 * runs it) for a data folder.
 */
export type WinaclCommand = 'read' | 'write' | 'replace' | 'folder' | 'mkdir' | 'limit';

/** What `python -m polder_sdk.winacl write|replace <path>` prints: exactly these keys. */
export interface WinaclAnswer {
  /** The owner as a SID (`S-1-…`), never an SDDL alias. */
  owner: string;
  /** Its DACL in SDDL (`D:…`), for messages only. */
  dacl: string;
  /**
   * Whether an allow entry names anyone but `sid`, compared by SID in-process; for a folder,
   * anyone but `sid`, SYSTEM, Administrators and CREATOR OWNER.
   */
  grants_others: boolean;
  /** The account the check ran as. */
  sid: string;
}

/** What `mkdir` and `limit` print: the keys of WinaclAnswer and `admin`. */
export interface WinaclFolderAnswer extends WinaclAnswer {
  /** The account is a member of Administrators (enabled or deny-only); for ownedBy. */
  admin: boolean;
}

/**
 * What `folder` prints: the keys of WinaclFolderAnswer, and the owner of the link or junction at
 * the path itself (null when the path is no reparse point; `owner` is the folder it leads to).
 */
export interface WinaclFolderCheckAnswer extends WinaclFolderAnswer {
  link_owner: string | null;
}

/**
 * What `read` prints: the keys of WinaclAnswer, whether the account is in Administrators, and
 * which file they were read from, through the one handle polder_sdk.winacl opened (a reparse
 * point at the path is refused, never followed).
 */
export interface WinaclReadAnswer extends WinaclAnswer {
  /** The account is a member of Administrators (enabled or deny-only); for ownedBy. */
  admin: boolean;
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

/** The keys each command prints, sorted. */
const WINACL_KEYS: Readonly<Record<WinaclCommand, string>> = {
  read: 'admin,dacl,file_id,grants_others,owner,sid,volume',
  write: 'dacl,grants_others,owner,sid',
  replace: 'dacl,grants_others,owner,sid',
  folder: 'admin,dacl,grants_others,link_owner,owner,sid',
  mkdir: 'admin,dacl,grants_others,owner,sid',
  limit: 'admin,dacl,grants_others,owner,sid',
};

/**
 * Reads the one JSON line of polder_sdk.winacl strictly: a single object, nothing else on the
 * output, with exactly the keys of its command (WINACL_KEYS): `dacl` (SDDL starting with `D:`),
 * `grants_others` (boolean), `owner` and `sid` (`S-1-…`); for `read`, `folder`, `mkdir` and
 * `limit` also `admin` (boolean); for `read` also `volume` and `file_id` (decimal strings of at
 * most 32 and 64 bits); for `folder` also `link_owner` (`S-1-…` or null). Null on anything else
 * (fail closed).
 */
export function parseWinacl(stdout: string, command: 'read'): WinaclReadAnswer | null;
export function parseWinacl(stdout: string, command: 'folder'): WinaclFolderCheckAnswer | null;
export function parseWinacl(stdout: string, command: 'mkdir' | 'limit'): WinaclFolderAnswer | null;
export function parseWinacl(stdout: string, command: 'write' | 'replace'): WinaclAnswer | null;
export function parseWinacl(
  stdout: string,
  command: WinaclCommand,
): WinaclAnswer | WinaclFolderAnswer | WinaclFolderCheckAnswer | WinaclReadAnswer | null {
  const text = stdout.trim();
  if (text === '' || /[\r\n]/.test(text)) return null;
  let raw: unknown;
  try {
    raw = JSON.parse(text);
  } catch {
    return null;
  }
  if (typeof raw !== 'object' || raw === null || Array.isArray(raw)) return null;
  if (Object.keys(raw).sort().join(',') !== WINACL_KEYS[command]) return null;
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
  if (command === 'write' || command === 'replace') return answer;
  const admin = fields['admin'];
  if (typeof admin !== 'boolean') return null;
  if (command === 'mkdir' || command === 'limit') return { ...answer, admin };
  if (command === 'folder') {
    const link = fields['link_owner'];
    if (link !== null && (typeof link !== 'string' || !SID_TEXT.test(link))) return null;
    return { ...answer, admin, link_owner: link };
  }
  const volume = decimal(fields['volume'], MAX_VOLUME);
  const fileId = decimal(fields['file_id'], MAX_FILE_ID);
  if (volume === null || fileId === null) return null;
  return { ...answer, admin, volume, file_id: fileId };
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
 * Owner and access list of an existing token file, and the account (its SID and whether it is in
 * Administrators), read by the installation's own Python (pythonPath): `<POLDER_PYTHON> -I -m
 * polder_sdk.winacl read <path>`, without a shell, hidden, with a minimal environment (pythonEnv)
 * and the usual timeout (runWithoutShell). Null when they cannot be read: no usable
 * POLDER_PYTHON, Python failing or blocked (then `warn` gets what it printed; also when `path` is
 * a reparse point, which it refuses), or output that does not parse (parseWinacl). The answer
 * names the file it was read from (`volume`, `file_id`; see sameFile).
 */
export function ownerAndDaclWithPython(
  path: string,
  env: NodeJS.ProcessEnv,
  run: RunProgram,
  warn: (message: string) => void = () => undefined,
): WinaclReadAnswer | null {
  const python = pythonPath(env);
  if (python === null) return null;
  const args = ['-I', '-m', 'polder_sdk.winacl', 'read', path];
  const result = run(python, args, { env: pythonEnv(env) });
  const answer =
    result.error || result.status !== 0 ? null : parseWinacl(result.stdout ?? '', 'read');
  if (answer === null) {
    warn(`could not check admin token ${path}: ${describeRun(python, args, result)}`);
    return null;
  }
  return answer;
}

/**
 * The owner rule: the user's SID, or Administrators when the user is a member (enabled or
 * deny-only, polder_sdk.winacl's `admin`). An elevated process's files belong to Administrators
 * by default, so a gateway that is not elevated accepts a token file its elevated run wrote.
 * Files this gateway writes are owned by the user's SID itself (polder_sdk.winacl sets the owner).
 */
export function ownedBy(owner: string, user: WindowsUser): boolean {
  return owner === user.sid || (user.admin && owner === ADMINISTRATORS_SID);
}

/**
 * The account the Windows checks of one caller ran as: null until the first answer of
 * polder_sdk.winacl names it; every later answer must name the same (an answer for another
 * account counts as a failed check).
 */
export interface WindowsAccount {
  sid: string | null;
}

/** Whether something (a file, a folder, a link) exists at `path`; lstat, never followed. */
export function pathExists(path: string): boolean {
  try {
    lstatSync(path);
    return true;
  } catch (err) {
    return (err as NodeJS.ErrnoException).code !== 'ENOENT';
  }
}

/**
 * `dir` as polder_sdk.winacl takes a folder: absolute (win32.resolve, never a relative path the
 * Python would read against its own working directory). Null for what it refuses: a drive root
 * (`C:\`), a share root (`\\server\share`), or a device path (`\\?\…`, `\\.\…`).
 */
export function winaclFolder(dir: string): string | null {
  const absolute = win32.resolve(dir);
  if (/^[\\/]{2}[?.][\\/]/.test(absolute)) return null;
  return win32.parse(absolute).base === '' ? null : absolute;
}

/** Why a data folder is not checked or created when POLDER_PYTHON is not usable. */
const NO_PYTHON =
  `${PYTHON_ENV} is not the absolute path (with a drive letter) of Polder's Python; ` +
  "start Polder with `polder start`, or set it to Polder's Python for a development start";
/** Why a data folder is not checked or created when winaclFolder refuses it. */
const UNSUPPORTED_FOLDER =
  'a drive root, a share root or a device path is not supported as a data folder';

/**
 * Windows: checks the existing data folder `dir` with the installation's own Python (pythonPath,
 * pythonEnv, runWithoutShell): `<POLDER_PYTHON> -I -m polder_sdk.winacl folder <dir>` (winaclFolder),
 * one process and no other program. It changes nothing, and follows a junction to the folder it
 * leads to (a data folder moved elsewhere on purpose), reporting who owns the junction itself.
 * Never throws; a `SECURITY:` warning for each problem: the folder belongs to another account
 * (ownedBy; that account can let anyone in), a link or junction at `dir` belongs to another
 * account (it can point it elsewhere), the folder lets in any account but this one, SYSTEM,
 * Administrators and CREATOR OWNER (decided by SID in polder_sdk.winacl), or the check cannot
 * run, fails, or answers for another account than `account` (then nothing is known).
 */
export function checkDataFolder(
  dir: string,
  env: NodeJS.ProcessEnv,
  run: RunProgram,
  warn: (message: string) => void,
  account: WindowsAccount = { sid: null },
): void {
  const python = pythonPath(env);
  const folder = winaclFolder(dir);
  let why = folder === null ? UNSUPPORTED_FOLDER : NO_PYTHON;
  if (python !== null && folder !== null) {
    const args = ['-I', '-m', 'polder_sdk.winacl', 'folder', folder];
    const result = run(python, args, { env: pythonEnv(env) });
    const answer =
      result.error || result.status !== 0 ? null : parseWinacl(result.stdout ?? '', 'folder');
    if (answer !== null && account.sid !== null && answer.sid !== account.sid) {
      why = `the check ran as ${answer.sid}, not ${account.sid}`;
    } else if (answer !== null) {
      account.sid = answer.sid;
      if (!ownedBy(answer.owner, answer)) {
        warn(
          `SECURITY: data folder ${dir} belongs to ${answer.owner}, not to your account, which ` +
            'can let any account read it; take ownership of it or use another folder ' +
            '(Properties > Security > Advanced; see Troubleshooting in the Polder docs)',
        );
      }
      if (answer.link_owner !== null && !ownedBy(answer.link_owner, answer)) {
        warn(
          `SECURITY: data folder ${dir} is a link or junction that belongs to ` +
            `${answer.link_owner}, not to your account, which can point it at another folder; ` +
            'replace it with a folder or a link of your own',
        );
      }
      if (answer.grants_others) {
        warn(
          `SECURITY: data folder ${dir} can be read by other accounts; limit it to your account ` +
            '(Properties > Security; see Troubleshooting in the Polder docs)',
        );
      }
      return;
    } else {
      why = describeRun(python, args, result);
    }
  }
  warn(`SECURITY: could not read the permissions of data folder ${dir} (${why})`);
}

/** What createDataFolder did. */
export type NewDataFolder = 'created' | 'exists' | 'failed';

/**
 * Windows: creates the data folder `dir`, and each missing folder above it, private to this
 * account from the moment it exists, with the installation's own Python: `<POLDER_PYTHON> -I -m
 * polder_sdk.winacl mkdir <dir>` (winaclFolder). The Python gives each new folder a security
 * descriptor at creation (owner this account; a protected access list that grants it alone full
 * control, inherited by what is made in it), so no other account can recreate or take the folder
 * between its creation and a later limit, and reads it back.
 *
 * `created`: done, and the answer checks out (owned by the account it names, which is `account`'s
 * when that is known, and nobody else let in). `exists`: something was there already (exit 3;
 * never changed or followed); the caller checks it (checkDataFolder). `failed`: not created
 * private, with a `SECURITY:` warning that says why: no usable POLDER_PYTHON, a folder
 * winaclFolder refuses, the Python failing (a file system without permissions, such as FAT or
 * exFAT, fails its read-back), or an answer that does not check out. `dir` may exist then (the
 * Python made it, but the answer did not check out), or not.
 */
export function createDataFolder(
  dir: string,
  env: NodeJS.ProcessEnv,
  run: RunProgram,
  warn: (message: string) => void,
  account: WindowsAccount = { sid: null },
): NewDataFolder {
  const python = pythonPath(env);
  const folder = winaclFolder(dir);
  let why = folder === null ? UNSUPPORTED_FOLDER : NO_PYTHON;
  if (python !== null && folder !== null) {
    const args = ['-I', '-m', 'polder_sdk.winacl', 'mkdir', folder];
    const result = run(python, args, { env: pythonEnv(env) });
    if (!result.error && result.status === WINACL_EXISTS) return 'exists';
    const answer =
      result.error || result.status !== 0 ? null : parseWinacl(result.stdout ?? '', 'mkdir');
    if (answer !== null && account.sid !== null && answer.sid !== account.sid) {
      why = `it ran as ${answer.sid}, not ${account.sid}`;
    } else if (answer !== null && answer.owner === answer.sid && !answer.grants_others) {
      account.sid = answer.sid;
      return 'created';
    } else {
      why = describeRun(python, args, result);
    }
  }
  warn(`SECURITY: could not create data folder ${dir} private to your account (${why})`);
  return 'failed';
}

/**
 * What the Windows checks of one loadOrCreateAdminToken call share. `sid`: the account the first
 * answer of polder_sdk.winacl named; every later answer must name the same.
 */
interface WindowsContext extends WindowsAccount {
  env: NodeJS.ProcessEnv;
  run: RunProgram;
  warn: (message: string) => void;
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
 * this user, but others may read it. `unknown`: its owner and access list cannot be read (no
 * usable POLDER_PYTHON, the Python check failing or blocked, a reparse point, or a check that
 * names another account than an earlier one of this start); the caller then
 * does not trust the file, since a token planted by someone else would pass unseen. `replaced`:
 * the Python checked another file than `before` (sameFile), so nothing is known about this one.
 * Throws when the checked file is `before` and belongs to someone else.
 */
function existingWindowsFile(
  path: string,
  ctx: WindowsContext,
  before: { dev: bigint; ino: bigint },
): ExistingWindowsFile {
  const acl = ownerAndDaclWithPython(path, ctx.env, ctx.run, ctx.warn);
  if (acl === null) return { state: 'unknown' };
  if (ctx.sid !== null && acl.sid !== ctx.sid) {
    ctx.warn(`could not check admin token ${path}: the check ran as ${acl.sid}, not ${ctx.sid}`);
    return { state: 'unknown' };
  }
  ctx.sid = acl.sid;
  if (!sameFile(acl, before)) return { state: 'replaced' };
  if (!ownedBy(acl.owner, acl)) {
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
 * are in a warning before. An answer that names another account than an earlier check of this
 * start (ctx.sid), or a file not owned by the account it names, counts as a failure. Throws
 * EEXIST or EBUSY as above.
 */
function writeWindowsTokenFile(
  path: string,
  value: string,
  ctx: WindowsContext,
  replace = false,
): string | null {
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
    (ctx.sid !== null && answer.sid !== ctx.sid) ||
    answer.owner !== answer.sid ||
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

  const windows: WindowsContext | null =
    platform === 'win32' ? { env, run, warn, sid: null } : null;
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
        'its owner and permissions cannot be read (the Python check failed or is blocked, or ' +
          `${PYTHON_ENV} is not an absolute path with a drive letter)`,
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

  const folder = dirname(path);
  if (windows === null) {
    mkdirSync(folder, { recursive: true, mode: 0o700 });
  } else if (pythonPath(env) !== null && !pathExists(folder)) {
    // Windows ignores the mode: Polder's Python creates the folder private from the start
    // (without it, no token file is written, so no folder is made: memoryToken below says why).
    const made = createDataFolder(folder, env, run, warn, windows);
    if (made === 'exists') checkDataFolder(folder, env, run, warn, windows);
    // `failed` warned (SECURITY); the token file itself is still written owner-only.
    if (made === 'failed') mkdirSync(folder, { recursive: true });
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
