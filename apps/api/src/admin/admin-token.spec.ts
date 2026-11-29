/**
 * The admin token: POLDER_ADMIN_TOKEN wins, else the file in POLDER_DATA_DIR or next to the
 * threads database, created once with mode 0600 (the mode checks are skipped on Windows, which
 * has no POSIX modes: there the owner-only access list is checked with fake icacls, whoami and
 * PowerShell runs, and once for real on a Windows host).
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
} from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';

import {
  ADMINISTRATORS_SID,
  ADMIN_TOKEN_FILE,
  type RunProgram,
  adminTokenPath,
  generateAdminToken,
  icaclsPath,
  loadOrCreateAdminToken,
  parseSddl,
  powershellPath,
  readSddl,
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
/** This computer's built-in Administrator (RID 500), which SDDL writes as `LA`. */
const BUILTIN_ADMIN_SID = 'S-1-5-21-1000000001-1000000002-1000000003-500';
const WIN_ENV = { SystemRoot: 'D:\\WinRoot', USERNAME: 'alex', USERDOMAIN: 'EXAMPLE' }; // hygiene: allow

function whoamiOutput(admin = false, sid = USER_SID): string {
  const groups = [
    '"Everyone","Well-known group","S-1-1-0","Mandatory group"',
    admin ? '"BUILTIN\\Administrators","Alias","S-1-5-32-544","Group used for deny only"' : '',
  ];
  return `"EXAMPLE\\alex","${sid}"\r\n\r\n${groups.filter(Boolean).join('\r\n')}\r\n`;
}

/**
 * On a Windows host, why a token was not written: the warnings, the account, and how the access
 * lists of `paths` read (SDDL and SIDs only; the warnings never hold the token). A spec that
 * expects a written token fails with this text, so a CI log shows the cause.
 */
function windowsDiagnosis(warnings: readonly string[], paths: readonly string[]): string {
  const env = process.env;
  const user = windowsUser(env, runWithoutShell);
  const lines = [
    `warnings: ${JSON.stringify(warnings)}`,
    `windowsUser: ${JSON.stringify(user)}`,
    `PSModulePath: ${env['PSModulePath'] ?? '(unset)'}`,
  ];
  for (const path of paths) {
    lines.push(`readSddl(${path}): ${JSON.stringify(readSddl(path, env, runWithoutShell))}`);
  }
  // Folders made like a staging folder, in the first path: how icacls variants leave them.
  const base = paths[0] ?? tmpdir();
  const grant = `*${user?.sid ?? 'S-1-0-0'}:(OI)(CI)F`;
  const variants: [string, string, string[][]][] = [
    ['combined', base, [['/inheritance:r', '/grant:r', grant]]],
    ['inheritance only', base, [['/inheritance:r']]],
    ['grant, then inheritance', base, [['/grant:r', grant], ['/inheritance:r']]],
    [
      'with remove:g',
      base,
      [
        [
          '/inheritance:r',
          '/remove:g',
          '*S-1-5-18',
          '*S-1-5-32-544',
          '*S-1-3-4',
          '/grant:r',
          grant,
        ],
      ],
    ],
    [
      'combined, nested',
      join(base, `.probe-${process.pid}-combined`),
      [['/inheritance:r', '/grant:r', grant]],
    ],
  ];
  const made: string[] = [];
  try {
    for (const [label, parent, calls] of variants) {
      const probe = join(parent, `.probe-${process.pid}-${label.replace(/[^a-z]+/g, '-')}`);
      mkdirSync(probe);
      made.unshift(probe);
      for (const args of calls) {
        const r = runWithoutShell(icaclsPath(env), [probe, ...args]);
        lines.push(
          `probe ${label}: icacls ${args.join(' ')} -> ${r.status} ${JSON.stringify(r.stdout?.trim())}`,
        );
      }
      lines.push(`probe ${label}: ${JSON.stringify(readSddl(probe, env, runWithoutShell))}`);
    }
  } catch (err) {
    lines.push(`probe failed: ${String(err)}`);
  } finally {
    for (const probe of made) rmSync(probe, { recursive: true, force: true });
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

/**
 * Fake whoami, PowerShell (readSddl) and icacls (exit code `icacls`, or per call: `icaclsStatus(n)`
 * for the n-th icacls, 0-based). readSddl answers `sddl` for the token file and `stagingSddl`
 * for a staging folder (both owner-only by default; null: PowerShell fails). `onIcacls` and
 * `onGetAcl` run first, to play another account acting at that moment. `sid` is the account
 * whoami reports; `aliasSid` what PowerShell resolves an SDDL alias to (null: it fails).
 */
function fakeWindows(
  options: {
    whoami?: boolean;
    admin?: boolean;
    sid?: string;
    aliasSid?: string | null;
    sddl?: string | null;
    stagingSddl?: string | null;
    icacls?: number;
    icaclsStatus?: (n: number) => number;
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
        : { status: 0, stdout: whoamiOutput(options.admin, options.sid) };
    }
    if (command === powershellPath(WIN_ENV) && extraEnv?.['POLDER_SID_ALIAS'] !== undefined) {
      const resolved = options.aliasSid === undefined ? OTHER_SID : options.aliasSid;
      return resolved === null ? { status: 1 } : { status: 0, stdout: `${resolved}\r\n` };
    }
    if (command === powershellPath(WIN_ENV)) {
      const target = extraEnv?.['POLDER_ACL_PATH'] ?? '';
      options.onGetAcl?.(target);
      const chosen = isStaging(target) ? options.stagingSddl : options.sddl;
      const sddl = chosen === undefined ? OWNER_ONLY_SDDL : chosen;
      return sddl === null ? { status: 1, stdout: '' } : { status: 0, stdout: `${sddl}\r\n` };
    }
    const path = args[0] ?? '';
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

const icaclsCalls = (fake: FakeWindows): (readonly string[])[] =>
  fake.calls.filter((c) => c.command === icaclsPath(WIN_ENV)).map((c) => c.args);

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
      env: {},
      databasePath: db,
      warn: (message) => warnings.push(message),
    });
    expectGenerated(first.source, warnings, [dir, join(dir, 'state')]);
    expect(first.path).toBe(join(dir, 'state', ADMIN_TOKEN_FILE));
    expect(readFileSync(first.path!, 'utf-8').trim()).toBe(first.value);

    const second = loadOrCreateAdminToken({ env: {}, databasePath: db });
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
    const load = (fake: FakeWindows, folder: string, warn = jest.fn()) =>
      loadOrCreateAdminToken({
        env: { ...WIN_ENV, POLDER_DATA_DIR: folder },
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
      expect(fake.calls.filter((c) => c.command === icacls)).toHaveLength(3);
      const calls = icaclsCalls(fake);
      expect(calls[0]).toEqual([folder, '/inheritance:r', '/grant:r', `*${USER_SID}:(OI)(CI)F`]);
      // A new staging folder in the data folder, made private while it is still empty: no one
      // else can have opened a file in it.
      const staging = calls[1]?.[0] ?? '';
      expect(dirname(staging)).toBe(folder);
      expect(staging).toMatch(/\.admin-token\.[0-9a-f]{16}\.staging$/);
      expect(calls[1]?.slice(1)).toEqual(['/inheritance:r', '/grant:r', `*${USER_SID}:(OI)(CI)F`]);
      expect(fake.seenAtIcacls[1]).toEqual([]);
      // The temporary file lives inside it and is made private before the token is written.
      expect(calls[2]).toEqual([
        join(staging, ADMIN_TOKEN_FILE),
        '/inheritance:r',
        '/grant:r',
        `*${USER_SID}:F`,
      ]);
      expect(fake.seenAtIcacls[2]).toBe('');
      // Linked into place; the temporary file and the staging folder are gone.
      expect(readdirSync(folder)).toEqual([ADMIN_TOKEN_FILE]);
    });

    it('writes no token file without a SID: the token stays in memory', () => {
      const fake = fakeWindows({ whoami: false });
      const warn = jest.fn();
      const folder = join(dir, 'no-sid');
      const token = load(fake, folder, warn);
      expect(token.source).toBe('memory');
      // Only the new data folder, by name; no staging folder, no file by name.
      expect(icaclsCalls(fake).map((args) => args[3])).toEqual(['EXAMPLE\\alex:(OI)(CI)F']);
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

      it('a folder owned by another account: the token stays in memory', () => {
        const folder = join(dir, 'data');
        mkdirSync(folder);
        const warn = jest.fn();
        const fake = fakeWindows({
          onIcacls: swapOnce((staging) => mkdirSync(staging)),
          stagingSddl: `O:${OTHER_SID}G:DUD:PAI(A;OICI;FA;;;${USER_SID})(A;OICI;FA;;;${OTHER_SID})`,
        });
        const token = load(fake, folder, warn);
        expect(token.source).toBe('memory');
        expect(readdirSync(folder)).not.toContain(ADMIN_TOKEN_FILE);
        expect(warn).toHaveBeenCalledWith(expect.stringMatching(/^SECURITY: .*not private/));
      });

      it('a staging folder whose permissions cannot be read: the token stays in memory', () => {
        const warn = jest.fn();
        const token = load(fakeWindows({ stagingSddl: null }), dir, warn);
        expect(token.source).toBe('memory');
        expect(readdirSync(dir)).toEqual([]);
        expect(warn).toHaveBeenCalledWith(expect.stringMatching(/^SECURITY: .*staging folder/));
      });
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
        // Right after readSddl approved the file, another account puts its own in place.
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

    it('reads an owner-only file as is, the path passed in the environment', () => {
      const value = generateAdminToken();
      writeFileSync(join(dir, ADMIN_TOKEN_FILE), `${value}\n`);
      const fake = fakeWindows();
      const token = load(fake, dir);
      expect(token).toEqual({ value, source: 'file', path: join(dir, ADMIN_TOKEN_FILE) });
      expect(icaclsCalls(fake)).toEqual([]);
      const ps = fake.calls.find((c) => c.command === powershellPath(WIN_ENV));
      expect(ps?.extraEnv).toEqual({ POLDER_ACL_PATH: join(dir, ADMIN_TOKEN_FILE) });
      expect(ps?.args.join(' ')).not.toContain(dir);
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
      expect(icaclsCalls(fake).map((args) => args[3])).toEqual([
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
      ['PowerShell fails or is blocked', { sddl: null }],
      ['whoami fails', { whoami: false }],
      ['the SDDL does not parse', { sddl: 'garbage' }],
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

    it('reads an access list without a cmdlet, the path in the environment', () => {
      // A cmdlet (Get-Acl) is loaded through PSModulePath, which PowerShell 7 points at its own
      // modules for every program it starts: Windows PowerShell then cannot load it.
      const fake = fakeWindows();
      const path = join(dir, 'a folder');
      expect(readSddl(path, WIN_ENV, fake.run)).toBe(OWNER_ONLY_SDDL);
      const [call] = fake.calls;
      expect(call?.command).toBe(powershellPath(WIN_ENV));
      expect(call?.extraEnv).toEqual({ POLDER_ACL_PATH: path });
      const command = call?.args.at(-1) ?? '';
      expect(command).not.toContain(path);
      expect(command).not.toMatch(/\b(?:Get|Set|Import|New)-[A-Z]/);
      expect(command).toContain('GetSecurityDescriptorSddlForm');
    });

    it('asks Windows which account LA is only for a built-in account (RID 500 or 501)', () => {
      const fake = fakeWindows();
      windowsUser(WIN_ENV, fake.run);
      expect(fake.calls.map((c) => c.command)).toEqual([whoamiPath(WIN_ENV)]);
    });

    it.each([
      ['LA is this account', BUILTIN_ADMIN_SID, ['LA']],
      ["LA is another account (a domain's Administrator runs here)", OTHER_SID, []],
      ['PowerShell fails or is blocked', null, []],
    ])('knows the built-in Administrator by its alias: %s', (_label, aliasSid, aliases) => {
      const fake = fakeWindows({ sid: BUILTIN_ADMIN_SID, admin: true, aliasSid });
      expect(windowsUser(WIN_ENV, fake.run)).toEqual({
        sid: BUILTIN_ADMIN_SID,
        admin: true,
        aliases,
      });
      // The alias travels in the environment, never in the command text.
      const resolve = fake.calls.find((c) => c.extraEnv?.['POLDER_SID_ALIAS'] !== undefined);
      expect(resolve?.command).toBe(powershellPath(WIN_ENV));
      expect(resolve?.extraEnv).toEqual({ POLDER_SID_ALIAS: 'LA' });
      expect(resolve?.args.join(' ')).not.toContain("'LA'");
    });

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

    it('keeps the token file of the built-in Administrator, whose entries read as LA', () => {
      const asLa = 'O:LAG:DUD:PAI(A;OICI;FA;;;LA)';
      const fake = fakeWindows({
        sid: BUILTIN_ADMIN_SID,
        admin: true,
        aliasSid: BUILTIN_ADMIN_SID,
        sddl: asLa,
        stagingSddl: asLa,
      });
      const warn = jest.fn();
      const folder = join(dir, 'builtin-admin');
      const first = load(fake, folder, warn);
      expect(first.source).toBe('generated');
      expect(readFileSync(first.path!, 'utf-8').trim()).toBe(first.value);
      expect(load(fake, folder, warn)).toEqual({ ...first, source: 'file' });
      expect(warn).not.toHaveBeenCalledWith(expect.stringMatching(/^SECURITY/));
    });

    it('keeps the token in memory when LA cannot be resolved for the built-in Administrator', () => {
      const asLa = 'O:LAG:DUD:PAI(A;OICI;FA;;;LA)';
      const fake = fakeWindows({
        sid: BUILTIN_ADMIN_SID,
        admin: true,
        aliasSid: null,
        sddl: asLa,
        stagingSddl: asLa,
      });
      const warn = jest.fn();
      expect(load(fake, join(dir, 'unresolved'), warn).source).toBe('memory');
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

    windowsIt(
      'on this host: a token file that inherited a broader list is replaced, owner-only',
      () => {
        // A file under the temp folder inherits SYSTEM and Administrators entries.
        const path = join(dir, ADMIN_TOKEN_FILE);
        const old = generateAdminToken();
        writeFileSync(path, `${old}\n`);
        const warnings: string[] = [];
        const token = loadOrCreateAdminToken({
          env: { ...process.env, POLDER_DATA_DIR: dir, POLDER_ADMIN_TOKEN: '' },
          databasePath: db,
          warn: (message) => warnings.push(message),
        });
        expectGenerated(token.source, warnings, [dir, path]);
        expect(token.value).not.toBe(old);
        expect(readFileSync(path, 'utf-8').trim()).toBe(token.value);
        const user = windowsUser(process.env, runWithoutShell);
        expectOwnerOnly(readSddl(path, process.env, runWithoutShell), user);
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
        expectOwnerOnly(readSddl(token.path!, process.env, runWithoutShell), user);
        expect(readdirSync(folder)).toEqual([ADMIN_TOKEN_FILE]);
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
