/**
 * The database's folder is created private to the current user: mode 0700 on POSIX, and on
 * Windows an owner-only access list (icacls by SID, run by absolute path without a shell) on a
 * folder the gateway creates. An existing folder is never changed, only checked: a warning when
 * others may read it.
 */

import { chmodSync, mkdirSync, mkdtempSync, rmSync, statSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { Logger } from '@nestjs/common';

import { type RunProgram, icaclsPath, powershellPath, whoamiPath } from '../admin/admin-token';

import { ensurePrivateDataDir } from './persistence.module';

const posixIt = process.platform !== 'win32' ? it : it.skip;

const USER_SID = 'S-1-5-21-1000000001-1000000002-1000000003-1001';
const WIN_ENV = { SystemRoot: 'D:\\WinRoot', USERNAME: 'alex', USERDOMAIN: 'EXAMPLE' }; // hygiene: allow

/** Fake whoami, icacls (exit `icaclsStatus`) and PowerShell's access list (`sddl`; null: fails). */
function fakeRun(
  icaclsStatus = 0,
  sddl: string | null = `O:${USER_SID}D:PAI(A;OICI;FA;;;${USER_SID})`,
): { run: RunProgram; calls: [string, readonly string[]][] } {
  const calls: [string, readonly string[]][] = [];
  const run: RunProgram = (command, args) => {
    calls.push([command, args]);
    if (command === whoamiPath(WIN_ENV)) {
      return { status: 0, stdout: `"EXAMPLE\\alex","${USER_SID}"\r\n` };
    }
    if (command === powershellPath(WIN_ENV)) {
      return sddl === null ? { status: 1 } : { status: 0, stdout: `${sddl}\r\n` };
    }
    return { status: icaclsStatus };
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
          dir,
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
    const existing = (sddl: string | null) => {
      const dir = join(root, 'data');
      mkdirSync(dir);
      const fake = fakeRun(0, sddl);
      ensurePrivateDataDir(dir, 'win32', WIN_ENV, fake.run);
      // Checked, never changed.
      expect(fake.calls.filter(([command]) => command === icaclsPath(WIN_ENV))).toEqual([]);
    };

    it('owner-only: no warning', () => {
      existing(`O:${USER_SID}D:PAI(A;OICI;FA;;;${USER_SID})`);
      expect(warn).not.toHaveBeenCalled();
    });

    it('the default per-user list (SYSTEM, Administrators, the user): no warning', () => {
      existing(`O:${USER_SID}D:AI(A;OICIID;FA;;;SY)(A;OICIID;FA;;;BA)(A;OICIID;FA;;;${USER_SID})`);
      expect(warn).not.toHaveBeenCalled();
    });

    it('readable by other accounts: a warning', () => {
      existing(`O:${USER_SID}D:AI(A;OICIID;0x1301bf;;;AU)(A;OICIID;FA;;;${USER_SID})`);
      expect(warn).toHaveBeenCalledWith(expect.stringContaining('can be read by other accounts'));
    });

    it('permissions that cannot be read: a warning', () => {
      existing(null);
      expect(warn).toHaveBeenCalledWith(expect.stringContaining('could not read the permissions'));
    });
  });
});
