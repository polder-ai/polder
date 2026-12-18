/**
 * The admin token: POLDER_ADMIN_TOKEN wins, else the file in POLDER_DATA_DIR or next to the
 * threads database, created once with mode 0600 (the mode checks are skipped on Windows, which
 * has no POSIX modes: there the token file and its folder are written and checked by fake runs of
 * POLDER_PYTHON (`-m polder_sdk.winacl`, which follows the real module's behavior: owner as a SID,
 * aliases resolved by Windows, the account and its Administrators membership, the volume and file
 * id of the file it read, exit 3 and 4); no other program, #453), and once for real on a Windows
 * host, with the repository's Python.
 */

import fs, {
  existsSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  readdirSync,
  renameSync,
  rmSync,
  statSync,
  symlinkSync,
  utimesSync,
  writeFileSync,
  chmodSync,
} from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join, relative, resolve, win32 } from 'node:path';

import {
  ADMINISTRATORS_SID,
  ADMIN_TOKEN_FILE,
  PYTHON_ENV,
  type RunOptions,
  type RunProgram,
  type WindowsAccount,
  WINACL_EXISTS,
  WINACL_IN_USE,
  type WinaclCommand,
  adminTokenPath,
  checkDataFolder,
  createDataFolder,
  describeRun,
  generateAdminToken,
  loadOrCreateAdminToken,
  ownedBy,
  parseWinacl,
  pythonEnv,
  pythonPath,
  runWithoutShell,
  sameFile,
} from './admin-token';

const posix = process.platform !== 'win32';
const posixIt = posix ? it : it.skip;

/** Synthetic SIDs (the 21-domain shape, made-up numbers). */
const USER_SID = 'S-1-5-21-1000000001-1000000002-1000000003-1001';
const OTHER_SID = 'S-1-5-21-1000000001-1000000002-1000000003-1002';
const OWNER_ONLY_SDDL = `O:${USER_SID}G:DUD:PAI(A;;FA;;;${USER_SID})`;
/** The DACL of a folder made private to the user (polder_sdk.winacl `mkdir`). */
const OWNER_ONLY_DACL = `D:PAI(A;OICI;FA;;;${USER_SID})`;
/** This computer's built-in Administrator (RID 500), which SDDL writes as `LA`. */
const BUILTIN_ADMIN_SID = 'S-1-5-21-1000000001-1000000002-1000000003-500';
/** This computer's built-in Guest (RID 501), which SDDL writes as `LG`. */
const GUEST_SID = 'S-1-5-21-1000000001-1000000002-1000000003-501';
/** A stand-in for the installation's Python: the fake runner answers for this path. */
const FAKE_PYTHON = 'D:\\Polder\\runtime\\python\\python.exe'; // hygiene: allow
const WIN_ENV = {
  SystemRoot: 'D:\\WinRoot', // hygiene: allow
  USERNAME: 'alex',
  USERDOMAIN: 'EXAMPLE',
  [PYTHON_ENV]: FAKE_PYTHON,
  // A secret of the gateway's environment that its Python must not get.
  POLDER_FILESYSTEM_PROJECTS_TOKEN: 'projects-token-of-this-run',
};
/** The arguments the gateway passes its Python for `path`. */
const winaclArgs = (command: WinaclCommand, path: string): string[] => [
  '-I',
  '-m',
  'polder_sdk.winacl',
  command,
  path,
];

/**
 * The gateway's environment on a host: the process's own (on Windows with `COMPUTERNAME`,
 * `SystemRoot`, …, as run-all passes it), without a token or data folder from outside, and on
 * Windows POLDER_PYTHON: the variable when set, else the repository's virtual environment
 * (`uv sync`; the CI job makes one).
 */
const HOST_ENV: NodeJS.ProcessEnv = {
  ...process.env,
  POLDER_ADMIN_TOKEN: '',
  POLDER_DATA_DIR: '',
  ...(process.platform === 'win32'
    ? {
        [PYTHON_ENV]:
          process.env[PYTHON_ENV] ??
          resolve(process.cwd(), '..', '..', '.venv', 'Scripts', 'python.exe'),
      }
    : {}),
};

/**
 * On a Windows host without that Python (no `uv sync` yet) the specs that write a real token file
 * are skipped, with the reason in their name, instead of failing. Never in CI (`CI` is set there):
 * the job syncs the environment first, and a missing Python must fail it.
 */
const HOST_PYTHON = HOST_ENV[PYTHON_ENV] ?? '';
const SKIP_HOST_PYTHON =
  process.platform === 'win32' && !process.env['CI'] && !existsSync(HOST_PYTHON);
const hostPythonIt = SKIP_HOST_PYTHON ? it.skip : it;
const windowsHostPythonIt = posix ? it.skip : hostPythonIt;
/** `title`, and when skipped why: no Python at HOST_PYTHON. */
const needsHostPython = (title: string): string =>
  SKIP_HOST_PYTHON
    ? `${title} [skipped: no Python at ${HOST_PYTHON}; run "uv sync" or set ${PYTHON_ENV}]`
    : title;
if (SKIP_HOST_PYTHON) {
  console.warn(
    `admin-token.spec: the real-host token specs are skipped: no Python at ${HOST_PYTHON} ` +
      `(run "uv sync" in the repository, or set ${PYTHON_ENV}); CI always runs them`,
  );
}

/**
 * Test only, never in the gateway (#453): Windows PowerShell by absolute path, in
 * `<SystemRoot>\System32` (the process's own; a host spec only).
 */
function powershellPath(): string {
  const root = process.env['SystemRoot'] ?? process.env['windir'] ?? 'C:\\Windows'; // hygiene: allow
  return win32.join(root, 'System32', 'WindowsPowerShell', 'v1.0', 'powershell.exe');
}

/** The owner and access list of a path, by SID, as a test-only PowerShell read reports them. */
interface HostAcl {
  /** The account PowerShell runs as: the spec's own, which the gateway's Python runs as too. */
  user: string;
  owner: string;
  /** The access list does not inherit from the folder above. */
  protected: boolean;
  rules: { allow: boolean; inherited: boolean; sid: string }[];
}

/**
 * Test only, never in the gateway (#453): Windows PowerShell reads the owner and access list of
 * `path` with .NET types, every account as a SID (no SDDL alias to guess), the path in the
 * environment. The real-host specs use it to see the result by another route than the one under
 * test. Null when PowerShell fails or prints something else.
 */
function readHostAcl(path: string): HostAcl | null {
  const command = [
    "$ErrorActionPreference = 'Stop'",
    '$p = $env:POLDER_ACL_PATH',
    '$t = [System.Security.Principal.SecurityIdentifier]',
    "$s = [System.Security.AccessControl.AccessControlSections]'Owner, Access'",
    '$a = if ([System.IO.Directory]::Exists($p)) ' +
      '{ [System.Security.AccessControl.DirectorySecurity]::new($p, $s) } ' +
      'else { [System.Security.AccessControl.FileSecurity]::new($p, $s) }',
    "'U ' + [System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value",
    "'O ' + $a.GetOwner($t).Value",
    "'P ' + $a.AreAccessRulesProtected",
    'foreach ($r in $a.GetAccessRules($true, $true, $t)) ' +
      "{ 'R ' + $r.AccessControlType + ' ' + $r.IsInherited + ' ' + $r.IdentityReference.Value }",
  ].join('; ');
  const result = runWithoutShell(
    powershellPath(),
    ['-NoLogo', '-NoProfile', '-NonInteractive', '-Command', command],
    { env: { ...process.env, POLDER_ACL_PATH: path } },
  );
  if (result.error || result.status !== 0) return null;
  const acl: HostAcl = { user: '', owner: '', protected: false, rules: [] };
  for (const line of (result.stdout ?? '').split(/\r?\n/)) {
    const [kind, ...rest] = line.trim().split(' ');
    if (kind === 'U') acl.user = rest[0] ?? '';
    else if (kind === 'O') acl.owner = rest[0] ?? '';
    else if (kind === 'P') acl.protected = rest[0] === 'True';
    else if (kind === 'R') {
      acl.rules.push({
        allow: rest[0] === 'Allow',
        inherited: rest[1] === 'True',
        sid: rest[2] ?? '',
      });
    }
  }
  return acl.user.startsWith('S-1-') && acl.owner.startsWith('S-1-') ? acl : null;
}

/**
 * The SIDs Windows gives the SDDL aliases the specs use, as the real polder_sdk.winacl resolves
 * them (ConvertSidToStringSid): `LA` and `LG` are this computer's RID 500 and 501.
 */
const RESOLVED_ALIASES: Readonly<Record<string, string>> = {
  SY: 'S-1-5-18',
  BA: ADMINISTRATORS_SID,
  BU: 'S-1-5-32-545',
  WD: 'S-1-1-0',
  DU: 'S-1-5-21-1000000001-1000000002-1000000003-513',
  LA: BUILTIN_ADMIN_SID,
  LG: GUEST_SID,
};
const resolveTrustee = (trustee: string): string => RESOLVED_ALIASES[trustee] ?? trustee;

/** The volume and file id polder_sdk.winacl prints, as decimal strings. */
interface Identity {
  volume: string;
  file_id: string;
}

/** What polder_sdk.winacl `read` prints as the identity of `path`: Node's own dev and ino. */
function identityOf(path: string): Identity {
  const stats = fs.lstatSync(path, { bigint: true });
  return { volume: String(stats.dev), file_id: String(stats.ino) };
}

/** SYSTEM, Administrators and CREATOR OWNER: what a data folder may grant besides the user. */
const FOLDER_ALSO_ALLOWED = ['S-1-5-18', ADMINISTRATORS_SID, 'S-1-3-0'];

/**
 * What the fake POLDER_PYTHON prints for a file or folder whose security descriptor is `sddl`, as
 * polder_sdk.winacl does: the owner as a SID (an alias resolved, never kept), the DACL part,
 * `grants_others` compared by SID (an allow entry `A` for anyone but `sid` and `also`, any other
 * allow form, or a null DACL), and the account's SID; `extra` holds the keys of the command on
 * top (`read`: `admin` and the file's identity; `folder`: `admin` and `link_owner`; `mkdir`:
 * `admin`). Text that is not `O:…D:…` is printed as is.
 */
function winaclOutput(
  sddl: string,
  sid: string,
  extra?: Record<string, unknown>,
  also: readonly string[] = [],
): string {
  const owner = /^O:(S-1-[0-9-]+|[A-Z]{2})/.exec(sddl)?.[1];
  const at = sddl.indexOf('D:');
  if (owner === undefined || at < 0) return sddl;
  const dacl = sddl.slice(at);
  const aces = [...dacl.matchAll(/\(([^()]*)\)/g)].map((m) => (m[1] ?? '').split(';'));
  const others =
    dacl.startsWith('D:NO_ACCESS_CONTROL') ||
    aces.some(
      ([type, , , , , trustee]) =>
        type !== 'D' && (type !== 'A' || ![sid, ...also].includes(resolveTrustee(trustee ?? ''))),
    );
  const answer = { owner: resolveTrustee(owner), dacl, grants_others: others, sid, ...extra };
  return `${JSON.stringify(answer)}\r\n`;
}

/**
 * What the fake POLDER_PYTHON prints after it wrote a file for `sid`: owner `sid`, an access list
 * that grants only `sid` (SDDL writes RID 500 as LA), as polder_sdk.winacl reads it back.
 */
function writtenOutput(sid: string): string {
  const trustee = sid === BUILTIN_ADMIN_SID ? 'LA' : sid;
  return winaclOutput(`O:${sid}D:P(A;;FA;;;${trustee})`, sid);
}

/**
 * On a Windows host, why a token was not written: the warnings (each failed Python run with its
 * steps, win32 codes and the temporary file's access list), POLDER_PYTHON, and how the owner and
 * access lists of `paths` read: with the Python check (`folder` for a folder, `read` for a file),
 * and with a test-only PowerShell read (SIDs and SDDL only; nothing here holds the token). A spec
 * that expects a written token fails with this text, so a CI log shows the cause.
 */
function windowsDiagnosis(
  warnings: readonly string[],
  paths: readonly string[],
  env: NodeJS.ProcessEnv,
): string {
  const python = pythonPath(env);
  const lines = [
    `warnings: ${JSON.stringify(warnings, null, 1)}`,
    `${PYTHON_ENV}: ${JSON.stringify(env[PYTHON_ENV] ?? null)} -> ${JSON.stringify(python)}`,
  ];
  for (const path of paths) {
    if (python !== null) {
      const folder = existsSync(path) && statSync(path).isDirectory();
      const args = winaclArgs(folder ? 'folder' : 'read', path);
      const result = runWithoutShell(python, args, { env: pythonEnv(env) });
      lines.push(`winacl: ${describeRun(python, args, result)}`);
    }
    // The owner and access list by another route: a test-only PowerShell read.
    lines.push(`readHostAcl(${path}): ${JSON.stringify(readHostAcl(path))}`);
  }
  return lines.join('\n');
}

/** Expects a token written to disk; on Windows a failure says why (windowsDiagnosis). */
function expectGenerated(
  source: string,
  warnings: readonly string[],
  paths: readonly string[],
  env: NodeJS.ProcessEnv = HOST_ENV,
): void {
  if (source !== 'generated' && process.platform === 'win32') {
    throw new Error(
      `source "${source}", not "generated"\n${windowsDiagnosis(warnings, paths, env)}`,
    );
  }
  expect(source).toBe('generated');
}

interface FakeCall {
  command: string;
  args: readonly string[];
  options?: RunOptions;
}

interface FakeWindows {
  run: RunProgram;
  calls: FakeCall[];
}

/**
 * A fake POLDER_PYTHON (polder_sdk.winacl); starting any other program fails the spec (#453: no
 * script host, no other Windows tool).
 *
 * The Python `read` answers for `sddl` (winaclOutput; owner-only by default; null: exits 2 with a
 * diagnosis on stderr) and `admin` (the account's Administrators membership), or prints `winacl`
 * as is when set; `onRead` runs first, to play another account acting at that moment. Like the
 * real module it names the file it read at that moment (identityOf; `volume` and `fileId`
 * replace either value; a missing file exits 2), and `afterRead` runs once that answer is made,
 * to play a swap between the check and the gateway's own open. `write`/`replace` behave like the
 * real module on the real folder: `write` exits 3 when the file exists (never overwrites),
 * `replace` renames a new file over the old one (exit 4 with `inUse`); both print writtenOutput.
 * `writeStatus` (with `writeStderr`) makes them fail without writing; `onWrite` runs first;
 * `replaceSid` makes `replace` answer for another account. `folder` answers for `folderSddl`
 * (owner-only by default; null: exits 2), with `linkOwner` as the owner of a link at the path
 * (default: none). `mkdir` creates the folder on the real disk, private as the real module makes
 * it, and answers for it; it exits 3 when the path exists, or exits with `mkdirStatus` without
 * creating anything. `sid` is the account the Python runs as.
 */
function fakeWindows(
  options: {
    admin?: boolean;
    sid?: string;
    sddl?: string | null;
    winacl?: string;
    writeStatus?: number;
    writeStderr?: string;
    writeStdout?: string;
    inUse?: boolean;
    replaceSid?: string;
    folderSddl?: string | null;
    linkOwner?: string | null;
    mkdirStatus?: number;
    onRead?: (path: string) => void;
    afterRead?: (path: string) => void;
    volume?: string;
    fileId?: string;
    onWrite?: (path: string) => void;
  } = {},
): FakeWindows {
  const fake: FakeWindows = { run: () => ({ status: 0 }), calls: [] };
  const sid = options.sid ?? USER_SID;
  fake.run = (command, args, runOptions) => {
    fake.calls.push({ command, args, ...(runOptions ? { options: { ...runOptions } } : {}) });
    if (command !== FAKE_PYTHON) {
      throw new Error(`the gateway started ${command} (#453: only Polder's Python)`);
    }
    const [, , , verb, path = ''] = args;
    const admin = options.admin ?? false;
    if (verb === 'mkdir') {
      const folder = hostPath(path);
      if (options.mkdirStatus !== undefined) {
        return {
          status: options.mkdirStatus,
          stdout: '',
          stderr: 'winacl mkdir: step create the folder private: CreateDirectoryW (win32 error 5)',
        };
      }
      if (existsSync(folder)) {
        return { status: WINACL_EXISTS, stdout: '', stderr: 'CreateDirectoryW (win32 error 183)' };
      }
      mkdirSync(folder, { recursive: true });
      return { status: 0, stdout: winaclOutput(`O:${sid}D:P(A;OICI;FA;;;${sid})`, sid, { admin }) };
    }
    if (verb === 'folder') {
      const sddl =
        options.folderSddl === undefined ? `O:${sid}D:PAI(A;OICI;FA;;;${sid})` : options.folderSddl;
      if (sddl === null) {
        return { status: 2, stdout: '', stderr: 'winacl folder: step open: (win32 error 5)' };
      }
      const extra = { admin, link_owner: options.linkOwner ?? null };
      return { status: 0, stdout: winaclOutput(sddl, sid, extra, FOLDER_ALSO_ALLOWED) };
    }
    if (verb === 'read') {
      options.onRead?.(path);
      if (options.winacl !== undefined) return { status: 0, stdout: options.winacl };
      const sddl = options.sddl === undefined ? OWNER_ONLY_SDDL : options.sddl;
      if (sddl === null) {
        return { status: 2, stdout: '', stderr: 'winacl read: step read owner: (win32 error 5)' };
      }
      let identity: Identity;
      try {
        identity = identityOf(path);
      } catch {
        return { status: 2, stdout: '', stderr: 'winacl read: step open: (win32 error 2)' };
      }
      const stdout = winaclOutput(sddl, sid, {
        admin,
        volume: options.volume ?? identity.volume,
        file_id: options.fileId ?? identity.file_id,
      });
      options.afterRead?.(path);
      return { status: 0, stdout };
    }
    options.onWrite?.(path);
    if (options.writeStatus !== undefined) {
      return {
        status: options.writeStatus,
        stdout: options.writeStdout ?? '',
        stderr: options.writeStderr ?? '',
      };
    }
    const exists = (() => {
      try {
        fs.lstatSync(path);
        return true;
      } catch {
        return false;
      }
    })();
    if (verb === 'write' && exists) return { status: WINACL_EXISTS, stdout: '' };
    if (verb === 'replace' && options.inUse) return { status: WINACL_IN_USE, stdout: '' };
    // A new file renamed into place, as the real module does.
    const temporary = join(dirname(path), '.admin-token.0123456789abcdef.tmp');
    writeFileSync(temporary, runOptions?.input ?? '', { flag: 'wx' });
    renameSync(temporary, path);
    const writer = verb === 'replace' ? (options.replaceSid ?? sid) : sid;
    return { status: 0, stdout: options.writeStdout ?? writtenOutput(writer) };
  };
  return fake;
}

/**
 * The host path of a folder the gateway passed its Python as `win32.resolve(dir)`: on POSIX that
 * turns `/tmp/x` into `\tmp\x`, which the fake must not create as a name in the working folder.
 */
const hostPath = (path: string): string =>
  process.platform === 'win32' ? path : path.replace(/\\/g, '/');

/** The runs of the fake POLDER_PYTHON, in order. */
const pythonCalls = (fake: FakeWindows): FakeCall[] =>
  fake.calls.filter((c) => c.command === FAKE_PYTHON);

/** The commands (`read`, `write`, `limit`, …) of the fake POLDER_PYTHON's runs, in order. */
const verbs = (fake: FakeWindows): string[] => pythonCalls(fake).map((c) => c.args[3] ?? '');

describe('admin token', () => {
  let dir: string;
  let db: string;

  beforeEach(() => {
    dir = mkdtempSync(join(tmpdir(), 'polder-admin-'));
    db = join(dir, 'state', 'threads.db');
  });
  afterEach(() => rmSync(dir, { recursive: true, force: true }));

  it('generates 32 random bytes as base64url', () => {
    const token = generateAdminToken();
    expect(token).toMatch(/^[A-Za-z0-9_-]{43}$/);
    expect(Buffer.from(token, 'base64url')).toHaveLength(32);
    expect(generateAdminToken()).not.toBe(token);
  });

  it('lives in POLDER_DATA_DIR when set, else next to the threads database', () => {
    expect(adminTokenPath({}, db)).toBe(join(dir, 'state', ADMIN_TOKEN_FILE));
    expect(adminTokenPath({ POLDER_DATA_DIR: join(dir, 'data') }, db)).toBe(
      join(dir, 'data', ADMIN_TOKEN_FILE),
    );
    expect(adminTokenPath({}, ':memory:')).toBeNull();
  });

  hostPythonIt(needsHostPython('creates the file once, then reads it back'), () => {
    const warnings: string[] = [];
    const first = loadOrCreateAdminToken({
      env: { ...HOST_ENV },
      databasePath: db,
      warn: (message) => warnings.push(message),
    });
    expectGenerated(first.source, warnings, [dir, join(dir, 'state')]);
    expect(first.path).toBe(join(dir, 'state', ADMIN_TOKEN_FILE));
    expect(readFileSync(first.path!, 'utf-8').trim()).toBe(first.value);
    // Nothing else is left next to it (no temporary file, no staging folder).
    expect(readdirSync(join(dir, 'state'))).toEqual([ADMIN_TOKEN_FILE]);

    const second = loadOrCreateAdminToken({ env: { ...HOST_ENV }, databasePath: db });
    expect(second).toEqual({ value: first.value, source: 'file', path: first.path });
  });

  posixIt('creates the file with mode 0600 in a 0700 directory', () => {
    const token = loadOrCreateAdminToken({
      env: { POLDER_DATA_DIR: join(dir, 'fresh') },
      databasePath: db,
    });
    expect(statSync(token.path!).mode & 0o777).toBe(0o600);
    expect(statSync(join(dir, 'fresh')).mode & 0o777).toBe(0o700);
  });

  posixIt('replaces a token that others could read with a new 0600 file, with a warning', () => {
    const path = join(dir, ADMIN_TOKEN_FILE);
    const old = generateAdminToken();
    writeFileSync(path, `${old}\n`, { mode: 0o644 });
    chmodSync(path, 0o644);
    const oldInode = statSync(path).ino;
    const warn = jest.fn();
    const token = loadOrCreateAdminToken({ env: { POLDER_DATA_DIR: dir }, databasePath: db, warn });
    expect(token.source).toBe('generated');
    expect(token.value).not.toBe(old);
    expect(readFileSync(path, 'utf-8').trim()).toBe(token.value);
    // A new file: a reader that opened the old one keeps only the old token.
    expect(statSync(path).ino).not.toBe(oldInode);
    expect(statSync(path).mode & 0o777).toBe(0o600);
    expect(readdirSync(dir)).toEqual([ADMIN_TOKEN_FILE]);
    expect(warn).toHaveBeenCalledWith(expect.stringContaining('replaced by a new token'));
  });

  posixIt('refuses a symlink in place of the file', () => {
    const target = join(dir, 'elsewhere');
    writeFileSync(target, generateAdminToken());
    symlinkSync(target, join(dir, ADMIN_TOKEN_FILE));
    expect(() =>
      loadOrCreateAdminToken({ env: { POLDER_DATA_DIR: dir }, databasePath: db }),
    ).toThrow(/symlink, not a regular file/);
  });

  posixIt('refuses a token file owned by another user, with a warning', () => {
    writeFileSync(join(dir, ADMIN_TOKEN_FILE), generateAdminToken(), { mode: 0o600 });
    const warn = jest.fn();
    const otherUid = (process.getuid?.() ?? 0) + 1;
    expect(() =>
      loadOrCreateAdminToken({
        env: { POLDER_DATA_DIR: dir },
        databasePath: db,
        uid: otherUid,
        warn,
      }),
    ).toThrow(/belongs to another user/);
    expect(warn).toHaveBeenCalledWith(expect.stringContaining('not to this user'));
  });

  describe('Windows', () => {
    const load = (
      fake: FakeWindows,
      folder: string,
      warn: (message: string) => void = jest.fn(),
      env = {},
    ) =>
      loadOrCreateAdminToken({
        env: { ...WIN_ENV, ...env, POLDER_DATA_DIR: folder },
        databasePath: db,
        platform: 'win32',
        run: fake.run,
        warn,
      });

    it("writes the file with Polder's Python, owner-only from the start", () => {
      const fake = fakeWindows();
      const folder = join(dir, 'fresh-win');
      const token = load(fake, folder);

      expect(token.source).toBe('generated');
      expect(readFileSync(token.path!, 'utf-8').trim()).toBe(token.value);
      // Two runs of Polder's Python and nothing else (#453): the new data folder is created
      // private to this account from the start (`mkdir`, by absolute path), then the file is
      // written (`write`, the token on stdin only); both with a minimal environment.
      expect(pythonCalls(fake)).toEqual([
        {
          command: FAKE_PYTHON,
          args: winaclArgs('mkdir', win32.resolve(folder)),
          options: { env: { SystemRoot: 'D:\\WinRoot' } }, // hygiene: allow
        },
        {
          command: FAKE_PYTHON,
          args: winaclArgs('write', token.path!),
          options: { env: { SystemRoot: 'D:\\WinRoot' }, input: `${token.value}\n` }, // hygiene: allow
        },
      ]);
      expect(fake.calls).toHaveLength(2);
      expect(readdirSync(folder)).toEqual([ADMIN_TOKEN_FILE]);
    });

    it("never passes the gateway's environment or the token on the command line", () => {
      const fake = fakeWindows();
      const token = load(fake, join(dir, 'env'));
      expect(verbs(fake)).toEqual(['mkdir', 'write']);
      for (const call of pythonCalls(fake)) {
        expect(call.options?.env).toEqual(pythonEnv(WIN_ENV));
        expect(Object.keys(call.options?.env ?? {})).toEqual(['SystemRoot']);
        expect(JSON.stringify(call.options?.env)).not.toContain('projects-token-of-this-run');
        expect(call.args.join(' ')).not.toContain(token.value);
      }
      // The token goes to the `write` only, on stdin.
      expect(pythonCalls(fake).map((c) => c.options?.input)).toEqual([
        undefined,
        `${token.value}\n`,
      ]);
    });

    it.each([
      ['unset', { [PYTHON_ENV]: undefined }],
      ['relative', { [PYTHON_ENV]: 'python.exe' }],
      ['a UNC path', { [PYTHON_ENV]: '\\\\server.example.test\\share\\python.exe' }],
    ])('writes no token file without a usable POLDER_PYTHON (%s): memory', (_label, env) => {
      const fake = fakeWindows();
      const warn = jest.fn();
      const folder = join(dir, 'no-python');
      const token = load(fake, folder, warn, env);
      expect(token.source).toBe('memory');
      expect(fake.calls).toEqual([]);
      // No token file is written, so no folder is made for one (it could not be made private).
      expect(existsSync(folder)).toBe(false);
      expect(warn).toHaveBeenCalledWith(
        expect.stringMatching(/^SECURITY: .*POLDER_PYTHON is not the absolute path/),
      );
    });

    describe('when the Python write fails', () => {
      /** What polder_sdk.winacl prints when its read-back finds another account's entry. */
      const STEPS = [
        'winacl write: step account: ok',
        'winacl write: step create .admin-token.00112233aabbccdd.tmp owner-only: ok',
        'winacl write: step mark for deletion: ok',
        'winacl write: step read back owner and access list: ok',
        `winacl write: temporary file: O:${USER_SID}D:P(A;;FA;;;${USER_SID})(A;;FR;;;WD)`,
        'winacl write: step check owner-only: an allow entry for S-1-1-0',
        'winacl write: step mark for deletion (cleanup): ok',
        'winacl write: step close: ok',
      ].join('\r\n');

      it('keeps the token in memory and logs each step the Python printed', () => {
        const fake = fakeWindows({ writeStatus: 2, writeStderr: STEPS });
        const warnings: string[] = [];
        const folder = join(dir, 'write-fails');
        const token = load(fake, folder, (message: string) => warnings.push(message));
        expect(token.source).toBe('memory');
        expect(readdirSync(folder)).toEqual([]);
        const [diagnosis] = warnings.filter((w) => w.startsWith('could not write'));
        // The command, its exit status, and every step with its outcome and the access list.
        expect(diagnosis).toContain(`${FAKE_PYTHON} -I -m polder_sdk.winacl write `);
        expect(diagnosis).toContain('exited with 2');
        expect(diagnosis).toContain('step check owner-only: an allow entry for S-1-1-0');
        expect(diagnosis).toContain(`temporary file: O:${USER_SID}D:P(A;;FA;;;${USER_SID})`);
        expect(diagnosis).not.toMatch(/[\r\n]/);
        // Never the token.
        expect(warnings.join('\n')).not.toContain(token.value);
        expect(warnings).toContainEqual(expect.stringMatching(/^SECURITY: .*could not write it/));
      });

      it.each([
        ['cannot start', { writeStatus: 0, writeStdout: '' }],
        ['prints something else', { writeStatus: 0, writeStdout: 'garbage' }],
        [
          'wrote a file another account owns',
          {
            writeStatus: 0,
            writeStdout: winaclOutput(`O:${OTHER_SID}D:P(A;;FA;;;${USER_SID})`, USER_SID),
          },
        ],
        [
          'wrote a file others can read',
          {
            writeStatus: 0,
            writeStdout: winaclOutput(
              `O:${USER_SID}D:P(A;;FA;;;${USER_SID})(A;;FR;;;WD)`,
              USER_SID,
            ),
          },
        ],
        ['answers as a read does', { writeStatus: 0, writeStdout: '{"admin":false}' }],
      ])('fails closed when the Python %s', (_label, options) => {
        const warn = jest.fn();
        const token = load(fakeWindows(options), join(dir, 'odd'), warn);
        expect(token.source).toBe('memory');
        expect(warn).toHaveBeenCalledWith(expect.stringMatching(/^SECURITY: /));
      });

      it('a Python that does not start: the reason is in the warning', () => {
        const fake = fakeWindows();
        const failing: RunProgram = (command, args, options) =>
          command === FAKE_PYTHON
            ? {
                status: null,
                error: Object.assign(new Error('spawn ENOENT'), { code: 'ENOENT' }),
              }
            : fake.run(command, args, options);
        const warn = jest.fn();
        const token = loadOrCreateAdminToken({
          env: { ...WIN_ENV, POLDER_DATA_DIR: join(dir, 'missing-python') },
          databasePath: db,
          platform: 'win32',
          run: failing,
          warn,
        });
        expect(token.source).toBe('memory');
        expect(warn).toHaveBeenCalledWith(expect.stringContaining('did not run (ENOENT)'));
      });
    });

    it('reads the file that appeared meanwhile instead of overwriting it (exit 3)', () => {
      const folder = join(dir, 'raced');
      mkdirSync(folder);
      const theirs = generateAdminToken();
      const fake = fakeWindows({
        // Another gateway of this user writes its token just before this one renames.
        onWrite: (path) => writeFileSync(path, `${theirs}\n`),
      });
      const token = load(fake, folder);
      expect(token).toEqual({
        value: theirs,
        source: 'file',
        path: join(folder, ADMIN_TOKEN_FILE),
      });
      expect(verbs(fake)).toEqual(['write', 'read']);
    });

    it('reads the token only after the check: a malformed file it cannot check is not read', () => {
      writeFileSync(join(dir, ADMIN_TOKEN_FILE), 'short secret');
      const warn = jest.fn();
      // Before: the malformed content threw before the owner was looked at.
      const token = load(fakeWindows({ sddl: null }), dir, warn);
      expect(token.source).toBe('memory');
      expect(warn).toHaveBeenCalledWith(expect.stringMatching(/^SECURITY: .*cannot be read/));
      // What the Python printed is in a warning, for a CI log.
      expect(warn).toHaveBeenCalledWith(expect.stringContaining('(win32 error 5)'));
    });

    it('refuses a private file with a malformed token, without echoing it', () => {
      writeFileSync(join(dir, ADMIN_TOKEN_FILE), 'short secret');
      let message = '';
      try {
        load(fakeWindows(), dir);
      } catch (err) {
        message = (err as Error).message;
      }
      expect(message).toMatch(/at least 32 characters/);
      expect(message).not.toContain('short secret');
    });

    it('does not read an exposed file at all: it is replaced', () => {
      writeFileSync(join(dir, ADMIN_TOKEN_FILE), 'short secret');
      const fake = fakeWindows({ sddl: `O:${USER_SID}G:DUD:AI(A;ID;FA;;;WD)` });
      const token = load(fake, dir);
      expect(token.source).toBe('generated');
      expect(readFileSync(join(dir, ADMIN_TOKEN_FILE), 'utf-8').trim()).toBe(token.value);
    });

    /** Another account puts its own file at `path`, keeping the old one aside. */
    const swap = (path: string, planted: string) => (target: string) => {
      if (target !== path) return;
      renameSync(path, `${path}.old`);
      writeFileSync(path, `${planted}\n`);
    };

    it('does not use a file swapped between the lstat and the check', () => {
      const path = join(dir, ADMIN_TOKEN_FILE);
      writeFileSync(path, `${generateAdminToken()}\n`);
      const planted = generateAdminToken();
      const warn = jest.fn();
      // The Python checks the planted file: its file id is not the one lstat saw.
      const fake = fakeWindows({ onRead: swap(path, planted) });
      const token = load(fake, dir, warn);
      expect(token.source).toBe('memory');
      expect(token.value).not.toBe(planted);
      expect(warn).toHaveBeenCalledWith(expect.stringMatching(/^SECURITY: .*replaced while/));
    });

    it('does not use a file swapped between the check and the read', () => {
      const path = join(dir, ADMIN_TOKEN_FILE);
      writeFileSync(path, `${generateAdminToken()}\n`);
      const planted = generateAdminToken();
      const warn = jest.fn();
      // The Python checked the original; the gateway's fstat then sees the planted file.
      const fake = fakeWindows({ afterRead: swap(path, planted) });
      const token = load(fake, dir, warn);
      expect(token.source).toBe('memory');
      expect(token.value).not.toBe(planted);
      expect(warn).toHaveBeenCalledWith(expect.stringMatching(/^SECURITY: .*replaced while/));
    });

    describe('reads the token only from the file the Python checked', () => {
      const existingToken = (): { path: string; value: string } => {
        const path = join(dir, ADMIN_TOKEN_FILE);
        const value = generateAdminToken();
        writeFileSync(path, `${value}\n`);
        return { path, value };
      };

      it.each([
        [
          'another file id than lstat saw',
          (id: Identity) => ({ fileId: String(BigInt(id.file_id) + 1n) }),
        ],
        [
          'another volume than lstat saw',
          (id: Identity) => ({ volume: String(BigInt(id.volume) ^ 1n) }),
        ],
        ['file id 0 (a file system without one)', () => ({ fileId: '0' })],
      ])('refuses a check that reports %s', (_label, override) => {
        const { path, value } = existingToken();
        const warn = jest.fn();
        // Owned by this user and owner-only: only the identity is wrong.
        const token = load(fakeWindows(override(identityOf(path))), dir, warn);
        expect(token.source).toBe('memory');
        expect(token.value).not.toBe(value);
        expect(warn).toHaveBeenCalledWith(expect.stringMatching(/^SECURITY: .*replaced while/));
        // Nothing written over it.
        expect(readFileSync(path, 'utf-8')).toBe(`${value}\n`);
      });

      it('refuses another file id before it applies the owner rule', () => {
        const { path } = existingToken();
        const fake = fakeWindows({
          sddl: `O:${OTHER_SID}G:DUD:PAI(A;;FA;;;${USER_SID})`,
          fileId: String(BigInt(identityOf(path).file_id) + 1n),
        });
        // Another file than this one was checked: nothing is known about this one's owner.
        expect(load(fake, dir).source).toBe('memory');
      });

      it('compares volume and file id as bigints, exactly', () => {
        const big = { volume: 4_294_967_295n, file_id: 18_446_462_598_732_840_961n };
        expect(sameFile(big, { dev: 4_294_967_295n, ino: 18_446_462_598_732_840_961n })).toBe(true);
        // One unit apart above 2**53, where a JavaScript number cannot tell them apart.
        expect(sameFile(big, { dev: 4_294_967_295n, ino: 18_446_462_598_732_840_960n })).toBe(
          false,
        );
        expect(sameFile(big, { dev: 4_294_967_294n, ino: big.file_id })).toBe(false);
        expect(sameFile({ volume: 1n, file_id: 0n }, { dev: 1n, ino: 0n })).toBe(false);
      });
    });

    it('says that access was denied when the replace fails otherwise (exit 2)', () => {
      const old = generateAdminToken();
      writeFileSync(join(dir, ADMIN_TOKEN_FILE), old);
      const warn = jest.fn();
      const fake = fakeWindows({
        sddl: `O:${USER_SID}D:AI(A;ID;FA;;;BU)`,
        writeStatus: 2,
        writeStderr: 'winacl replace: step replace admin-token: failed (win32 error 5)',
      });
      const token = load(fake, dir, warn);
      expect(token.source).toBe('memory');
      expect(warn).toHaveBeenCalledWith(expect.stringContaining('(win32 error 5)'));
      expect(warn).toHaveBeenCalledWith(
        expect.stringMatching(/^SECURITY: .*could not replace it .*win32 error 5 there means/),
      );
      expect(warn).not.toHaveBeenCalledWith(expect.stringContaining('EBUSY'));
      expect(readFileSync(join(dir, ADMIN_TOKEN_FILE), 'utf-8')).toBe(old);
    });

    it('says when another process holds the old token file open (exit 4)', () => {
      const old = generateAdminToken();
      writeFileSync(join(dir, ADMIN_TOKEN_FILE), old);
      const warn = jest.fn();
      const fake = fakeWindows({ sddl: `O:${USER_SID}D:AI(A;ID;FA;;;BU)`, inUse: true });
      const token = load(fake, dir, warn);
      expect(token.source).toBe('memory');
      expect(warn).toHaveBeenCalledWith(
        expect.stringContaining('EBUSY: another process holds the old token file open'),
      );
      expect(readFileSync(join(dir, ADMIN_TOKEN_FILE), 'utf-8')).toBe(old);
      expect(readdirSync(dir)).toEqual([ADMIN_TOKEN_FILE]);
    });

    it('removes stale staging folders and temporary files, never through a link', () => {
      const old = new Date(Date.now() - 10 * 60_000);
      const name = (hex: string) => `.admin-token.${hex}.staging`;
      const tmp = (hex: string) => `.admin-token.${hex}.tmp`;
      // A stale one a crashed gateway of an earlier version left, with its temporary file.
      const stale = join(dir, name('0123456789abcdef'));
      mkdirSync(stale);
      writeFileSync(join(stale, ADMIN_TOKEN_FILE), generateAdminToken());
      utimesSync(stale, old, old);
      // A fresh one: maybe a gateway starting right now.
      const fresh = join(dir, name('fedcba9876543210'));
      mkdirSync(fresh);
      // A junction with a matching name, to a folder that must stay untouched.
      const victim = join(dir, 'victim');
      mkdirSync(victim);
      writeFileSync(join(victim, ADMIN_TOKEN_FILE), 'keep');
      const link = join(dir, name('00000000aaaaaaaa'));
      symlinkSync(victim, link, 'junction');
      // A name that does not match exactly.
      const other = join(dir, '.admin-token.xyz.staging');
      mkdirSync(other);
      utimesSync(other, old, old);
      // A temporary file polder_sdk.winacl left (killed between clearing its mark and the
      // rename), a fresh one, and a folder with such a name.
      writeFileSync(join(dir, tmp('1111111111111111')), generateAdminToken());
      utimesSync(join(dir, tmp('1111111111111111')), old, old);
      writeFileSync(join(dir, tmp('2222222222222222')), generateAdminToken());
      mkdirSync(join(dir, tmp('3333333333333333')));
      utimesSync(join(dir, tmp('3333333333333333')), old, old);
      writeFileSync(join(dir, ADMIN_TOKEN_FILE), `${generateAdminToken()}\n`);

      load(fakeWindows(), dir);

      const left = readdirSync(dir);
      expect(left).not.toContain(name('0123456789abcdef'));
      expect(left).toContain(name('fedcba9876543210'));
      expect(left).toContain(name('00000000aaaaaaaa'));
      expect(left).toContain('.admin-token.xyz.staging');
      expect(readFileSync(join(victim, ADMIN_TOKEN_FILE), 'utf-8')).toBe('keep');
      expect(left).not.toContain(tmp('1111111111111111'));
      expect(left).toContain(tmp('2222222222222222'));
      expect(left).toContain(tmp('3333333333333333'));
    });

    it('still writes the file owner-only when the Python cannot create the folder private', () => {
      const fake = fakeWindows({ mkdirStatus: 2 });
      const warn = jest.fn();
      const folder = join(dir, 'acl-fails');
      const token = load(fake, folder, warn);
      expect(token.source).toBe('generated');
      // Node.js made the folder (it keeps the permissions of the one above); the file in it is
      // owner-only. A SECURITY warning says so, with what the Python printed.
      expect(readdirSync(folder)).toEqual([ADMIN_TOKEN_FILE]);
      expect(verbs(fake)).toEqual(['mkdir', 'write']);
      expect(warn).toHaveBeenCalledWith(
        expect.stringMatching(
          /^SECURITY: could not create data folder .* private to your account .*\(win32 error 5\)/,
        ),
      );
    });

    it('checks a token folder that appeared before its private creation (exit 3)', () => {
      const folder = join(dir, 'appeared');
      const fake = fakeWindows({ folderSddl: `O:${OTHER_SID}D:AI(A;OICI;FA;;;${OTHER_SID})` });
      const run: RunProgram = (command, args, options) => {
        // Another account makes the folder just before the Python's CreateDirectoryW.
        if (args[3] === 'mkdir') mkdirSync(folder);
        return fake.run(command, args, options);
      };
      const warn = jest.fn();
      loadOrCreateAdminToken({
        env: { ...WIN_ENV, POLDER_DATA_DIR: folder },
        databasePath: db,
        platform: 'win32',
        run,
        warn,
      });
      // Never limited or taken over: checked, with a SECURITY warning for each problem.
      expect(verbs(fake)).toEqual(['mkdir', 'folder', 'write']);
      expect(warn).toHaveBeenCalledWith(
        expect.stringMatching(new RegExp(`^SECURITY: data folder .* belongs to ${OTHER_SID}`)),
      );
      expect(warn).toHaveBeenCalledWith(
        expect.stringMatching(/^SECURITY: data folder .* can be read by other accounts/),
      );
    });

    it("reads an owner-only file as is, checked with the installation's Python", () => {
      const value = generateAdminToken();
      writeFileSync(join(dir, ADMIN_TOKEN_FILE), `${value}\n`);
      const fake = fakeWindows();
      const token = load(fake, dir);
      expect(token).toEqual({ value, source: 'file', path: join(dir, ADMIN_TOKEN_FILE) });
      // One run of Polder's Python, and nothing else.
      expect(fake.calls).toEqual([
        {
          command: FAKE_PYTHON,
          args: winaclArgs('read', join(dir, ADMIN_TOKEN_FILE)),
          options: { env: { SystemRoot: 'D:\\WinRoot' } }, // hygiene: allow
        },
      ]);
    });

    it('refuses a file owned by another account', () => {
      writeFileSync(join(dir, ADMIN_TOKEN_FILE), generateAdminToken());
      const warn = jest.fn();
      const fake = fakeWindows({ sddl: `O:${OTHER_SID}G:DUD:PAI(A;;FA;;;${USER_SID})` });
      expect(() => load(fake, dir, warn)).toThrow(/belongs to another user/);
      expect(warn).toHaveBeenCalledWith(expect.stringContaining(`belongs to ${OTHER_SID}`));
      expect(verbs(fake)).toEqual(['read']);
    });

    describe('a file owned by Administrators (an elevated run wrote it)', () => {
      const sddl = `O:BAG:DUD:PAI(A;;FA;;;${USER_SID})`;

      it("is accepted by a member (winacl's admin: enabled or deny-only)", () => {
        writeFileSync(join(dir, ADMIN_TOKEN_FILE), generateAdminToken());
        expect(load(fakeWindows({ sddl, admin: true }), dir).source).toBe('file');
      });

      it('is refused by an account outside the group', () => {
        writeFileSync(join(dir, ADMIN_TOKEN_FILE), generateAdminToken());
        expect(() => load(fakeWindows({ sddl, admin: false }), dir)).toThrow(/another user/);
      });

      it('the owner rule itself', () => {
        const member = { sid: USER_SID, admin: true };
        const plain = { ...member, admin: false };
        expect(ownedBy(USER_SID, plain)).toBe(true);
        expect(ownedBy(ADMINISTRATORS_SID, member)).toBe(true);
        expect(ownedBy(ADMINISTRATORS_SID, plain)).toBe(false);
        expect(ownedBy(OTHER_SID, member)).toBe(false);
        // An alias is never taken for a SID: polder_sdk.winacl prints owners as SIDs.
        expect(ownedBy('BA', member)).toBe(false);
      });
    });

    it('replaces a token that others could read with a new one, with a warning', () => {
      const old = generateAdminToken();
      writeFileSync(join(dir, ADMIN_TOKEN_FILE), `${old}\n`);
      const before = statSync(join(dir, ADMIN_TOKEN_FILE)).ino;
      const warn = jest.fn();
      const fake = fakeWindows({
        sddl: `O:${USER_SID}G:DUD:AI(A;ID;FA;;;SY)(A;ID;0x1200a9;;;BU)(A;ID;FA;;;${USER_SID})`,
      });
      const token = load(fake, dir, warn);
      expect(token.source).toBe('generated');
      expect(token.value).not.toBe(old);
      expect(readFileSync(join(dir, ADMIN_TOKEN_FILE), 'utf-8').trim()).toBe(token.value);
      // A new file renamed over the old one by Python's winacl `replace`; nothing else started.
      expect(verbs(fake)).toEqual(['read', 'replace']);
      expect(fake.calls).toHaveLength(2);
      expect(statSync(join(dir, ADMIN_TOKEN_FILE)).ino).not.toBe(before);
      expect(readdirSync(dir)).toEqual([ADMIN_TOKEN_FILE]);
      expect(warn).toHaveBeenCalledWith(expect.stringContaining('replaced by a new token'));
    });

    it('does not use a readable file it cannot replace: the token stays in memory', () => {
      const value = generateAdminToken();
      writeFileSync(join(dir, ADMIN_TOKEN_FILE), value);
      const warn = jest.fn();
      const fake = fakeWindows({ sddl: `O:${USER_SID}G:DUD:AI(A;ID;FA;;;WD)`, writeStatus: 2 });
      const token = load(fake, dir, warn);
      expect(token.source).toBe('memory');
      expect(token.path).toBeNull();
      expect(token.value).not.toBe(value);
      expect(warn).toHaveBeenCalledWith(expect.stringContaining('SECURITY'));
    });

    it('does not keep a replacement written as another account than the check ran as', () => {
      const old = generateAdminToken();
      writeFileSync(join(dir, ADMIN_TOKEN_FILE), `${old}\n`);
      const warn = jest.fn();
      const fake = fakeWindows({ sddl: `O:${USER_SID}D:AI(A;ID;FA;;;WD)`, replaceSid: OTHER_SID });
      const token = load(fake, dir, warn);
      expect(verbs(fake)).toEqual(['read', 'replace']);
      expect(token.source).toBe('memory');
      expect(warn).toHaveBeenCalledWith(expect.stringMatching(/^SECURITY: .*could not replace it/));
    });

    it.each([
      ['the Python check fails or is blocked', { sddl: null }],
      ['the output is not JSON', { winacl: 'garbage' }],
      [
        'the answer has no Administrators membership',
        {
          winacl: JSON.stringify({
            owner: USER_SID,
            dacl: OWNER_ONLY_DACL,
            grants_others: false,
            sid: USER_SID,
          }),
        },
      ],
    ])('fails closed when the owner cannot be checked: %s', (_label, options) => {
      const value = generateAdminToken();
      writeFileSync(join(dir, ADMIN_TOKEN_FILE), value);
      const warn = jest.fn();
      const fake = fakeWindows(options);
      const token = load(fake, dir, warn);
      expect(token.source).toBe('memory');
      expect(token.value).not.toBe(value);
      // The file is neither trusted nor "fixed": nothing but the check ran.
      expect(verbs(fake)).toEqual(['read']);
      expect(readFileSync(join(dir, ADMIN_TOKEN_FILE), 'utf-8')).toBe(value);
      expect(warn).toHaveBeenCalledWith(expect.stringMatching(/^SECURITY: .*cannot be read/));
    });

    /** The built-in Administrator of the computer EXAMPLE, whose entries read as LA. */
    const builtinAdmin = () =>
      fakeWindows({
        sid: BUILTIN_ADMIN_SID,
        admin: true,
        sddl: 'O:LAG:DUD:PAI(A;;FA;;;LA)',
        folderSddl: 'O:LAG:DUD:PAI(A;OICI;FA;;;LA)',
      });

    it.each([
      ['COMPUTERNAME set', { COMPUTERNAME: 'EXAMPLE' }],
      // The windows-latest failure of e7dafa6: the spec gave the gateway no COMPUTERNAME, so the
      // staging folder's own `LA` entry read as another account's. Nothing depends on it any
      // more: polder_sdk.winacl compares SIDs, Windows resolves the alias.
      ['COMPUTERNAME unset', {}],
      ['COMPUTERNAME of another computer', { COMPUTERNAME: 'OTHER' }],
    ])('keeps the token file of the built-in Administrator (LA): %s', (_label, env) => {
      const fake = builtinAdmin();
      const warn = jest.fn();
      const folder = join(dir, 'builtin-admin');
      const first = load(fake, folder, warn, env);
      expect(first.source).toBe('generated');
      expect(readFileSync(first.path!, 'utf-8').trim()).toBe(first.value);
      expect(load(fake, folder, warn, env)).toEqual({ ...first, source: 'file' });
      expect(warn).not.toHaveBeenCalledWith(expect.stringMatching(/^SECURITY/));
    });

    describe("the owner check with the installation's Python (#453)", () => {
      const existing = (): string => {
        const value = generateAdminToken();
        writeFileSync(join(dir, ADMIN_TOKEN_FILE), `${value}\n`);
        return value;
      };

      it.each([
        ['unset', { [PYTHON_ENV]: undefined }],
        ['empty', { [PYTHON_ENV]: '' }],
        ['relative', { [PYTHON_ENV]: 'python.exe' }],
        ['without a root', { [PYTHON_ENV]: 'D:python.exe' }],
        ['a UNC path', { [PYTHON_ENV]: '\\\\server.example.test\\share\\python.exe' }],
        ['a device path', { [PYTHON_ENV]: '\\\\?\\D:\\Polder\\python.exe' }], // hygiene: allow
        ['a parent segment', { [PYTHON_ENV]: 'D:\\Polder\\..\\python.exe' }], // hygiene: allow
        ['forward slashes', { [PYTHON_ENV]: 'D:/Polder/python.exe' }],
        ['a stream', { [PYTHON_ENV]: 'D:\\Polder\\python.exe:x' }], // hygiene: allow
        ['a POSIX path', { [PYTHON_ENV]: '/usr/bin/python3' }],
        ['padded with spaces', { [PYTHON_ENV]: ` ${FAKE_PYTHON}` }],
      ])('POLDER_PYTHON %s: unknown, the token stays in memory', (_label, env) => {
        const value = existing();
        const fake = fakeWindows();
        const warn = jest.fn();
        const token = load(fake, dir, warn, env);
        expect(token.source).toBe('memory');
        expect(token.value).not.toBe(value);
        // Nothing is started in its place: no Python through PATH, no other program.
        expect(fake.calls).toEqual([]);
        expect(readFileSync(join(dir, ADMIN_TOKEN_FILE), 'utf-8').trim()).toBe(value);
        expect(warn).toHaveBeenCalledWith(
          expect.stringMatching(/^SECURITY: .*cannot be read .*POLDER_PYTHON/),
        );
      });

      it('accepts only an absolute path with a drive letter', () => {
        const SPACED = 'c:\\Polder Files\\python.exe'; // hygiene: allow
        expect(pythonPath({ [PYTHON_ENV]: FAKE_PYTHON })).toBe(FAKE_PYTHON);
        expect(pythonPath({ [PYTHON_ENV]: SPACED })).toBe(SPACED);
        expect(pythonPath({})).toBeNull();
        expect(pythonPath({ [PYTHON_ENV]: 'python' })).toBeNull();
      });

      it('starts its Python with SystemRoot only', () => {
        expect(pythonEnv(WIN_ENV)).toEqual({ SystemRoot: 'D:\\WinRoot' }); // hygiene: allow
        expect(pythonEnv({})).toEqual({ SystemRoot: 'C:\\Windows' }); // hygiene: allow
      });

      it('a private file: read', () => {
        const value = existing();
        expect(load(fakeWindows(), dir).value).toBe(value);
      });

      it('an exposed file: replaced', () => {
        const value = existing();
        const fake = fakeWindows({ sddl: `O:${USER_SID}G:DUD:AI(A;ID;FA;;;WD)` });
        const token = load(fake, dir);
        expect(token.source).toBe('generated');
        expect(token.value).not.toBe(value);
      });

      it('a file owned by another account: refused', () => {
        existing();
        const winacl = JSON.stringify({
          owner: OTHER_SID,
          dacl: OWNER_ONLY_DACL,
          grants_others: false,
          sid: USER_SID,
          admin: false,
          ...identityOf(join(dir, ADMIN_TOKEN_FILE)),
        });
        expect(() => load(fakeWindows({ winacl }), dir)).toThrow(/belongs to another user/);
      });

      /** A well-formed `read` answer; its identity is made up (parse only). */
      const good = {
        owner: USER_SID,
        dacl: OWNER_ONLY_DACL,
        grants_others: false,
        sid: USER_SID,
        admin: false,
        volume: '2882343476',
        file_id: '844424930206533',
      };
      /** A well-formed `write` answer. */
      const written = {
        owner: USER_SID,
        dacl: OWNER_ONLY_DACL,
        grants_others: false,
        sid: USER_SID,
      };
      /** `good` for the token file that exists now. */
      const goodFor = (): typeof good => ({ ...good, ...identityOf(join(dir, ADMIN_TOKEN_FILE)) });
      it.each([
        ['empty output', ''],
        ['not JSON', 'O:BAD:P(A;;FA;;;BA)'],
        ['an array', JSON.stringify([good])],
        ['null', 'null'],
        ['two lines', `${JSON.stringify(good)}\n${JSON.stringify(good)}`],
        ['an extra key', JSON.stringify({ ...good, owned_by_you: true })],
        ['a missing key', JSON.stringify({ dacl: good.dacl, sid: good.sid, owner: good.owner })],
        ['grants_others as a string', JSON.stringify({ ...good, grants_others: 'false' })],
        ['a DACL that is not D:', JSON.stringify({ ...good, dacl: `O:${USER_SID}` })],
        ['a sid that is not a SID', JSON.stringify({ ...good, sid: 'alex' })],
        ['an owner alias, not a SID', JSON.stringify({ ...good, owner: 'BA' })],
        ['no identity (a write answer)', JSON.stringify(written)],
        ['no Administrators membership', JSON.stringify({ ...good, admin: undefined })],
        ['admin as a string', JSON.stringify({ ...good, admin: 'true' })],
        ['admin as a number', JSON.stringify({ ...good, admin: 1 })],
        ['no file id', JSON.stringify({ ...good, file_id: undefined })],
        ['a volume as a number', JSON.stringify({ ...good, volume: 2882343476 })],
        ['a file id as a number', JSON.stringify({ ...good, file_id: 844424930206533 })],
        ['a negative file id', JSON.stringify({ ...good, file_id: '-1' })],
        ['a file id with a leading zero', JSON.stringify({ ...good, file_id: '0844' })],
        ['a hexadecimal file id', JSON.stringify({ ...good, file_id: '0x10' })],
        ['a volume above 32 bits', JSON.stringify({ ...good, volume: '4294967296' })],
        ['a file id above 64 bits', JSON.stringify({ ...good, file_id: '18446744073709551616' })],
      ])('fails closed on malformed output: %s', (_label, winacl) => {
        expect(parseWinacl(winacl, 'read')).toBeNull();
        const value = existing();
        const token = load(fakeWindows({ winacl }), dir, jest.fn());
        expect(token.source).toBe('memory');
        expect(token.value).not.toBe(value);
      });

      it('reads well-formed output, a trailing line break included', () => {
        expect(parseWinacl(`${JSON.stringify(good)}\r\n`, 'read')).toEqual({
          ...good,
          volume: 2_882_343_476n,
          file_id: 844_424_930_206_533n,
        });
        // The largest values, exactly (a JSON number would round the file id).
        const largest = { ...good, volume: '4294967295', file_id: '18446744073709551615' };
        expect(parseWinacl(JSON.stringify(largest), 'read')).toEqual(
          expect.objectContaining({ volume: 0xffff_ffffn, file_id: 0xffff_ffff_ffff_ffffn }),
        );
      });

      it('reads each answer with exactly its own keys', () => {
        const made = { ...written, admin: true };
        const checked = { ...made, link_owner: null };
        for (const command of ['write', 'replace'] as const) {
          expect(parseWinacl(JSON.stringify(written), command)).toEqual(written);
          expect(parseWinacl(JSON.stringify(good), command)).toBeNull();
          expect(parseWinacl(JSON.stringify(made), command)).toBeNull();
        }
        for (const command of ['mkdir', 'limit'] as const) {
          expect(parseWinacl(JSON.stringify(made), command)).toEqual(made);
          expect(parseWinacl(JSON.stringify(written), command)).toBeNull();
          expect(parseWinacl(JSON.stringify(checked), command)).toBeNull();
          expect(parseWinacl(JSON.stringify({ ...made, admin: 'true' }), command)).toBeNull();
        }
        expect(parseWinacl(JSON.stringify(checked), 'folder')).toEqual(checked);
        const linked = { ...checked, link_owner: OTHER_SID };
        expect(parseWinacl(JSON.stringify(linked), 'folder')).toEqual(linked);
        for (const odd of [made, written, { ...checked, link_owner: 'BA' }, { ...linked, x: 1 }]) {
          expect(parseWinacl(JSON.stringify(odd), 'folder')).toBeNull();
        }
        expect(parseWinacl(JSON.stringify({ ...checked, link_owner: undefined }), 'folder')).toBe(
          null,
        );
      });

      it('grants_others decides, not the SDDL text', () => {
        // The real module compares SIDs; the DACL text is for messages only.
        const value = existing();
        const winacl = JSON.stringify({ ...goodFor(), grants_others: true });
        const token = load(fakeWindows({ winacl }), dir, jest.fn());
        expect(token.source).toBe('generated');
        expect(token.value).not.toBe(value);
      });

      it.each([
        ['no token file yet', null, ['write']],
        ['no data folder yet', 'new folder', ['mkdir', 'write']],
        ['a private file', OWNER_ONLY_SDDL, ['read']],
        ['an exposed file', `O:${USER_SID}G:DUD:AI(A;ID;FA;;;WD)`, ['read', 'replace']],
        ['a file the check cannot read', 'unreadable', ['read']],
        [
          'a file owned by another account',
          `O:${OTHER_SID}G:DUD:PAI(A;;FA;;;${USER_SID})`,
          ['read'],
        ],
      ])("starts nothing but Polder's Python, once per check: %s", (_label, sddl, expected) => {
        if (sddl !== null && sddl !== 'new folder') existing();
        const fake = fakeWindows(sddl === 'unreadable' ? { sddl: null } : sddl ? { sddl } : {});
        try {
          load(fake, sddl === 'new folder' ? join(dir, 'new') : dir, jest.fn());
        } catch {
          // Another account's file stops the boot; what counts here is what was started.
        }
        // The fake throws for any other program; every run is a winacl command.
        expect(fake.calls.map((c) => c.command)).toEqual(expected.map(() => FAKE_PYTHON));
        expect(verbs(fake)).toEqual(expected);
      });
    });

    describe('data folders (#453)', () => {
      const FOLDER = 'D:\\Polder\\data'; // hygiene: allow
      /** A fake POLDER_PYTHON that answers `stdout` (exit `status`) and records its runs. */
      const answering = (stdout: string, status = 0) => {
        const calls: (readonly string[])[] = [];
        const run: RunProgram = (command, args) => {
          if (command !== FAKE_PYTHON) throw new Error(`the gateway started ${command} (#453)`);
          calls.push(args);
          return { status, stdout, stderr: status === 0 ? '' : 'winacl: step (win32 error 5)' };
        };
        return { run, calls };
      };
      const folderAnswer = (fields: Record<string, unknown> = {}): string =>
        JSON.stringify({
          owner: USER_SID,
          dacl: OWNER_ONLY_DACL,
          grants_others: false,
          sid: USER_SID,
          admin: false,
          link_owner: null,
          ...fields,
        });
      const mkdirAnswer = (fields: Record<string, unknown> = {}): string =>
        JSON.stringify({
          owner: USER_SID,
          dacl: `D:P(A;OICI;FA;;;${USER_SID})`,
          grants_others: false,
          sid: USER_SID,
          admin: false,
          ...fields,
        });

      describe('checkDataFolder', () => {
        const check = (stdout: string, account: WindowsAccount = { sid: null }, status = 0) => {
          const fake = answering(stdout, status);
          const warn = jest.fn();
          checkDataFolder(FOLDER, WIN_ENV, fake.run, warn, account);
          return { warn, calls: fake.calls };
        };

        it('reads a private folder of your own with one `folder` run: no warning', () => {
          const account: WindowsAccount = { sid: null };
          const { warn, calls } = check(folderAnswer(), account);
          expect(calls).toEqual([winaclArgs('folder', FOLDER)]);
          expect(warn).not.toHaveBeenCalled();
          expect(account.sid).toBe(USER_SID);
        });

        it('accepts a folder owned by Administrators when you are a member', () => {
          const owner = ADMINISTRATORS_SID;
          expect(check(folderAnswer({ owner, admin: true })).warn).not.toHaveBeenCalled();
          expect(check(folderAnswer({ owner, admin: false })).warn).toHaveBeenCalledWith(
            expect.stringMatching(/^SECURITY: data folder .* belongs to S-1-5-32-544/),
          );
        });

        it('warns (SECURITY) about a folder another account owns', () => {
          const { warn } = check(folderAnswer({ owner: OTHER_SID }));
          expect(warn).toHaveBeenCalledTimes(1);
          expect(warn).toHaveBeenCalledWith(
            `SECURITY: data folder ${FOLDER} belongs to ${OTHER_SID}, not to your account, ` +
              'which can let any account read it; take ownership of it or use another folder ' +
              '(Properties > Security > Advanced; see Troubleshooting in the Polder docs)',
          );
        });

        it('warns (SECURITY) about a junction in its place that another account owns', () => {
          expect(check(folderAnswer({ link_owner: USER_SID })).warn).not.toHaveBeenCalled();
          const { warn } = check(folderAnswer({ link_owner: OTHER_SID }));
          expect(warn).toHaveBeenCalledWith(
            expect.stringMatching(
              new RegExp(
                `^SECURITY: data folder .* is a link or junction that belongs to ${OTHER_SID}`,
              ),
            ),
          );
        });

        it('warns (SECURITY) about a folder others can read', () => {
          expect(check(folderAnswer({ grants_others: true })).warn).toHaveBeenCalledWith(
            expect.stringMatching(/^SECURITY: data folder .* can be read by other accounts/),
          );
        });

        it.each([
          ['the Python fails', folderAnswer(), 2],
          ['an answer without link_owner', mkdirAnswer(), 0],
          [
            'an answer as a token read',
            JSON.stringify({ ...JSON.parse(folderAnswer()), volume: '1' }),
            0,
          ],
        ])('warns (SECURITY) when it cannot read the folder: %s', (_label, stdout, status) => {
          const { warn } = check(stdout, { sid: null }, status);
          expect(warn).toHaveBeenCalledWith(
            expect.stringMatching(/^SECURITY: could not read the permissions of data folder /),
          );
        });

        it('trusts no answer for another account than an earlier check of this start', () => {
          const { warn } = check(folderAnswer({ owner: OTHER_SID, sid: OTHER_SID }), {
            sid: USER_SID,
          });
          expect(warn).toHaveBeenCalledTimes(1);
          expect(warn).toHaveBeenCalledWith(
            expect.stringMatching(
              new RegExp(
                `^SECURITY: could not read .*the check ran as ${OTHER_SID}, not ${USER_SID}`,
              ),
            ),
          );
        });

        it.each([
          ['unset', { [PYTHON_ENV]: undefined }],
          ['relative', { [PYTHON_ENV]: 'python.exe' }],
        ])('without a usable POLDER_PYTHON (%s): a SECURITY warning, nothing runs', (_l, env) => {
          const fake = answering(folderAnswer());
          const warn = jest.fn();
          checkDataFolder(FOLDER, { ...WIN_ENV, ...env }, fake.run, warn);
          expect(fake.calls).toEqual([]);
          expect(warn).toHaveBeenCalledWith(
            expect.stringMatching(
              /^SECURITY: could not read .*POLDER_PYTHON is not .*polder start/,
            ),
          );
        });
      });

      describe('createDataFolder', () => {
        const create = (stdout: string, status = 0, account: WindowsAccount = { sid: null }) => {
          const fake = answering(stdout, status);
          const warn = jest.fn();
          const made = createDataFolder(FOLDER, WIN_ENV, fake.run, warn, account);
          return { made, warn, calls: fake.calls };
        };

        it('creates it private with one `mkdir` run', () => {
          const account: WindowsAccount = { sid: null };
          const { made, warn, calls } = create(mkdirAnswer(), 0, account);
          expect(made).toBe('created');
          expect(calls).toEqual([winaclArgs('mkdir', FOLDER)]);
          expect(warn).not.toHaveBeenCalled();
          expect(account.sid).toBe(USER_SID);
        });

        it('says when something exists there already (exit 3), without a warning', () => {
          const { made, warn } = create('', WINACL_EXISTS);
          expect(made).toBe('exists');
          expect(warn).not.toHaveBeenCalled();
        });

        it.each([
          ['the Python fails', mkdirAnswer(), 2],
          [
            'owned by Administrators (the Python sets the owner)',
            mkdirAnswer({ owner: ADMINISTRATORS_SID, admin: true }),
            0,
          ],
          ['others let in', mkdirAnswer({ grants_others: true }), 0],
          [
            'an answer without admin',
            JSON.stringify({ ...JSON.parse(mkdirAnswer()), admin: undefined }),
            0,
          ],
          ['garbage', 'O:BAD:P', 0],
        ])('fails with a SECURITY warning: %s', (_label, stdout, status) => {
          const { made, warn } = create(stdout, status);
          expect(made).toBe('failed');
          expect(warn).toHaveBeenCalledWith(
            expect.stringMatching(
              /^SECURITY: could not create data folder .* private to your account \(.*polder_sdk\.winacl mkdir/,
            ),
          );
        });

        it('fails when it ran as another account than an earlier check of this start', () => {
          const answer = mkdirAnswer({ owner: OTHER_SID, sid: OTHER_SID });
          const { made, warn } = create(answer, 0, { sid: USER_SID });
          expect(made).toBe('failed');
          expect(warn).toHaveBeenCalledWith(expect.stringContaining(`it ran as ${OTHER_SID}`));
        });

        it.each([
          ['a drive root', 'D:\\'], // hygiene: allow
          ['a share root', '\\\\server.example.test\\share'],
          ['a device path', '\\\\?\\D:\\Polder\\data'], // hygiene: allow
          ['a device namespace path', '\\\\.\\D:\\Polder\\data'], // hygiene: allow
        ])('refuses %s before it runs anything: not supported', (_label, folder) => {
          for (const command of ['create', 'check'] as const) {
            const fake = answering(mkdirAnswer());
            const warn = jest.fn();
            if (command === 'create') {
              expect(createDataFolder(folder, WIN_ENV, fake.run, warn)).toBe('failed');
            } else {
              checkDataFolder(folder, WIN_ENV, fake.run, warn);
            }
            expect(fake.calls).toEqual([]);
            expect(warn).toHaveBeenCalledWith(
              expect.stringMatching(
                /^SECURITY: .*a drive root, a share root or a device path is not supported/,
              ),
            );
          }
        });

        it('passes a UNC folder on as is', () => {
          const unc = '\\\\server.example.test\\share\\Polder\\data';
          const fake = answering(mkdirAnswer());
          expect(createDataFolder(unc, WIN_ENV, fake.run, jest.fn())).toBe('created');
          expect(fake.calls).toEqual([winaclArgs('mkdir', unc)]);
        });
      });
    });

    /**
     * A script host, and the Windows tools for accounts and access lists that the gateway ran
     * before polder_sdk.winacl did their work (#453): by name, and for `whoami` (also the name of
     * the gateway's own /api/whoami route) by its program name or arguments.
     */
    const NAMED = [
      /powershell/i,
      /pwsh/i,
      /icacls/i,
      /whoami\.exe/i,
      /whoami\s*\/(user|groups|all)/i,
    ];

    it('no source of the gateway but a spec names PowerShell, icacls or whoami.exe (#453)', () => {
      const src = resolve(__dirname, '..');
      const scanned: string[] = [];
      const hits: string[] = [];
      const walk = (folder: string): void => {
        for (const entry of readdirSync(folder, { withFileTypes: true })) {
          const path = join(folder, entry.name);
          if (entry.isDirectory()) {
            walk(path);
          } else if (entry.name.endsWith('.ts') && !entry.name.endsWith('.spec.ts')) {
            scanned.push(relative(src, path));
            readFileSync(path, 'utf-8')
              .split(/\r?\n/)
              .forEach((line, index) => {
                if (NAMED.some((name) => name.test(line))) {
                  hits.push(`${relative(src, path)}:${index + 1}`);
                }
              });
          }
        }
      };
      walk(src);
      // It did scan the gateway's sources, this module and the data folder check among them.
      expect(scanned).toContain(join('admin', 'admin-token.ts'));
      expect(scanned).toContain(join('persistence', 'persistence.module.ts'));
      expect(hits).toEqual([]);
    });

    it('the scan finds what it looks for', () => {
      const lines = [
        "run('C:\\\\Windows\\\\System32\\\\icacls.exe', [dir])", // hygiene: allow
        "win32.join(root, 'System32', 'whoami.exe')",
        'whoami /groups /fo csv',
        "spawnSync('pwsh', ['-c', script])",
      ];
      for (const line of lines) expect(NAMED.some((name) => name.test(line))).toBe(true);
      // The gateway's own route of that name is not a program.
      expect(NAMED.some((name) => name.test("@Get('whoami')"))).toBe(false);
    });

    describe('describeRun', () => {
      it('says how a run went, on one line', () => {
        const text = describeRun('py.exe', ['-m', 'x'], {
          status: 2,
          stderr: 'line one\r\nline\u0007two\r\n',
          stdout: '',
        });
        expect(text).toBe(
          'py.exe -m x exited with 2; stderr: line one | line two; stdout: (nothing)',
        );
      });

      it('says when it did not run or timed out, and cuts long output', () => {
        const error = Object.assign(new Error('spawn x ENOENT'), { code: 'ENOENT' });
        expect(describeRun('x', [], { status: null, error })).toContain('did not run (ENOENT)');
        expect(describeRun('x', [], { status: null })).toContain('no status (timed out');
        const long = describeRun('x', [], { status: 2, stderr: 'e'.repeat(10_000) });
        expect(long.length).toBeLessThan(4200);
      });
    });

    /**
     * The real owner and access list of `path`, read by another route (a test-only PowerShell
     * read, by SID): owned by this account, and every entry an allow entry for this account.
     */
    const expectOwnerOnly = (path: string): HostAcl => {
      const acl = readHostAcl(path);
      expect(acl).not.toBeNull();
      expect(acl!.owner).toBe(acl!.user);
      expect(acl!.rules.length).toBeGreaterThan(0);
      for (const rule of acl!.rules)
        expect(rule).toEqual(expect.objectContaining({ allow: true, sid: acl!.user }));
      return acl!;
    };

    /**
     * A folder polder_sdk.winacl `mkdir` made private, read by another route: owned by this
     * account (also when elevated), protected, and one entry, this account's own (inherited by
     * what is made in it).
     */
    const expectPrivateFolder = (folder: string): void => {
      const acl = readHostAcl(folder);
      expect(acl).not.toBeNull();
      expect(acl!.owner).toBe(acl!.user);
      expect(acl!.protected).toBe(true);
      expect(acl!.rules).toEqual([{ allow: true, inherited: false, sid: acl!.user }]);
    };

    windowsHostPythonIt(
      needsHostPython(
        'on this host: a token file that inherited a broader list is replaced, owner-only',
      ),
      () => {
        // A file under the temp folder inherits SYSTEM and Administrators entries.
        const path = join(dir, ADMIN_TOKEN_FILE);
        const old = generateAdminToken();
        writeFileSync(path, `${old}\n`);
        const warnings: string[] = [];
        const env = { ...HOST_ENV, POLDER_DATA_DIR: dir };
        const token = loadOrCreateAdminToken({
          env,
          databasePath: db,
          warn: (message) => warnings.push(message),
        });
        expectGenerated(token.source, warnings, [dir, path], env);
        expect(token.value).not.toBe(old);
        expect(readFileSync(path, 'utf-8').trim()).toBe(token.value);
        // The gateway's Python makes the user itself the owner, elevated or not.
        expectOwnerOnly(path);
        expect(readdirSync(dir)).toEqual([ADMIN_TOKEN_FILE]);
      },
      60_000,
    );

    windowsHostPythonIt(
      needsHostPython('on this host: the new file grants only the current user'),
      () => {
        const folder = join(dir, 'real-acl');
        const warnings: string[] = [];
        const env = { ...HOST_ENV, POLDER_DATA_DIR: folder };
        const token = loadOrCreateAdminToken({
          env,
          databasePath: db,
          warn: (message) => warnings.push(message),
        });
        expectGenerated(token.source, warnings, [dir, folder], env);
        // No warning at all: the new folder was created private, the file written owner-only.
        expect(warnings).toEqual([]);
        expectOwnerOnly(token.path!);
        // The folder the gateway created is private to the user too.
        expectPrivateFolder(folder);
        expect(readdirSync(folder)).toEqual([ADMIN_TOKEN_FILE]);
        // Read back on the next start.
        expect(loadOrCreateAdminToken({ env, databasePath: db })).toEqual({
          ...token,
          source: 'file',
        });
      },
      60_000,
    );

    windowsHostPythonIt(
      needsHostPython('on this host: a data folder is created private, then passes its check'),
      () => {
        // A name the Python must pass on as is (a space and an accent), below a missing folder.
        const folder = join(dir, 'missing', 'acl d\u00e9j\u00e0 vu');
        const warnings: string[] = [];
        const warn = (message: string): void => {
          warnings.push(message);
        };
        const account: WindowsAccount = { sid: null };
        expect(createDataFolder(folder, HOST_ENV, runWithoutShell, warn, account)).toBe('created');
        expect(warnings).toEqual([]);
        expect(account.sid).toBe(readHostAcl(folder)?.user);
        expectPrivateFolder(folder);
        expectPrivateFolder(dirname(folder));
        // A file made in it inherits this account's entry alone.
        writeFileSync(join(folder, 'file'), 'x');
        expect(readHostAcl(join(folder, 'file'))?.rules.map((r) => r.sid)).toEqual([
          readHostAcl(folder)?.user,
        ]);
        checkDataFolder(folder, HOST_ENV, runWithoutShell, warn, account);
        expect(warnings).toEqual([]);
        // Never over an existing folder: left as it is.
        expect(createDataFolder(folder, HOST_ENV, runWithoutShell, warn)).toBe('exists');
        expectPrivateFolder(folder);
      },
      60_000,
    );

    windowsHostPythonIt(
      needsHostPython('on this host: a junction of your own in place of the data folder passes'),
      () => {
        const target = join(dir, 'target');
        expect(createDataFolder(target, HOST_ENV, runWithoutShell, jest.fn())).toBe('created');
        const junction = join(dir, 'junction');
        symlinkSync(target, junction, 'junction');
        const warnings: string[] = [];
        checkDataFolder(junction, HOST_ENV, runWithoutShell, (m) => warnings.push(m));
        // The junction belongs to this account (or Administrators when elevated): no warning.
        expect(warnings).toEqual([]);
      },
      60_000,
    );
  });

  describe('pythonEnv', () => {
    const fallback = { SystemRoot: 'C:\\Windows' }; // hygiene: allow

    it('uses SystemRoot, then windir', () => {
      expect(pythonEnv({ SystemRoot: 'E:\\Win' })).toEqual({ SystemRoot: 'E:\\Win' }); // hygiene: allow
      expect(pythonEnv({ windir: 'E:\\Win' })).toEqual({ SystemRoot: 'E:\\Win' }); // hygiene: allow
    });

    it.each([
      ['nothing', {}],
      ['a relative path', { SystemRoot: 'Windows' }],
      ['a drive without a root', { SystemRoot: 'C:Windows' }],
      ['a UNC share', { SystemRoot: '\\\\server.example.test\\share' }],
      ['a parent segment', { SystemRoot: 'C:\\Windows\\..\\Users\\x' }], // hygiene: allow
      ['a quote', { SystemRoot: 'C:\\Win"dows' }], // hygiene: allow
    ])('falls back to the default folder for %s', (_label, env) => {
      expect(pythonEnv(env)).toEqual(fallback);
    });
  });

  it('refuses a file with a short or malformed token, without echoing it', () => {
    mkdirSync(join(dir, 'state'));
    writeFileSync(join(dir, 'state', ADMIN_TOKEN_FILE), 'short secret', { mode: 0o600 });
    let message = '';
    try {
      // The POSIX path on every host (Windows: see "refuses a private file ..." above).
      loadOrCreateAdminToken({ env: {}, databasePath: db, platform: 'linux' });
    } catch (err) {
      message = (err as Error).message;
    }
    expect(message).toMatch(/at least 32 characters/);
    expect(message).not.toContain('short secret');
  });

  it('takes POLDER_ADMIN_TOKEN as is and writes no file', () => {
    const value = 'A'.repeat(40);
    const token = loadOrCreateAdminToken({
      env: { POLDER_ADMIN_TOKEN: ` ${value} ` },
      databasePath: db,
    });
    expect(token).toEqual({ value, source: 'env', path: null });
    expect(() => statSync(join(dir, 'state', ADMIN_TOKEN_FILE))).toThrow();
  });

  it('refuses a weak POLDER_ADMIN_TOKEN', () => {
    expect(() =>
      loadOrCreateAdminToken({ env: { POLDER_ADMIN_TOKEN: 'admin' }, databasePath: db }),
    ).toThrow(/POLDER_ADMIN_TOKEN must hold at least 32 characters/);
  });

  it('keeps the token in memory without a state directory, with a warning', () => {
    const warn = jest.fn();
    const token = loadOrCreateAdminToken({ env: {}, databasePath: ':memory:', warn });
    expect(token.source).toBe('memory');
    expect(token.path).toBeNull();
    expect(warn).toHaveBeenCalled();
  });
});
