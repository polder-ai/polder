/**
 * The database's folder is created private to the current user: mode 0700 on POSIX, and on
 * Windows an owner-only access list (icacls by SID, run by absolute path without a shell) on a
 * folder the gateway creates. An existing folder is never changed, only checked: a warning when
 * others may read it.
 */

import { chmodSync, mkdirSync, mkdtempSync, rmSync, statSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { basename, join, win32 } from 'node:path';
import { Logger } from '@nestjs/common';

import { type RunProgram, icaclsPath, whoamiPath } from '../admin/admin-token';

/** Test only (#453): Windows PowerShell next to icacls, which no gateway path may start. */
const powershellPath = (env: NodeJS.ProcessEnv): string =>
  win32.join(win32.dirname(icaclsPath(env)), 'WindowsPowerShell', 'v1.0', 'powershell.exe');

import { ensurePrivateDataDir } from './persistence.module';

const posixIt = process.platform !== 'win32' ? it : it.skip;

const USER_SID = 'S-1-5-21-1000000001-1000000002-1000000003-1001';
const WIN_ENV = { SystemRoot: 'D:\\WinRoot', USERNAME: 'alex', USERDOMAIN: 'EXAMPLE' }; // hygiene: allow

/**
 * Fake whoami and icacls: `icacls <path> /save <file>` writes `dacl` to that file as icacls
 * does (UTF-16LE with a byte order mark, the name line first; null: icacls fails), any other
 * icacls exits with `icaclsStatus`. PowerShell exits 1: the data folder check never needs it.
 */
function fakeRun(
  icaclsStatus = 0,
  dacl: string | null = `D:PAI(A;OICI;FA;;;${USER_SID})`,
): { run: RunProgram; calls: [string, readonly string[]][] } {
  const calls: [string, readonly string[]][] = [];
  const run: RunProgram = (command, args) => {
    calls.push([command, args]);
    if (command === whoamiPath(WIN_ENV)) {
      return { status: 0, stdout: `"EXAMPLE\\alex","${USER_SID}"\r\n` };
    }
    if (command === icaclsPath(WIN_ENV) && args[1] === '/save') {
      if (dacl === null) return { status: 5 };
      const text = `${basename(args[0] ?? '')}\r\n${dacl}\r\n`;
      writeFileSync(
        args[2] ?? '',
        Buffer.concat([Buffer.from([0xff, 0xfe]), Buffer.from(text, 'utf16le')]),
      );
      return { status: 0 };
    }
    if (command === icaclsPath(WIN_ENV)) return { status: icaclsStatus };
    return { status: 1 };
  };
  return { run, calls };
}

describe('ensurePrivateDataDir', () => {
  let root: string;
  let warn: jest.SpyInstance;

  beforeEach(() => {
    root = mkdtempSync(join(tmpdir(), 'polder-persistence-'));
    warn = jest.spyOn(Logger.prototype, 'warn').mockImplementation(() => undefined);
  });
  afterEach(() => {
    jest.restoreAllMocks();
    rmSync(root, { recursive: true, force: true });
  });

  posixIt('creates the folder with mode 0700', () => {
    const dir = join(root, 'data');
    ensurePrivateDataDir(dir, 'linux');
    expect(statSync(dir).mode & 0o777).toBe(0o700);
    expect(warn).not.toHaveBeenCalled();
  });

  posixIt('warns about an existing folder others can read, and leaves its mode', () => {
    const dir = join(root, 'data');
    mkdirSync(dir);
    chmodSync(dir, 0o755);
    ensurePrivateDataDir(dir, 'linux');
    expect(statSync(dir).mode & 0o777).toBe(0o755);
    expect(warn).toHaveBeenCalledWith(expect.stringContaining('chmod 700'));
  });

  it('Windows: limits a new folder to the user SID, inherited by its files', () => {
    const { run, calls } = fakeRun();
    const dir = join(root, 'data');
    ensurePrivateDataDir(dir, 'win32', WIN_ENV, run);
    expect(statSync(dir).isDirectory()).toBe(true);
    expect(calls).toEqual([
      [whoamiPath(WIN_ENV), ['/user', '/groups', '/fo', 'csv', '/nh']],
      [
        icaclsPath(WIN_ENV),
        [
          win32.resolve(dir),
          '/inheritance:r',
          '/remove:g',
          '*S-1-5-18',
          '*S-1-5-32-544',
          '*S-1-3-4',
          '/grant:r',
          `*${USER_SID}:(OI)(CI)F`,
        ],
      ],
    ]);
  });

  it('Windows: a failing icacls is a warning, not a crash', () => {
    const { run } = fakeRun(5);
    ensurePrivateDataDir(join(root, 'data'), 'win32', WIN_ENV, run);
    expect(warn).toHaveBeenCalledWith(expect.stringContaining('icacls'));
  });

  describe('Windows: an existing folder', () => {
    const existing = (dacl: string | null) => {
      const dir = join(root, 'data');
      mkdirSync(dir);
      const fake = fakeRun(0, dacl);
      ensurePrivateDataDir(dir, 'win32', WIN_ENV, fake.run);
      // Read with whoami and `icacls /save` only (no PowerShell, #453); checked, never changed.
      expect(fake.calls.map(([command, args]) => [command, args.slice(0, 2)])).toEqual([
        [whoamiPath(WIN_ENV), ['/user', '/groups']],
        [icaclsPath(WIN_ENV), [win32.resolve(dir), '/save']],
      ]);
      expect(fake.calls.map(([command]) => command)).not.toContain(powershellPath(WIN_ENV));
      // The data folder may be a junction the user made on purpose: read what it points to (no /L).
      expect(fake.calls[1]?.[1]).toEqual([
        win32.resolve(dir),
        '/save',
        fake.calls[1]?.[1][2],
        '/q',
      ]);
    };

    it('owner-only: no warning', () => {
      existing(`D:PAI(A;OICI;FA;;;${USER_SID})`);
      expect(warn).not.toHaveBeenCalled();
    });

    it('the default per-user list (SYSTEM, BA, CREATOR OWNER, the user): no warning', () => {
      existing(
        `D:AI(A;OICIID;FA;;;SY)(A;OICIID;FA;;;BA)(A;OICIIOID;GA;;;CO)(A;OICIID;FA;;;${USER_SID})`,
      );
      expect(warn).not.toHaveBeenCalled();
    });

    it('readable by other accounts: a warning', () => {
      existing(`D:AI(A;OICIID;0x1301bf;;;AU)(A;OICIID;FA;;;${USER_SID})`);
      expect(warn).toHaveBeenCalledWith(expect.stringContaining('can be read by other accounts'));
    });

    it.each([
      ['icacls fails', null],
      ['icacls prints no DACL', 'garbage'],
    ])('permissions that cannot be read (%s): a warning that names icacls', (_label, dacl) => {
      existing(dacl);
      expect(warn).toHaveBeenCalledWith(
        expect.stringContaining('could not read the permissions of data folder'),
      );
      expect(warn).toHaveBeenCalledWith(expect.stringContaining('icacls failed'));
    });
  });
});
