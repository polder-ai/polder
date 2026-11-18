/**
 * The admin token: POLDER_ADMIN_TOKEN wins, else the file in POLDER_DATA_DIR or next to the
 * threads database, created once with mode 0600 (the mode checks are skipped on Windows, which
 * has no POSIX modes).
 */

import {
  mkdirSync,
  mkdtempSync,
  readFileSync,
  rmSync,
  statSync,
  symlinkSync,
  writeFileSync,
  chmodSync,
} from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

import {
  ADMIN_TOKEN_FILE,
  adminTokenPath,
  generateAdminToken,
  icaclsPath,
  loadOrCreateAdminToken,
} from './admin-token';

const posix = process.platform !== 'win32';
const posixIt = posix ? it : it.skip;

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
    const first = loadOrCreateAdminToken({ env: {}, databasePath: db });
    expect(first.source).toBe('generated');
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

  posixIt('tightens a file readable by others to 0600, with a warning', () => {
    const path = join(dir, ADMIN_TOKEN_FILE);
    writeFileSync(path, `${generateAdminToken()}\n`, { mode: 0o644 });
    chmodSync(path, 0o644);
    const warn = jest.fn();
    loadOrCreateAdminToken({ env: { POLDER_DATA_DIR: dir }, databasePath: db, warn });
    expect(statSync(path).mode & 0o777).toBe(0o600);
    expect(warn).toHaveBeenCalledWith(expect.stringContaining('now 0600'));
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

  it('Windows: limits a new token file and its new folder to the owner with icacls, no shell', () => {
    const calls: [string, readonly string[]][] = [];
    const run = (command: string, args: readonly string[]) => {
      calls.push([command, args]);
      return { status: 0 };
    };
    const folder = join(dir, 'fresh-win');
    const token = loadOrCreateAdminToken({
      env: {
        POLDER_DATA_DIR: folder,
        USERNAME: 'alex',
        USERDOMAIN: 'EXAMPLE',
        SystemRoot: 'D:\\WinRoot', // hygiene: allow
      },
      databasePath: db,
      platform: 'win32',
      run,
    });
    // By absolute path, never `icacls` through PATH or the working directory.
    const icacls = 'D:\\WinRoot\\System32\\icacls.exe'; // hygiene: allow
    expect(calls).toEqual([
      [icacls, [folder, '/inheritance:r', '/grant:r', 'EXAMPLE\\alex:(OI)(CI)F']],
      [icacls, [token.path, '/inheritance:r', '/grant:r', 'EXAMPLE\\alex:F']],
    ]);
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

  it('Windows: a failing icacls is a warning, not a crash', () => {
    const warn = jest.fn();
    const token = loadOrCreateAdminToken({
      env: { POLDER_DATA_DIR: join(dir, 'acl-fails'), USERNAME: 'alex' },
      databasePath: db,
      platform: 'win32',
      run: () => ({ status: 5 }),
      warn,
    });
    expect(token.source).toBe('generated');
    expect(warn).toHaveBeenCalledWith(expect.stringContaining('icacls'));
  });

  it('refuses a file with a short or malformed token, without echoing it', () => {
    mkdirSync(join(dir, 'state'));
    writeFileSync(join(dir, 'state', ADMIN_TOKEN_FILE), 'short secret');
    let message = '';
    try {
      loadOrCreateAdminToken({ env: {}, databasePath: db });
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
