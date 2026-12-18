/**
 * The admin token: POLDER_ADMIN_TOKEN wins, else the file in POLDER_DATA_DIR or next to the
 * threads database, created once with mode 0600 (the mode checks are skipped on Windows, which
 * has no POSIX modes: there the token file is written and checked by fake runs of whoami, icacls
 * and POLDER_PYTHON (`-m polder_sdk.winacl`, which follows the real module's behavior: owner as
 * a SID, aliases resolved by Windows, the volume and file id of the file it read, exit 3 and 4);
 * never PowerShell, #453), and once for real on a Windows host, with the repository's Python.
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
  linkSync,
} from 'node:fs';
import { tmpdir } from 'node:os';
import { basename, dirname, join, relative, resolve, win32 } from 'node:path';

import {
  ADMINISTRATORS_SID,
  ADMIN_TOKEN_FILE,
  MKDIR_TRUSTEES,
  PYTHON_ENV,
  type RunOptions,
  type RunProgram,
  WINACL_EXISTS,
  WINACL_IN_USE,
  adminTokenPath,
  describeRun,
  generateAdminToken,
  icaclsPath,
  loadOrCreateAdminToken,
  ownedBy,
  parseDacl,
  parseIcaclsSave,
  parseSddl,
  parseWinacl,
  pythonEnv,
  pythonPath,
  readDacl,
  restrictToOwner,
  runWithoutShell,
  sameFile,
  whoamiPath,
  windowsUser,
} from './admin-token';

const posix = process.platform !== 'win32';
const posixIt = posix ? it : it.skip;
const windowsIt = posix ? it.skip : it;

/** Synthetic SIDs (the 21-domain shape, made-up numbers). */
const USER_SID = 'S-1-5-21-1000000001-1000000002-1000000003-1001';
const OTHER_SID = 'S-1-5-21-1000000001-1000000002-1000000003-1002';
const OWNER_ONLY_SDDL = `O:${USER_SID}G:DUD:PAI(A;;FA;;;${USER_SID})`;
/** What `icacls /save` writes for a folder limited to the user (restrictToOwner). */
const OWNER_ONLY_DACL = `D:PAI(A;OICI;FA;;;${USER_SID})`;
/** What restrictToOwner passes icacls before the grant. */
const LIMIT = ['/inheritance:r', '/remove:g', '*S-1-5-18', '*S-1-5-32-544', '*S-1-3-4', '/grant:r'];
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
const winaclArgs = (command: 'read' | 'write' | 'replace', path: string): string[] => [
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
 * Test only, never in the gateway (#453): Windows PowerShell by absolute path, next to icacls in
 * `<SystemRoot>\System32`. The fake fails a spec that starts it; readSddl uses it on a real host.
 */
function powershellPath(env: NodeJS.ProcessEnv): string {
  return win32.join(win32.dirname(icaclsPath(env)), 'WindowsPowerShell', 'v1.0', 'powershell.exe');
}

/**
 * Test only, never in the gateway (#453): Windows PowerShell prints the owner, group and access
 * list of `path` as SDDL with .NET types, the path in the environment. The real-host specs use it
 * to see the owner by another route than the one under test.
 */
function readSddl(path: string, env: NodeJS.ProcessEnv, run: RunProgram): string | null {
  const command = [
    "$ErrorActionPreference = 'Stop'",
    '$p = $env:POLDER_ACL_PATH',
    "$s = [System.Security.AccessControl.AccessControlSections]'Owner, Group, Access'",
    '$a = if ([System.IO.Directory]::Exists($p)) ' +
      '{ [System.Security.AccessControl.DirectorySecurity]::new($p, $s) } ' +
      'else { [System.Security.AccessControl.FileSecurity]::new($p, $s) }',
    '$a.GetSecurityDescriptorSddlForm($s)',
  ].join('; ');
  const result = run(
    powershellPath(env),
    ['-NoLogo', '-NoProfile', '-NonInteractive', '-Command', command],
    { env: { ...env, POLDER_ACL_PATH: path } },
  );
  const sddl = (result.stdout ?? '').trim();
  if (result.error || result.status !== 0 || !sddl.startsWith('O:')) return null;
  return sddl;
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

/**
 * What the fake POLDER_PYTHON prints for a file whose security descriptor is `sddl`, as
 * polder_sdk.winacl does: the owner as a SID (an alias resolved, never kept), the DACL part,
 * `grants_others` compared by SID (an allow entry `A` for anyone but `sid`, any other allow form,
 * or a null DACL), and the account's SID; for `read` also the file's `identity`. Text that is not
 * `O:…D:…` is printed as is.
 */
function winaclOutput(sddl: string, sid: string, identity?: Identity): string {
  const owner = /^O:(S-1-[0-9-]+|[A-Z]{2})/.exec(sddl)?.[1];
  const at = sddl.indexOf('D:');
  if (owner === undefined || at < 0) return sddl;
  const dacl = sddl.slice(at);
  const aces = [...dacl.matchAll(/\(([^()]*)\)/g)].map((m) => (m[1] ?? '').split(';'));
  const others =
    dacl.startsWith('D:NO_ACCESS_CONTROL') ||
    aces.some(
      ([type, , , , , trustee]) =>
        type !== 'D' && (type !== 'A' || resolveTrustee(trustee ?? '') !== sid),
    );
  const answer = { owner: resolveTrustee(owner), dacl, grants_others: others, sid, ...identity };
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

/** `name` is the /user line's account name, `<domain or computer>\\<user>`. */
function whoamiOutput(
  admin: boolean | 'elevated' = false,
  sid = USER_SID,
  name = 'EXAMPLE\\alex',
): string {
  const attributes =
    admin === 'elevated'
      ? 'Mandatory group, Enabled by default, Enabled group, Group owner'
      : 'Group used for deny only';
  const groups = [
    '"Everyone","Well-known group","S-1-1-0","Mandatory group"',
    admin ? `"BUILTIN\\Administrators","Alias","S-1-5-32-544","${attributes}"` : '',
  ];
  return `"${name}","${sid}"\r\n\r\n${groups.filter(Boolean).join('\r\n')}\r\n`;
}

/** What `icacls <path> /save <file>` writes: UTF-16LE with a byte order mark, CRLF lines. */
function icaclsSaveFile(path: string, dacl: string): Buffer {
  const text = `${basename(path)}\r\n${dacl}\r\n`;
  return Buffer.concat([Buffer.from([0xff, 0xfe]), Buffer.from(text, 'utf16le')]);
}

/**
 * On a Windows host, why a token was not written: the warnings (each failed Python run with its
 * steps, win32 codes and the temporary file's access list), the account as the gateway saw it
 * with the environment it got (COMPUTERNAME decides the LA alias for icacls output), POLDER_PYTHON,
 * and how the owner and access lists of `paths` read: with icacls, with the Python check, and
 * with a test-only PowerShell read (SIDs and SDDL only; nothing here holds the token). A spec that
 * expects a written token fails with this text, so a CI log shows the cause.
 */
function windowsDiagnosis(
  warnings: readonly string[],
  paths: readonly string[],
  env: NodeJS.ProcessEnv,
): string {
  const python = pythonPath(env);
  const lines = [
    `warnings: ${JSON.stringify(warnings, null, 1)}`,
    `windowsUser (the gateway's env): ${JSON.stringify(windowsUser(env, runWithoutShell))}`,
    `COMPUTERNAME in the gateway's env: ${JSON.stringify(env['COMPUTERNAME'] ?? null)}`,
    `${PYTHON_ENV}: ${JSON.stringify(env[PYTHON_ENV] ?? null)} -> ${JSON.stringify(python)}`,
  ];
  for (const path of paths) {
    lines.push(`readDacl(${path}): ${JSON.stringify(readDacl(path, env, runWithoutShell))}`);
    if (python !== null) {
      const args = winaclArgs('read', path);
      const result = runWithoutShell(python, args, { env: pythonEnv(env) });
      lines.push(`winacl read: ${describeRun(python, args, result)}`);
    }
    // The owner by another route: a test-only PowerShell read.
    lines.push(`readSddl(${path}): ${JSON.stringify(readSddl(path, env, runWithoutShell))}`);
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

/** The arguments of an icacls call that limits a path (restrictToOwner), not /save. */
const isLimit = (args: readonly string[]): boolean => args[1] !== '/save';

/**
 * Fake whoami, POLDER_PYTHON (polder_sdk.winacl) and icacls; a PowerShell start fails the spec
 * (#453).
 *
 * The Python `read` answers for `sddl` (winaclOutput; owner-only by default; null: exits 2 with a
 * diagnosis on stderr), or prints `winacl` as is when set; `onRead` runs first, to play another
 * account acting at that moment. Like the real module it names the file it read at that moment
 * (identityOf; `volume` and `fileId` replace either value; a missing file exits 2), and
 * `afterRead` runs once that answer is made, to play a swap between the check and the gateway's
 * own open. `write`/`replace` behave like the real module on the real
 * folder: `write` exits 3 when the file exists (never overwrites), `replace` renames a new file
 * over the old one (exit 4 with `inUse`); both print writtenOutput. `writeStatus` (with
 * `writeStderr`) makes them fail without writing; `onWrite` runs first.
 *
 * icacls that limits a path exits with `icacls`; `/save <file>` writes `dacl` to that file as
 * icacls does (owner-only by default; null: icacls fails and writes nothing). `sid`, `name` and
 * `admin` are the account whoami reports.
 */
function fakeWindows(
  options: {
    whoami?: boolean;
    admin?: boolean | 'elevated';
    sid?: string;
    name?: string;
    sddl?: string | null;
    winacl?: string;
    writeStatus?: number;
    writeStderr?: string;
    writeStdout?: string;
    inUse?: boolean;
    dacl?: string | null;
    icacls?: number;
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
    if (command === whoamiPath(WIN_ENV)) {
      return options.whoami === false
        ? { status: 1 }
        : { status: 0, stdout: whoamiOutput(options.admin, sid, options.name) };
    }
    if (command === powershellPath(WIN_ENV)) {
      throw new Error('the gateway started PowerShell (#453)');
    }
    if (command === FAKE_PYTHON) {
      const [, , , verb, path = ''] = args;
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
      return { status: 0, stdout: options.writeStdout ?? writtenOutput(sid) };
    }
    if (command !== icaclsPath(WIN_ENV)) return { status: 9009 };
    if (args[1] === '/save') {
      const dacl = options.dacl === undefined ? OWNER_ONLY_DACL : options.dacl;
      if (dacl === null) return { status: 5 };
      writeFileSync(args[2] ?? '', icaclsSaveFile(args[0] ?? '', dacl));
      return { status: 0 };
    }
    return { status: options.icacls ?? 0 };
  };
  return fake;
}

/** The icacls calls that limit a path (restrictToOwner), in order. */
const icaclsCalls = (fake: FakeWindows): (readonly string[])[] =>
  fake.calls.filter((c) => c.command === icaclsPath(WIN_ENV) && isLimit(c.args)).map((c) => c.args);

/** The runs of the fake POLDER_PYTHON, in order. */
const pythonCalls = (fake: FakeWindows): FakeCall[] =>
  fake.calls.filter((c) => c.command === FAKE_PYTHON);

/** Every PowerShell the fake was asked to start. */
const powershellCalls = (fake: FakeWindows) =>
  fake.calls.filter((c) => c.command === powershellPath(WIN_ENV));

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
      // By absolute path, never through PATH or the working directory.
      expect(fake.calls[0]?.command).toBe('D:\\WinRoot\\System32\\whoami.exe'); // hygiene: allow
      // The new data folder is limited to the user with icacls, by SID.
      expect(icaclsCalls(fake)).toEqual([[folder, ...LIMIT, `*${USER_SID}:(OI)(CI)F`]]);
      // The file itself: Python's winacl `write`, the token on stdin only, a minimal environment.
      expect(pythonCalls(fake)).toEqual([
        {
          command: FAKE_PYTHON,
          args: winaclArgs('write', token.path!),
          options: { env: { SystemRoot: 'D:\\WinRoot' }, input: `${token.value}\n` }, // hygiene: allow
        },
      ]);
      // No staging folder, no icacls on the file, no PowerShell (#453).
      expect(fake.calls.filter((c) => c.command === icaclsPath(WIN_ENV))).toHaveLength(1);
      expect(powershellCalls(fake)).toEqual([]);
      expect(readdirSync(folder)).toEqual([ADMIN_TOKEN_FILE]);
    });

    it("never passes the gateway's environment or the token on the command line", () => {
      const fake = fakeWindows();
      const token = load(fake, join(dir, 'env'));
      const [write] = pythonCalls(fake);
      expect(write?.options?.env).toEqual(pythonEnv(WIN_ENV));
      expect(Object.keys(write?.options?.env ?? {})).toEqual(['SystemRoot']);
      expect(JSON.stringify(write?.options?.env)).not.toContain('projects-token-of-this-run');
      expect(write?.args.join(' ')).not.toContain(token.value);
    });

    it.each([
      ['a user', USER_SID, ['S-1-5-18', 'S-1-5-32-544', 'S-1-3-4']],
      ['SYSTEM (a service)', 'S-1-5-18', ['S-1-5-32-544', 'S-1-3-4']],
    ])('never removes the account it grants to: %s', (_label, sid, removed) => {
      const fake = fakeWindows();
      expect(restrictToOwner('C:\\x', 'F', WIN_ENV, fake.run, jest.fn(), sid)).toBe(true); // hygiene: allow
      const [args] = icaclsCalls(fake);
      const list = args?.slice(args.indexOf('/remove:g') + 1, args.indexOf('/grant:r'));
      expect(list).toEqual(removed.map((other) => `*${other}`));
      expect(list).not.toContain(`*${sid}`);
      expect(args?.at(-1)).toBe(`*${sid}:F`);
      expect(MKDIR_TRUSTEES).toEqual(['S-1-5-18', 'S-1-5-32-544', 'S-1-3-4']);
    });

    it('writes no token file without a SID: the token stays in memory', () => {
      const fake = fakeWindows({ whoami: false });
      const warn = jest.fn();
      const folder = join(dir, 'no-sid');
      const token = load(fake, folder, warn);
      expect(token.source).toBe('memory');
      // Only the new data folder, by name; no Python write.
      expect(icaclsCalls(fake).map((args) => args.at(-1))).toEqual(['EXAMPLE\\alex:(OI)(CI)F']);
      expect(pythonCalls(fake)).toEqual([]);
      expect(readdirSync(folder)).toEqual([]);
      expect(warn).toHaveBeenCalledWith(expect.stringMatching(/^SECURITY: .*SID cannot be read/));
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
      expect(pythonCalls(fake)).toEqual([]);
      expect(readdirSync(folder)).toEqual([]);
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
        ['answers for another account', { writeStatus: 0, writeStdout: writtenOutput(OTHER_SID) }],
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
      expect(pythonCalls(fake).map((c) => c.args[3])).toEqual(['write', 'read']);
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

    it('still writes the file owner-only when icacls cannot limit a new data folder', () => {
      const fake = fakeWindows({ icacls: 5 });
      const warn = jest.fn();
      const folder = join(dir, 'acl-fails');
      const token = load(fake, folder, warn);
      expect(token.source).toBe('generated');
      expect(readdirSync(folder)).toEqual([ADMIN_TOKEN_FILE]);
      expect(warn).toHaveBeenCalledWith(expect.stringContaining('could not limit'));
    });

    it("reads an owner-only file as is, checked with the installation's Python", () => {
      const value = generateAdminToken();
      writeFileSync(join(dir, ADMIN_TOKEN_FILE), `${value}\n`);
      const fake = fakeWindows();
      const token = load(fake, dir);
      expect(token).toEqual({ value, source: 'file', path: join(dir, ADMIN_TOKEN_FILE) });
      expect(icaclsCalls(fake)).toEqual([]);
      expect(pythonCalls(fake)).toEqual([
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
      expect(icaclsCalls(fake)).toEqual([]);
    });

    describe('a file owned by Administrators (an elevated run wrote it)', () => {
      const sddl = `O:BAG:DUD:PAI(A;;FA;;;${USER_SID})`;

      it('is accepted by a member that is not elevated now (deny-only)', () => {
        writeFileSync(join(dir, ADMIN_TOKEN_FILE), generateAdminToken());
        expect(load(fakeWindows({ sddl, admin: true }), dir).source).toBe('file');
      });

      it('is accepted by an elevated member', () => {
        writeFileSync(join(dir, ADMIN_TOKEN_FILE), generateAdminToken());
        expect(load(fakeWindows({ sddl, admin: 'elevated' }), dir).source).toBe('file');
      });

      it('is refused by an account outside the group', () => {
        writeFileSync(join(dir, ADMIN_TOKEN_FILE), generateAdminToken());
        expect(() => load(fakeWindows({ sddl, admin: false }), dir)).toThrow(/another user/);
      });

      it('the owner rule itself', () => {
        const member = { sid: USER_SID, admin: true, aliases: [] };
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
      // A new file renamed over the old one by Python's winacl `replace`; no icacls on it.
      expect(pythonCalls(fake).map((c) => c.args[3])).toEqual(['read', 'replace']);
      expect(icaclsCalls(fake)).toEqual([]);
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

    it.each([
      ['the Python check fails or is blocked', { sddl: null }],
      ['whoami fails', { whoami: false }],
      ['the output is not JSON', { winacl: 'garbage' }],
      [
        'the check ran as another account',
        {
          winacl: JSON.stringify({
            owner: USER_SID,
            dacl: OWNER_ONLY_DACL,
            grants_others: false,
            sid: OTHER_SID,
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
      // The file is neither trusted nor "fixed": no icacls and no write on it.
      expect(icaclsCalls(fake)).toEqual([]);
      expect(pythonCalls(fake).map((c) => c.args[3])).not.toContain('replace');
      expect(readFileSync(join(dir, ADMIN_TOKEN_FILE), 'utf-8')).toBe(value);
      expect(warn).toHaveBeenCalledWith(expect.stringMatching(/^SECURITY: .*cannot be read/));
    });

    it('reads SIDs and the Administrators membership from whoami', () => {
      const run: RunProgram = () => ({ status: 0, stdout: whoamiOutput(true) });
      expect(windowsUser(WIN_ENV, run)).toEqual({ sid: USER_SID, admin: true, aliases: [] });
      const elevated: RunProgram = () => ({ status: 0, stdout: whoamiOutput('elevated') });
      expect(windowsUser(WIN_ENV, elevated)?.admin).toBe(true);
      const plain: RunProgram = () => ({ status: 0, stdout: whoamiOutput(false) });
      expect(windowsUser(WIN_ENV, plain)).toEqual({ sid: USER_SID, admin: false, aliases: [] });
      expect(windowsUser(WIN_ENV, () => ({ status: 1 }))).toBeNull();
      expect(windowsUser(WIN_ENV, () => ({ status: 0, stdout: '"x","y"' }))).toBeNull();
    });

    it.each([
      [
        "this computer's Administrator",
        BUILTIN_ADMIN_SID,
        'EXAMPLE\\Administrator',
        'EXAMPLE',
        ['LA'],
      ],
      ['the computer name in another case', BUILTIN_ADMIN_SID, 'example\\Admin', 'EXAMPLE', ['LA']],
      ["a domain's Administrator", BUILTIN_ADMIN_SID, 'CORP\\Administrator', 'EXAMPLE', []],
      ['COMPUTERNAME unset', BUILTIN_ADMIN_SID, 'EXAMPLE\\Administrator', undefined, []],
      ['a name without a domain part', BUILTIN_ADMIN_SID, 'Administrator', 'EXAMPLE', []],
      ["this computer's Guest (RID 501)", GUEST_SID, 'EXAMPLE\\Guest', 'EXAMPLE', ['LG']],
      // LA and LG name account SIDs (S-1-5-21-…) only, never another authority's RID 500.
      ['RID 500 outside S-1-5-21', 'S-1-5-80-1000000001-500', 'EXAMPLE\\svc', 'EXAMPLE', []],
      ['an ordinary account', USER_SID, 'EXAMPLE\\alex', 'EXAMPLE', []],
    ])(
      'knows a built-in account by its alias from whoami alone: %s',
      (_l, sid, name, pc, aliases) => {
        const fake = fakeWindows({ sid, name, admin: true });
        const env = pc === undefined ? WIN_ENV : { ...WIN_ENV, COMPUTERNAME: pc };
        expect(windowsUser(env, fake.run)).toEqual({ sid, admin: true, aliases });
        // whoami only: no PowerShell to resolve the alias (#453).
        expect(fake.calls.map((c) => c.command)).toEqual([whoamiPath(WIN_ENV)]);
      },
    );

    it('reads the built-in Administrator written as LA as the user', () => {
      const sddl = 'O:LAG:DUD:PAI(A;OICI;FA;;;LA)';
      expect(parseSddl(sddl, BUILTIN_ADMIN_SID, [], ['LA'])).toEqual({
        owner: BUILTIN_ADMIN_SID,
        grantsOthers: false,
      });
      // Without the alias, LA is someone else: fail closed.
      expect(parseSddl(sddl, BUILTIN_ADMIN_SID)).toEqual({ owner: 'LA', grantsOthers: true });
      // The Guest (LG) is not the user.
      const withGuest = `${sddl}(A;;FR;;;LG)`;
      expect(parseSddl(withGuest, BUILTIN_ADMIN_SID, [], ['LA'])?.grantsOthers).toBe(true);
    });

    /** The built-in Administrator of the computer EXAMPLE, whose entries read as LA. */
    const builtinAdmin = () =>
      fakeWindows({
        sid: BUILTIN_ADMIN_SID,
        name: 'EXAMPLE\\Administrator',
        admin: 'elevated',
        sddl: 'O:LAG:DUD:PAI(A;;FA;;;LA)',
      });

    it.each([
      ['COMPUTERNAME set', { COMPUTERNAME: 'EXAMPLE' }],
      // The windows-latest failure of e7dafa6: the spec gave the gateway no COMPUTERNAME, so the
      // staging folder's own `LA` entry read as another account's. The token file no longer
      // depends on it: polder_sdk.winacl compares SIDs, Windows resolves the alias.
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

    it.each([
      ['owner-only', OWNER_ONLY_SDDL, { owner: USER_SID, grantsOthers: false }],
      ['an inherited group entry', `O:${USER_SID}D:AI(A;ID;FA;;;BU)`, { grantsOthers: true }],
      ['a null DACL', `O:${USER_SID}D:NO_ACCESS_CONTROL`, { grantsOthers: true }],
      ['a deny entry only', `O:${USER_SID}D:P(D;;FA;;;WD)`, { grantsOthers: false }],
      ['an alias owner', `O:BAG:SYD:P(A;;FA;;;${USER_SID})`, { owner: 'S-1-5-32-544' }],
      [
        // The regex cannot read past nested parentheses: what follows must not go unseen.
        'a conditional ACE before a broad one',
        `O:${USER_SID}D:P(XA;;FA;;;${USER_SID};(@User.Project=="x"))(A;;FA;;;WD)`,
        { grantsOthers: true },
      ],
      ['trailing text', `O:${USER_SID}D:P(A;;FA;;;${USER_SID})junk`, { grantsOthers: true }],
      [
        'a SACL after the DACL',
        `O:${USER_SID}D:P(A;;FA;;;${USER_SID})S:AI(AU;SA;FA;;;WD)`,
        { grantsOthers: false },
      ],
    ])('parses SDDL: %s', (_label, sddl, expected) => {
      expect(parseSddl(sddl, USER_SID)).toEqual(expect.objectContaining(expected));
    });

    it('parses SDDL of an account written as an alias (LocalSystem)', () => {
      expect(parseSddl('O:SYG:SYD:PAI(A;;FA;;;SY)', 'S-1-5-18')).toEqual({
        owner: 'S-1-5-18',
        grantsOthers: false,
      });
      expect(parseSddl('nonsense', USER_SID)).toBeNull();
    });

    it('lets a caller allow more trustees', () => {
      const sddl = `O:${USER_SID}D:AI(A;ID;FA;;;SY)(A;ID;FA;;;BA)(A;ID;FA;;;${USER_SID})`;
      expect(parseSddl(sddl, USER_SID)?.grantsOthers).toBe(true);
      expect(parseSddl(sddl, USER_SID, ['S-1-5-18', 'S-1-5-32-544'])?.grantsOthers).toBe(false);
    });

    it.each([
      ['owner-only', OWNER_ONLY_DACL, { grantsOthers: false }],
      ['an inherited group entry', 'D:AI(A;ID;FA;;;BU)', { grantsOthers: true }],
      ['a null DACL', 'D:NO_ACCESS_CONTROL', { grantsOthers: true }],
      ['a deny entry only', 'D:P(D;;FA;;;WD)', { grantsOthers: false }],
      [
        'a conditional ACE before a broad one',
        `D:P(XA;;FA;;;${USER_SID};(@User.Project=="x"))(A;;FA;;;WD)`,
        { grantsOthers: true },
      ],
      ['trailing text', `D:P(A;;FA;;;${USER_SID})junk`, { grantsOthers: true }],
      [
        'the user written as LA, without the alias',
        'D:PAI(A;OICI;FA;;;LA)',
        { grantsOthers: true },
      ],
      ['an owner in front', OWNER_ONLY_SDDL, null],
      ['nothing', '', null],
    ])('parses a DACL on its own: %s', (_label, dacl, expected) => {
      expect(parseDacl(dacl, USER_SID)).toEqual(expected);
    });

    it('parses a DACL with the user written as an alias, and allowed trustees', () => {
      expect(parseDacl('D:PAI(A;OICI;FA;;;LA)', BUILTIN_ADMIN_SID, [], ['LA'])).toEqual({
        grantsOthers: false,
      });
      expect(parseDacl('D:PAI(A;OICI;FA;;;LA)(A;;FR;;;LG)', BUILTIN_ADMIN_SID, [], ['LA'])).toEqual(
        { grantsOthers: true },
      );
      const inherited = `D:AI(A;OICIID;FA;;;SY)(A;OICIID;FA;;;BA)(A;OICIID;FA;;;${USER_SID})`;
      expect(parseDacl(inherited, USER_SID, ['S-1-5-18', 'S-1-5-32-544'])).toEqual({
        grantsOthers: false,
      });
    });

    describe('parseIcaclsSave', () => {
      const utf16 = (text: string, bom: boolean): Buffer =>
        Buffer.concat([Buffer.from(bom ? [0xff, 0xfe] : []), Buffer.from(text, 'utf16le')]);

      it.each([
        ['UTF-16LE with a byte order mark', utf16(`data\r\n${OWNER_ONLY_DACL}\r\n`, true)],
        ['UTF-16LE without one', utf16(`data\r\n${OWNER_ONLY_DACL}\r\n`, false)],
        ['UTF-8 with CRLF', Buffer.from(`data\r\n${OWNER_ONLY_DACL}\r\n`, 'utf-8')],
        ['UTF-8 with LF, no final newline', Buffer.from(`data\n${OWNER_ONLY_DACL}`, 'utf-8')],
        [
          'a name with a space and an accent',
          utf16(`d\u00e9j\u00e0 vu\r\n${OWNER_ONLY_DACL}\r\n`, true),
        ],
        // No 0x00 byte in the first character: only decoding as UTF-16LE finds the D: line.
        [
          'UTF-16LE without one, a Cyrillic first character',
          utf16(`\u0414\u0430\u043d\u043d\u044b\u0435\r\n${OWNER_ONLY_DACL}\r\n`, false),
        ],
        [
          'UTF-16LE without one, a CJK first character',
          utf16(`\u6570\u636e\r\n${OWNER_ONLY_DACL}\r\n`, false),
        ],
        ['UTF-8, a CJK first character', Buffer.from(`\u6570\u636e\n${OWNER_ONLY_DACL}\n`)],
      ])('reads the DACL: %s', (_label, buffer) => {
        expect(parseIcaclsSave(buffer)).toBe(OWNER_ONLY_DACL);
      });

      it.each([
        ['an empty file', Buffer.alloc(0)],
        ['a name only', utf16('data\r\n', true)],
        ['no D: line', utf16(`data\r\nO:${USER_SID}\r\n`, true)],
        ['a DACL without a name', utf16(`${OWNER_ONLY_DACL}\r\n`, true)],
        ['two DACL lines', utf16(`${OWNER_ONLY_DACL}\r\n${OWNER_ONLY_DACL}\r\n`, true)],
        ['two objects', utf16(`a\r\n${OWNER_ONLY_DACL}\r\nb\r\nD:AI(A;;FA;;;WD)\r\n`, true)],
        ['a third line', utf16(`data\r\n${OWNER_ONLY_DACL}\r\nmore\r\n`, true)],
      ])('fails closed: %s', (_label, buffer) => {
        expect(parseIcaclsSave(buffer)).toBeNull();
      });
    });

    describe('readDacl', () => {
      it('saves the DACL with icacls by absolute path into a private temp folder', () => {
        const fake = fakeWindows({ dacl: OWNER_ONLY_DACL });
        const path = join(dir, 'a folder');
        expect(readDacl(path, WIN_ENV, fake.run)).toBe(OWNER_ONLY_DACL);
        expect(fake.calls).toHaveLength(1);
        const [call] = fake.calls;
        expect(call?.command).toBe(icaclsPath(WIN_ENV));
        const saved = call?.args[2] ?? '';
        expect(call?.args).toEqual([path, '/save', saved, '/q']);
        expect(dirname(dirname(saved))).toBe(tmpdir());
        expect(() => statSync(dirname(saved))).toThrow();
      });

      /** A run that puts `plant(saved)` where icacls would save, as another account might. */
      const planting =
        (plant: (saved: string) => void): RunProgram =>
        (_command, args) => {
          plant(args[2] ?? '');
          return { status: 0 };
        };

      it('never reads a saved file with a second hard link', () => {
        const elsewhere = join(dir, 'elsewhere.txt');
        writeFileSync(elsewhere, icaclsSaveFile('data', OWNER_ONLY_DACL));
        const run = planting((saved) => linkSync(elsewhere, saved));
        expect(readDacl(join(dir, 'x'), WIN_ENV, run)).toBeNull();
      });

      posixIt('never reads the saved file through a symbolic link', () => {
        const elsewhere = join(dir, 'elsewhere.txt');
        writeFileSync(elsewhere, icaclsSaveFile('data', OWNER_ONLY_DACL));
        const run = planting((saved) => symlinkSync(elsewhere, saved));
        expect(readDacl(join(dir, 'x'), WIN_ENV, run)).toBeNull();
      });

      it.each([
        ['icacls fails', () => ({ status: 5 })],
        ['icacls cannot start', () => ({ status: null, error: new Error('ENOENT') })],
        ['icacls writes nothing', () => ({ status: 0 })],
      ] as [string, RunProgram][])('is null when %s, and leaves no temp folder', (_l, run) => {
        let saved = '';
        const spy: RunProgram = (command, args) => {
          saved = args[2] ?? '';
          return run(command, args);
        };
        expect(readDacl(join(dir, 'x'), WIN_ENV, spy)).toBeNull();
        expect(saved).not.toBe('');
        expect(() => statSync(dirname(saved))).toThrow();
      });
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
        // Nothing is started in its place: no Python through PATH, no PowerShell.
        expect(fake.calls.map((c) => c.command)).toEqual([whoamiPath(WIN_ENV)]);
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

      it('reads a write answer with exactly its own keys', () => {
        expect(parseWinacl(JSON.stringify(written), 'write')).toEqual(written);
        expect(parseWinacl(JSON.stringify(written), 'replace')).toEqual(written);
        expect(parseWinacl(JSON.stringify(good), 'write')).toBeNull();
      });

      it('grants_others decides, not the SDDL text', () => {
        // The real module compares SIDs; the DACL text is for messages only.
        const value = existing();
        const winacl = JSON.stringify({ ...goodFor(), grants_others: true });
        const token = load(fakeWindows({ winacl }), dir, jest.fn());
        expect(token.source).toBe('generated');
        expect(token.value).not.toBe(value);
      });

      it('a sid other than whoami says: unknown, not trusted', () => {
        const value = existing();
        const winacl = JSON.stringify({ ...goodFor(), sid: OTHER_SID });
        const token = load(fakeWindows({ winacl }), dir, jest.fn());
        expect(token.source).toBe('memory');
        expect(token.value).not.toBe(value);
      });

      it.each([
        ['no token file yet', null, ['write']],
        ['a private file', OWNER_ONLY_SDDL, ['read']],
        ['an exposed file', `O:${USER_SID}G:DUD:AI(A;ID;FA;;;WD)`, ['read', 'replace']],
        ['a file the check cannot read', 'unreadable', ['read']],
        [
          'a file owned by another account',
          `O:${OTHER_SID}G:DUD:PAI(A;;FA;;;${USER_SID})`,
          ['read'],
        ],
      ])('starts no PowerShell on any path: %s', (_label, sddl, verbs) => {
        if (sddl !== null) existing();
        const fake = fakeWindows(sddl === 'unreadable' ? { sddl: null } : sddl ? { sddl } : {});
        try {
          load(fake, dir, jest.fn());
        } catch {
          // Another account's file stops the boot; what counts here is what was started.
        }
        const started = fake.calls.map((c) => c.command.toLowerCase());
        expect(started.some((c) => c.endsWith('powershell.exe') || c.endsWith('pwsh.exe'))).toBe(
          false,
        );
        expect(pythonCalls(fake).map((c) => c.args[3])).toEqual(verbs);
      });
    });

    it('no source of the gateway but a spec names PowerShell (#453)', () => {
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
                if (/powershell/i.test(line)) hits.push(`${relative(src, path)}:${index + 1}`);
              });
          }
        }
      };
      walk(src);
      // It did scan the gateway's sources, this module among them.
      expect(scanned).toContain(join('admin', 'admin-token.ts'));
      expect(hits).toEqual([]);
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
     * The real access list grants only this user, read as the gateway reads it: the user also by
     * alias (a runner may run as the built-in Administrator, `LA`), and the owner the user or,
     * for a member, Administrators.
     */
    const expectOwnerOnly = (sddl: string | null, user: ReturnType<typeof windowsUser>): void => {
      expect(user).not.toBeNull();
      const acl = parseSddl(sddl ?? '', user!.sid, [], user!.aliases);
      expect(acl?.grantsOthers).toBe(false);
      const owners = user!.admin ? [user!.sid, ADMINISTRATORS_SID] : [user!.sid];
      expect(owners).toContain(acl?.owner);
    };

    /** The real DACL of `path`, read with icacls as the gateway reads it, grants only the user. */
    const expectDaclOwnerOnly = (path: string, user: ReturnType<typeof windowsUser>): void => {
      expect(user).not.toBeNull();
      const dacl = readDacl(path, process.env, runWithoutShell);
      expect(dacl).toMatch(/^D:/);
      expect(parseDacl(dacl ?? '', user!.sid, [], user!.aliases)).toEqual({ grantsOthers: false });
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
        const user = windowsUser(process.env, runWithoutShell);
        // The owner: a test-only PowerShell read (icacls does not print it). The gateway's
        // Python makes the user itself the owner, elevated or not.
        const sddl = readSddl(path, process.env, runWithoutShell);
        expectOwnerOnly(sddl, user);
        expect(parseSddl(sddl ?? '', user!.sid, [], user!.aliases)?.owner).toBe(user!.sid);
        expectDaclOwnerOnly(path, user);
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
        const user = windowsUser(process.env, runWithoutShell);
        // The owner: a test-only PowerShell read (icacls does not print it).
        expectOwnerOnly(readSddl(token.path!, process.env, runWithoutShell), user);
        expectDaclOwnerOnly(token.path!, user);
        // The folder the gateway created is limited to the user too.
        expectDaclOwnerOnly(folder, user);
        expect(readdirSync(folder)).toEqual([ADMIN_TOKEN_FILE]);
        // Read back on the next start.
        expect(loadOrCreateAdminToken({ env, databasePath: db })).toEqual({
          ...token,
          source: 'file',
        });
      },
      60_000,
    );

    windowsIt(
      'on this host: readDacl reads a real folder before and after icacls limits it',
      () => {
        // A name icacls must write in UTF-16 to keep (a space and an accent).
        const folder = join(dir, 'acl d\u00e9j\u00e0 vu');
        mkdirSync(folder);
        const before = readDacl(folder, process.env, runWithoutShell);
        expect(before).toMatch(/^D:/);
        const user = windowsUser(process.env, runWithoutShell);
        expect(user).not.toBeNull();
        expect(parseDacl(before ?? '', user!.sid, [], user!.aliases)).not.toBeNull();
        const limited = restrictToOwner(
          folder,
          '(OI)(CI)F',
          process.env,
          runWithoutShell,
          jest.fn(),
          user!.sid,
        );
        expect(limited).toBe(true);
        expectDaclOwnerOnly(folder, user);
      },
      30_000,
    );
  });

  describe('icaclsPath', () => {
    const fallback = 'C:\\Windows\\System32\\icacls.exe'; // hygiene: allow

    it('uses SystemRoot, then windir', () => {
      expect(icaclsPath({ SystemRoot: 'E:\\Win' })).toBe('E:\\Win\\System32\\icacls.exe'); // hygiene: allow
      expect(icaclsPath({ windir: 'E:\\Win' })).toBe('E:\\Win\\System32\\icacls.exe'); // hygiene: allow
    });

    it.each([
      ['nothing', {}],
      ['a relative path', { SystemRoot: 'Windows' }],
      ['a drive without a root', { SystemRoot: 'C:Windows' }],
      ['a UNC share', { SystemRoot: '\\\\server.example.test\\share' }],
      ['a parent segment', { SystemRoot: 'C:\\Windows\\..\\Users\\x' }], // hygiene: allow
      ['a quote', { SystemRoot: 'C:\\Win"dows' }], // hygiene: allow
    ])('falls back to the default folder for %s', (_label, env) => {
      expect(icaclsPath(env)).toBe(fallback);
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
