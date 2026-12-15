/**
 * The admin token: POLDER_ADMIN_TOKEN wins, else the file in POLDER_DATA_DIR or next to the
 * threads database, created once with mode 0600 (the mode checks are skipped on Windows, which
 * has no POSIX modes: there the owner-only access list is checked with fake icacls, whoami and
 * POLDER_PYTHON runs (the Python check only for the owner of an existing token file; never
 * PowerShell, #453), and once for real on a Windows host, with the repository's Python).
 */

import fs, {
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
import { basename, dirname, join, resolve } from 'node:path';

import {
  ADMINISTRATORS_SID,
  ADMIN_TOKEN_FILE,
  MKDIR_TRUSTEES,
  PYTHON_ENV,
  type RunProgram,
  adminTokenPath,
  generateAdminToken,
  icaclsPath,
  loadOrCreateAdminToken,
  parseDacl,
  parseIcaclsSave,
  parseSddl,
  parseWinacl,
  powershellPath,
  pythonPath,
  readDacl,
  restrictToOwner,
  runWithoutShell,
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
/** A stand-in for the installation's Python: an existing file the fake runner answers for. */
const PYTHON_DIR = mkdtempSync(join(tmpdir(), 'polder-python-'));
const FAKE_PYTHON = join(PYTHON_DIR, 'python.exe');
writeFileSync(FAKE_PYTHON, '');
afterAll(() => rmSync(PYTHON_DIR, { recursive: true, force: true }));
const WIN_ENV = {
  SystemRoot: 'D:\\WinRoot', // hygiene: allow
  USERNAME: 'alex',
  USERDOMAIN: 'EXAMPLE',
  [PYTHON_ENV]: FAKE_PYTHON,
};
/** The arguments the gateway passes its Python for `path`. */
const winaclArgs = (path: string): string[] => ['-I', '-m', 'polder_sdk.winacl', path];

/**
 * On a Windows host, the gateway checks an existing token file with the installation's Python:
 * here POLDER_PYTHON when set, else the repository's virtual environment (`uv sync`). Elsewhere
 * nothing.
 */
const HOST_ENV: Record<string, string> =
  process.platform === 'win32'
    ? {
        [PYTHON_ENV]:
          process.env[PYTHON_ENV] ??
          resolve(process.cwd(), '..', '..', '.venv', 'Scripts', 'python.exe'),
      }
    : {};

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
    { POLDER_ACL_PATH: path },
  );
  const sddl = (result.stdout ?? '').trim();
  if (result.error || result.status !== 0 || !sddl.startsWith('O:')) return null;
  return sddl;
}

/**
 * What the fake POLDER_PYTHON prints for a file whose security descriptor is `sddl`, as
 * polder_sdk.winacl would: `owned_by_you` when the owner is the account (`sid`, or `LA` for the
 * built-in Administrator) or, for an elevated member, Administrators (the token's default
 * owner); the DACL part; the account's SID. Text that is not `O:…D:…` is printed as is.
 */
function winaclOutput(sddl: string, sid: string, admin: boolean): string {
  const owner = /^O:(S-1-[0-9-]+|[A-Z]{2})/.exec(sddl)?.[1];
  const at = sddl.indexOf('D:');
  if (owner === undefined || at < 0) return sddl;
  const ownerSid =
    owner === 'BA' ? ADMINISTRATORS_SID : owner === 'LA' && sid.endsWith('-500') ? sid : owner;
  const owned = ownerSid === sid || (admin && ownerSid === ADMINISTRATORS_SID);
  return `${JSON.stringify({ owned_by_you: owned, dacl: sddl.slice(at), sid })}\r\n`;
}

/** `name` is the /user line's account name, `<domain or computer>\\<user>`. */
function whoamiOutput(admin = false, sid = USER_SID, name = 'EXAMPLE\\alex'): string {
  const groups = [
    '"Everyone","Well-known group","S-1-1-0","Mandatory group"',
    admin ? '"BUILTIN\\Administrators","Alias","S-1-5-32-544","Group used for deny only"' : '',
  ];
  return `"${name}","${sid}"\r\n\r\n${groups.filter(Boolean).join('\r\n')}\r\n`;
}

/** What `icacls <path> /save <file>` writes: UTF-16LE with a byte order mark, CRLF lines. */
function icaclsSaveFile(path: string, dacl: string): Buffer {
  const text = `${basename(path)}\r\n${dacl}\r\n`;
  return Buffer.concat([Buffer.from([0xff, 0xfe]), Buffer.from(text, 'utf16le')]);
}

/**
 * On a Windows host, why a token was not written: the warnings, the account, and how the access
 * lists of `paths` read (SDDL and SIDs only; the warnings never hold the token). A spec that
 * expects a written token fails with this text, so a CI log shows the cause.
 */
function windowsDiagnosis(warnings: readonly string[], paths: readonly string[]): string {
  const env = process.env;
  const lines = [
    `warnings: ${JSON.stringify(warnings)}`,
    `windowsUser: ${JSON.stringify(windowsUser(env, runWithoutShell))}`,
  ];
  for (const path of paths) {
    lines.push(`readDacl(${path}): ${JSON.stringify(readDacl(path, env, runWithoutShell))}`);
    // The owner, which icacls does not print: a test-only PowerShell read.
    lines.push(`readSddl(${path}): ${JSON.stringify(readSddl(path, env, runWithoutShell))}`);
  }
  return lines.join('\n');
}

/** Expects a token written to disk; on Windows a failure says why (windowsDiagnosis). */
function expectGenerated(
  source: string,
  warnings: readonly string[],
  paths: readonly string[],
): void {
  if (source !== 'generated' && process.platform === 'win32') {
    throw new Error(`source "${source}", not "generated"\n${windowsDiagnosis(warnings, paths)}`);
  }
  expect(source).toBe('generated');
}

interface FakeWindows {
  run: RunProgram;
  calls: { command: string; args: readonly string[]; extraEnv?: Record<string, string> }[];
  /**
   * What each icacls saw at its path: a folder's entries, a file's content, null when the path
   * did not exist.
   */
  seenAtIcacls: (string[] | string | null)[];
}

/** A staging folder of writeWindowsTokenFile. */
const isStaging = (path: string): boolean => /\.admin-token\.[0-9a-f]{16}\.staging$/.test(path);

/** The arguments of an icacls call that limits a path (restrictToOwner), not /save or /setowner. */
const isLimit = (args: readonly string[]): boolean =>
  args[1] !== '/save' && args[1] !== '/setowner';

/**
 * Fake whoami, POLDER_PYTHON (polder_sdk.winacl, for an existing token file only) and icacls; a
 * PowerShell start fails the spec (#453). icacls that
 * limits a path exits with `icacls`, or per call `icaclsStatus(n)` for the n-th such call
 * (0-based); `/setowner` exits with `setowner`; `/save <file>` writes `stagingDacl` for a
 * staging folder and `dacl` for anything else to that file as icacls does (both owner-only by
 * default; null: icacls fails and writes nothing). The Python check answers for `sddl`
 * (winaclOutput; owner-only by default; null: Python exits 2), or prints `winacl` as is when set.
 * `onIcacls` (limit calls) and `onGetAcl` (the Python check) run first, to play another account
 * acting at that moment. `sid` and `name` are the account whoami reports.
 */
function fakeWindows(
  options: {
    whoami?: boolean;
    admin?: boolean;
    sid?: string;
    name?: string;
    sddl?: string | null;
    winacl?: string;
    dacl?: string | null;
    stagingDacl?: string | null;
    icacls?: number;
    icaclsStatus?: (n: number) => number;
    setowner?: number;
    onIcacls?: (path: string) => void;
    onGetAcl?: (path: string) => void;
  } = {},
): FakeWindows {
  const fake: FakeWindows = { run: () => ({ status: 0 }), calls: [], seenAtIcacls: [] };
  fake.run = (command, args, extraEnv) => {
    fake.calls.push({ command, args, ...(extraEnv ? { extraEnv: { ...extraEnv } } : {}) });
    if (command === whoamiPath(WIN_ENV)) {
      return options.whoami === false
        ? { status: 1 }
        : { status: 0, stdout: whoamiOutput(options.admin, options.sid, options.name) };
    }
    if (command === powershellPath(WIN_ENV)) {
      throw new Error('the gateway started PowerShell (#453)');
    }
    if (command === FAKE_PYTHON) {
      options.onGetAcl?.(args[3] ?? '');
      if (options.winacl !== undefined) return { status: 0, stdout: options.winacl };
      const sddl = options.sddl === undefined ? OWNER_ONLY_SDDL : options.sddl;
      if (sddl === null) return { status: 2, stdout: '' };
      return {
        status: 0,
        stdout: winaclOutput(sddl, options.sid ?? USER_SID, options.admin ?? false),
      };
    }
    if (command !== icaclsPath(WIN_ENV)) return { status: 9009 };
    const path = args[0] ?? '';
    if (args[1] === '/setowner') return { status: options.setowner ?? 0 };
    if (args[1] === '/save') {
      const chosen = isStaging(path) ? options.stagingDacl : options.dacl;
      const dacl = chosen === undefined ? OWNER_ONLY_DACL : chosen;
      if (dacl === null) return { status: 5 };
      writeFileSync(args[2] ?? '', icaclsSaveFile(path, dacl));
      return { status: 0 };
    }
    options.onIcacls?.(path);
    let seen: string[] | string | null = null;
    try {
      seen = statSync(path).isDirectory() ? readdirSync(path) : readFileSync(path, 'utf-8');
    } catch {
      seen = null;
    }
    fake.seenAtIcacls.push(seen);
    const n = fake.seenAtIcacls.length - 1;
    return { status: options.icaclsStatus ? options.icaclsStatus(n) : (options.icacls ?? 0) };
  };
  return fake;
}

/** The icacls calls that limit a path (restrictToOwner), in order. */
const icaclsCalls = (fake: FakeWindows): (readonly string[])[] =>
  fake.calls.filter((c) => c.command === icaclsPath(WIN_ENV) && isLimit(c.args)).map((c) => c.args);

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

  it('creates the file once, then reads it back', () => {
    const warnings: string[] = [];
    const first = loadOrCreateAdminToken({
      env: { ...HOST_ENV },
      databasePath: db,
      warn: (message) => warnings.push(message),
    });
    expectGenerated(first.source, warnings, [dir, join(dir, 'state')]);
    expect(first.path).toBe(join(dir, 'state', ADMIN_TOKEN_FILE));
    expect(readFileSync(first.path!, 'utf-8').trim()).toBe(first.value);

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
    const load = (fake: FakeWindows, folder: string, warn = jest.fn(), env = {}) =>
      loadOrCreateAdminToken({
        env: { ...WIN_ENV, ...env, POLDER_DATA_DIR: folder },
        databasePath: db,
        platform: 'win32',
        run: fake.run,
        warn,
      });

    it('writes through a staging folder made private while empty, then links the file', () => {
      const fake = fakeWindows();
      const folder = join(dir, 'fresh-win');
      const token = load(fake, folder);

      expect(token.source).toBe('generated');
      expect(readFileSync(token.path!, 'utf-8').trim()).toBe(token.value);
      // By absolute path, never `icacls` through PATH or the working directory.
      const icacls = 'D:\\WinRoot\\System32\\icacls.exe'; // hygiene: allow
      expect(fake.calls[0]?.command).toBe('D:\\WinRoot\\System32\\whoami.exe'); // hygiene: allow
      // No PowerShell when there is no token file yet (#453).
      expect(powershellCalls(fake)).toEqual([]);
      const all = fake.calls.filter((c) => c.command === icacls).map((c) => c.args);
      expect(all).toHaveLength(5);
      const calls = icaclsCalls(fake);
      expect(calls[0]).toEqual([folder, ...LIMIT, `*${USER_SID}:(OI)(CI)F`]);
      // A new staging folder in the data folder, made private while it is still empty: no one
      // else can have opened a file in it.
      const staging = calls[1]?.[0] ?? '';
      expect(dirname(staging)).toBe(folder);
      expect(staging).toMatch(/\.admin-token\.[0-9a-f]{16}\.staging$/);
      // `/L` on every icacls call on the staging folder: a junction in its place is changed and
      // read itself, never the folder it points to. The data folder above gets none.
      expect(calls[1]?.slice(1)).toEqual([...LIMIT, `*${USER_SID}:(OI)(CI)F`, '/L']);
      expect(fake.seenAtIcacls[1]).toEqual([]);
      // Then it becomes the user's, and its access list is read back, before the file exists.
      expect(all[1]).toEqual(calls[1]);
      expect(all[2]).toEqual([staging, '/setowner', `*${USER_SID}`, '/L', '/q']);
      const [savedFrom, save, saved, onLink, quiet] = all[3] ?? [];
      expect([savedFrom, save, onLink, quiet]).toEqual([staging, '/save', '/L', '/q']);
      // icacls saves into a private folder of its own under the temp folder, removed afterwards.
      expect(dirname(dirname(saved ?? ''))).toBe(tmpdir());
      expect(basename(dirname(saved ?? ''))).toMatch(/^polder-acl-/);
      expect(() => statSync(dirname(saved ?? ''))).toThrow();
      expect(all[4]).toEqual(calls[2]);
      // The temporary file lives inside it and is made private before the token is written.
      expect(calls[2]).toEqual([join(staging, ADMIN_TOKEN_FILE), ...LIMIT, `*${USER_SID}:F`]);
      expect(fake.seenAtIcacls[2]).toBe('');
      // Linked into place; the temporary file and the staging folder are gone.
      expect(readdirSync(folder)).toEqual([ADMIN_TOKEN_FILE]);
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
      // Only the new data folder, by name; no staging folder, no file by name.
      expect(icaclsCalls(fake).map((args) => args.at(-1))).toEqual(['EXAMPLE\\alex:(OI)(CI)F']);
      expect(readdirSync(folder)).toEqual([]);
      expect(warn).toHaveBeenCalledWith(expect.stringMatching(/^SECURITY: .*SID cannot be read/));
    });

    describe('a staging folder swapped before icacls', () => {
      /** Another account renames the new staging folder away and puts `replacement` there. */
      const swapOnce = (replacement: (staging: string) => void) => {
        let done = false;
        return (path: string) => {
          if (done || !isStaging(path)) return;
          done = true;
          renameSync(path, `${path}.moved`);
          replacement(path);
        };
      };

      it('a junction to another folder: nothing lands there, the token stays in memory', () => {
        const attacker = join(dir, 'attacker');
        mkdirSync(attacker);
        const folder = join(dir, 'data');
        mkdirSync(folder);
        const warn = jest.fn();
        const fake = fakeWindows({
          onIcacls: swapOnce((staging) => symlinkSync(attacker, staging, 'junction')),
        });
        const token = load(fake, folder, warn);
        expect(token.source).toBe('memory');
        expect(readdirSync(attacker)).toEqual([]);
        expect(readdirSync(folder)).not.toContain(ADMIN_TOKEN_FILE);
        expect(warn).toHaveBeenCalledWith(expect.stringMatching(/^SECURITY: .*replaced by a link/));
      });

      it('a folder that still lets another account in: the token stays in memory', () => {
        const folder = join(dir, 'data');
        mkdirSync(folder);
        const warn = jest.fn();
        const fake = fakeWindows({
          onIcacls: swapOnce((staging) => mkdirSync(staging)),
          stagingDacl: `D:PAI(A;OICI;FA;;;${USER_SID})(A;OICI;FA;;;${OTHER_SID})`,
        });
        const token = load(fake, folder, warn);
        expect(token.source).toBe('memory');
        expect(readdirSync(folder)).not.toContain(ADMIN_TOKEN_FILE);
        expect(warn).toHaveBeenCalledWith(expect.stringMatching(/^SECURITY: .*not private/));
      });

      it('a folder this account cannot take ownership of: the token stays in memory', () => {
        const folder = join(dir, 'data');
        mkdirSync(folder);
        const warn = jest.fn();
        const fake = fakeWindows({ setowner: 5 });
        const token = load(fake, folder, warn);
        expect(token.source).toBe('memory');
        expect(readdirSync(folder)).toEqual([]);
        // Nothing was read or created in it after the failed /setowner.
        const icacls = fake.calls.filter((c) => c.command === icaclsPath(WIN_ENV));
        expect(icacls.at(-1)?.args[1]).toBe('/setowner');
        expect(warn).toHaveBeenCalledWith(expect.stringContaining('could not make this account'));
        expect(warn).toHaveBeenCalledWith(
          expect.stringMatching(/^SECURITY: .*cannot be limited to this user/),
        );
      });

      it('a folder with something in it already: the token stays in memory', () => {
        const folder = join(dir, 'data');
        mkdirSync(folder);
        const warn = jest.fn();
        const fake = fakeWindows({
          onIcacls: (path) => {
            if (isStaging(path)) writeFileSync(join(path, 'planted'), 'x');
          },
        });
        const token = load(fake, folder, warn);
        expect(token.source).toBe('memory');
        expect(readdirSync(folder)).not.toContain(ADMIN_TOKEN_FILE);
        expect(fake.calls.some((c) => c.args[1] === '/save')).toBe(false);
        expect(warn).toHaveBeenCalledWith(expect.stringMatching(/^SECURITY: .*not empty/));
      });

      it.each([
        ['icacls fails', null],
        ['its output has no DACL', 'garbage'],
      ])(
        'a staging folder whose permissions cannot be read (%s): memory',
        (_label, stagingDacl) => {
          const warn = jest.fn();
          const token = load(fakeWindows({ stagingDacl }), dir, warn);
          expect(token.source).toBe('memory');
          expect(readdirSync(dir)).toEqual([]);
          expect(warn).toHaveBeenCalledWith(
            expect.stringMatching(/^SECURITY: .*staging folder .*cannot be read \(icacls/),
          );
        },
      );
    });

    it('reads the token only after the check: a malformed file it cannot check is not read', () => {
      writeFileSync(join(dir, ADMIN_TOKEN_FILE), 'short secret');
      const warn = jest.fn();
      // Before: the malformed content threw before the owner was looked at.
      const token = load(fakeWindows({ sddl: null }), dir, warn);
      expect(token.source).toBe('memory');
      expect(warn).toHaveBeenCalledWith(expect.stringMatching(/^SECURITY: .*cannot be read/));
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

    it('does not use a file swapped between the check and the read', () => {
      const path = join(dir, ADMIN_TOKEN_FILE);
      writeFileSync(path, `${generateAdminToken()}\n`);
      const planted = generateAdminToken();
      const warn = jest.fn();
      const fake = fakeWindows({
        // Right after the Python check approved the file, another account puts its own in place.
        onGetAcl: (target) => {
          if (target !== path) return;
          renameSync(path, `${path}.old`);
          writeFileSync(path, `${planted}\n`);
        },
      });
      const token = load(fake, dir, warn);
      expect(token.source).toBe('memory');
      expect(token.value).not.toBe(planted);
      expect(warn).toHaveBeenCalledWith(expect.stringMatching(/^SECURITY: .*replaced while/));
    });

    it('says when another process holds the old token file open', () => {
      writeFileSync(join(dir, ADMIN_TOKEN_FILE), generateAdminToken());
      const warn = jest.fn();
      const held = Object.assign(new Error('EPERM: operation not permitted, rename'), {
        code: 'EPERM',
      });
      const rename = jest.spyOn(fs, 'renameSync').mockImplementation(() => {
        throw held;
      });
      try {
        const token = load(fakeWindows({ sddl: `O:${USER_SID}D:AI(A;ID;FA;;;BU)` }), dir, warn);
        expect(token.source).toBe('memory');
      } finally {
        rename.mockRestore();
      }
      expect(warn).toHaveBeenCalledWith(
        expect.stringContaining('EPERM: another process holds the old token file open'),
      );
      // The staging folder is gone all the same.
      expect(readdirSync(dir)).toEqual([ADMIN_TOKEN_FILE]);
    });

    it('removes stale staging folders, never through a link', () => {
      const old = new Date(Date.now() - 10 * 60_000);
      const name = (hex: string) => `.admin-token.${hex}.staging`;
      // A stale one a crashed gateway left, with its temporary file.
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
      writeFileSync(join(dir, ADMIN_TOKEN_FILE), `${generateAdminToken()}\n`);

      load(fakeWindows(), dir);

      const left = readdirSync(dir);
      expect(left).not.toContain(name('0123456789abcdef'));
      expect(left).toContain(name('fedcba9876543210'));
      expect(left).toContain(name('00000000aaaaaaaa'));
      expect(left).toContain('.admin-token.xyz.staging');
      expect(readFileSync(join(victim, ADMIN_TOKEN_FILE), 'utf-8')).toBe('keep');
    });

    it('writes no file and keeps the token in memory when the staging folder stays open', () => {
      const fake = fakeWindows({ icacls: 5 });
      const warn = jest.fn();
      const folder = join(dir, 'acl-fails');
      const token = load(fake, folder, warn);
      expect(token).toEqual({ value: expect.any(String), source: 'memory', path: null });
      expect(token.value).toMatch(/^[A-Za-z0-9_-]{43}$/);
      // Nothing was created in the staging folder, and it is gone.
      expect(fake.seenAtIcacls[1]).toEqual([]);
      expect(fake.calls.filter((c) => c.command === icaclsPath(WIN_ENV))).toHaveLength(2);
      expect(readdirSync(folder)).toEqual([]);
      expect(warn).toHaveBeenCalledWith(expect.stringContaining('icacls'));
      expect(warn).toHaveBeenCalledWith(expect.stringContaining('SECURITY'));
    });

    it('keeps the token in memory when the temporary file cannot be made private', () => {
      // The data folder exists: the staging folder (0) works, the file (1) does not.
      const fake = fakeWindows({ icaclsStatus: (n) => (n === 1 ? 5 : 0) });
      const warn = jest.fn();
      const token = load(fake, dir, warn);
      expect(token.source).toBe('memory');
      expect(readdirSync(dir)).toEqual([]);
      expect(warn).toHaveBeenCalledWith(expect.stringContaining('SECURITY'));
    });

    it("reads an owner-only file as is, checked with the installation's Python", () => {
      const value = generateAdminToken();
      writeFileSync(join(dir, ADMIN_TOKEN_FILE), `${value}\n`);
      const fake = fakeWindows();
      const token = load(fake, dir);
      expect(token).toEqual({ value, source: 'file', path: join(dir, ADMIN_TOKEN_FILE) });
      expect(icaclsCalls(fake)).toEqual([]);
      const python = fake.calls.filter((c) => c.command === FAKE_PYTHON);
      expect(python).toEqual([
        { command: FAKE_PYTHON, args: winaclArgs(join(dir, ADMIN_TOKEN_FILE)) },
      ]);
    });

    it('refuses a file owned by another account', () => {
      writeFileSync(join(dir, ADMIN_TOKEN_FILE), generateAdminToken());
      const warn = jest.fn();
      const fake = fakeWindows({ sddl: `O:${OTHER_SID}G:DUD:PAI(A;;FA;;;${USER_SID})` });
      expect(() => load(fake, dir, warn)).toThrow(/belongs to another user/);
      expect(warn).toHaveBeenCalledWith(expect.stringContaining('not to this user'));
      expect(icaclsCalls(fake)).toEqual([]);
    });

    it('accepts a file owned by Administrators only for a member of that group', () => {
      writeFileSync(join(dir, ADMIN_TOKEN_FILE), generateAdminToken());
      const sddl = `O:BAG:DUD:PAI(A;;FA;;;${USER_SID})`;
      expect(load(fakeWindows({ sddl, admin: true }), dir).source).toBe('file');
      expect(() => load(fakeWindows({ sddl, admin: false }), dir)).toThrow(/another user/);
    });

    it('replaces a token that others could read with a new one, with a warning', () => {
      const old = generateAdminToken();
      writeFileSync(join(dir, ADMIN_TOKEN_FILE), `${old}\n`);
      const warn = jest.fn();
      const fake = fakeWindows({
        sddl: `O:${USER_SID}G:DUD:AI(A;ID;FA;;;SY)(A;ID;0x1200a9;;;BU)(A;ID;FA;;;${USER_SID})`,
      });
      const token = load(fake, dir, warn);
      expect(token.source).toBe('generated');
      expect(token.value).not.toBe(old);
      expect(readFileSync(join(dir, ADMIN_TOKEN_FILE), 'utf-8').trim()).toBe(token.value);
      // Written through the staging folder, renamed over the old file.
      expect(icaclsCalls(fake).map((args) => args[args.indexOf('/grant:r') + 1])).toEqual([
        `*${USER_SID}:(OI)(CI)F`,
        `*${USER_SID}:F`,
      ]);
      expect(readdirSync(dir)).toEqual([ADMIN_TOKEN_FILE]);
      expect(warn).toHaveBeenCalledWith(expect.stringContaining('replaced by a new token'));
    });

    it('does not use a readable file it cannot replace: the token stays in memory', () => {
      const value = generateAdminToken();
      writeFileSync(join(dir, ADMIN_TOKEN_FILE), value);
      const warn = jest.fn();
      const fake = fakeWindows({ sddl: `O:${USER_SID}G:DUD:AI(A;ID;FA;;;WD)`, icacls: 5 });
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
        { winacl: JSON.stringify({ owned_by_you: true, dacl: OWNER_ONLY_DACL, sid: OTHER_SID }) },
      ],
    ])('fails closed when the owner cannot be checked: %s', (_label, options) => {
      const value = generateAdminToken();
      writeFileSync(join(dir, ADMIN_TOKEN_FILE), value);
      const warn = jest.fn();
      const fake = fakeWindows(options);
      const token = load(fake, dir, warn);
      expect(token.source).toBe('memory');
      expect(token.value).not.toBe(value);
      // The file is neither trusted nor "fixed": no icacls on it.
      expect(icaclsCalls(fake)).toEqual([]);
      expect(readFileSync(join(dir, ADMIN_TOKEN_FILE), 'utf-8')).toBe(value);
      expect(warn).toHaveBeenCalledWith(expect.stringMatching(/^SECURITY: .*cannot be read/));
    });

    it('reads SIDs and the Administrators membership from whoami', () => {
      const run: RunProgram = () => ({ status: 0, stdout: whoamiOutput(true) });
      expect(windowsUser(WIN_ENV, run)).toEqual({ sid: USER_SID, admin: true, aliases: [] });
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
        admin: true,
        sddl: 'O:LAG:DUD:PAI(A;OICI;FA;;;LA)',
        stagingDacl: 'D:PAI(A;OICI;FA;;;LA)',
      });

    it('keeps the token file of the built-in Administrator, whose entries read as LA', () => {
      const fake = builtinAdmin();
      const warn = jest.fn();
      const folder = join(dir, 'builtin-admin');
      const first = load(fake, folder, warn, { COMPUTERNAME: 'EXAMPLE' });
      expect(first.source).toBe('generated');
      expect(readFileSync(first.path!, 'utf-8').trim()).toBe(first.value);
      expect(fake.calls).toContainEqual(
        expect.objectContaining({
          args: [expect.any(String), '/setowner', `*${BUILTIN_ADMIN_SID}`, '/L', '/q'],
        }),
      );
      expect(load(fake, folder, warn, { COMPUTERNAME: 'EXAMPLE' })).toEqual({
        ...first,
        source: 'file',
      });
      expect(warn).not.toHaveBeenCalledWith(expect.stringMatching(/^SECURITY/));
    });

    it("keeps the token in memory when LA is not this computer's Administrator", () => {
      const warn = jest.fn();
      const token = load(builtinAdmin(), join(dir, 'unresolved'), warn, { COMPUTERNAME: 'OTHER' });
      expect(token.source).toBe('memory');
      expect(warn).toHaveBeenCalledWith(expect.stringMatching(/^SECURITY: .*not private/));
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

      it('passes /L only when asked (the staging folder), before /q', () => {
        const fake = fakeWindows({ dacl: OWNER_ONLY_DACL });
        const path = join(dir, 'a folder');
        expect(readDacl(path, WIN_ENV, fake.run, true)).toBe(OWNER_ONLY_DACL);
        const args = fake.calls[0]?.args ?? [];
        expect(args).toEqual([path, '/save', args[2], '/L', '/q']);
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
        ['missing', { [PYTHON_ENV]: join(PYTHON_DIR, 'missing', 'python.exe') }],
        ['a folder', { [PYTHON_ENV]: PYTHON_DIR }],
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

      it('accepts only an absolute path to an existing file', () => {
        expect(pythonPath({ [PYTHON_ENV]: FAKE_PYTHON })).toBe(FAKE_PYTHON);
        expect(pythonPath({})).toBeNull();
        expect(pythonPath({ [PYTHON_ENV]: 'python' })).toBeNull();
        expect(pythonPath({ [PYTHON_ENV]: PYTHON_DIR })).toBeNull();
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
          owned_by_you: false,
          dacl: OWNER_ONLY_DACL,
          sid: USER_SID,
        });
        expect(() => load(fakeWindows({ winacl }), dir)).toThrow(/belongs to another user/);
      });

      const good = { owned_by_you: true, dacl: OWNER_ONLY_DACL, sid: USER_SID };
      it.each([
        ['empty output', ''],
        ['not JSON', 'O:BAD:P(A;;FA;;;BA)'],
        ['an array', JSON.stringify([good])],
        ['null', 'null'],
        ['two lines', `${JSON.stringify(good)}\n${JSON.stringify(good)}`],
        ['an extra key', JSON.stringify({ ...good, owner: USER_SID })],
        ['a missing key', JSON.stringify({ dacl: good.dacl, sid: good.sid })],
        ['owned_by_you as a string', JSON.stringify({ ...good, owned_by_you: 'true' })],
        ['a DACL that is not D:', JSON.stringify({ ...good, dacl: `O:${USER_SID}` })],
        ['a sid that is not a SID', JSON.stringify({ ...good, sid: 'alex' })],
      ])('fails closed on malformed output: %s', (_label, winacl) => {
        expect(parseWinacl(winacl)).toBeNull();
        const value = existing();
        const token = load(fakeWindows({ winacl }), dir, jest.fn());
        expect(token.source).toBe('memory');
        expect(token.value).not.toBe(value);
      });

      it('reads well-formed output, a trailing line break included', () => {
        expect(parseWinacl(`${JSON.stringify(good)}\r\n`)).toEqual(good);
      });

      it('a sid other than whoami says: unknown, not trusted', () => {
        const value = existing();
        const winacl = JSON.stringify({ ...good, sid: OTHER_SID });
        const token = load(fakeWindows({ winacl }), dir, jest.fn());
        expect(token.source).toBe('memory');
        expect(token.value).not.toBe(value);
      });

      it.each([
        ['no token file yet', null],
        ['a private file', OWNER_ONLY_SDDL],
        ['an exposed file', `O:${USER_SID}G:DUD:AI(A;ID;FA;;;WD)`],
        ['a file the check cannot read', 'unreadable'],
        ['a file owned by another account', `O:${OTHER_SID}G:DUD:PAI(A;;FA;;;${USER_SID})`],
      ])('starts no PowerShell on any path: %s', (_label, sddl) => {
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
        expect(fake.calls.filter((c) => c.command === FAKE_PYTHON)).toHaveLength(
          sddl === null ? 0 : 1,
        );
      });
    });

    /**
     * The real access list grants only this user, read as the gateway reads it: the user also by
     * alias (a runner may run as the built-in Administrator, `LA`), and the owner the user or,
     * for an elevated member, Administrators.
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

    windowsIt(
      'on this host: a token file that inherited a broader list is replaced, owner-only',
      () => {
        // A file under the temp folder inherits SYSTEM and Administrators entries.
        const path = join(dir, ADMIN_TOKEN_FILE);
        const old = generateAdminToken();
        writeFileSync(path, `${old}\n`);
        const warnings: string[] = [];
        const token = loadOrCreateAdminToken({
          env: { ...process.env, ...HOST_ENV, POLDER_DATA_DIR: dir, POLDER_ADMIN_TOKEN: '' },
          databasePath: db,
          warn: (message) => warnings.push(message),
        });
        expectGenerated(token.source, warnings, [dir, path]);
        expect(token.value).not.toBe(old);
        expect(readFileSync(path, 'utf-8').trim()).toBe(token.value);
        const user = windowsUser(process.env, runWithoutShell);
        // The owner: a test-only PowerShell read (icacls does not print it).
        expectOwnerOnly(readSddl(path, process.env, runWithoutShell), user);
        expectDaclOwnerOnly(path, user);
        expect(readdirSync(dir)).toEqual([ADMIN_TOKEN_FILE]);
      },
      30_000,
    );

    windowsIt(
      'on this host: the new file grants only the current user',
      () => {
        const folder = join(dir, 'real-acl');
        const warnings: string[] = [];
        const token = loadOrCreateAdminToken({
          env: { ...process.env, POLDER_DATA_DIR: folder, POLDER_ADMIN_TOKEN: '' },
          databasePath: db,
          warn: (message) => warnings.push(message),
        });
        expectGenerated(token.source, warnings, [dir, folder]);
        const user = windowsUser(process.env, runWithoutShell);
        // The owner: a test-only PowerShell read (icacls does not print it).
        expectOwnerOnly(readSddl(token.path!, process.env, runWithoutShell), user);
        expectDaclOwnerOnly(token.path!, user);
        // The folder the gateway created is limited to the user too.
        expectDaclOwnerOnly(folder, user);
        expect(readdirSync(folder)).toEqual([ADMIN_TOKEN_FILE]);
      },
      30_000,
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
