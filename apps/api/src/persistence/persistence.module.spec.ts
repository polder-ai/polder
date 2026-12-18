/**
 * The database's folder is created private to the current user: mode 0700 on POSIX, and on
 * Windows private from the moment it exists, created by Polder's own Python (`polder_sdk.winacl
 * mkdir`, by absolute path, without a shell). When that cannot be done the database is not
 * opened, unless persistence.allowUnlimitedDataFolder says otherwise. An existing folder is never
 * changed, only checked (`polder_sdk.winacl folder`): a SECURITY warning when another account
 * owns it or a link in its place, or when others may read it. On Windows the gateway starts that
 * Python and no other program (#453).
 */

import { chmodSync, existsSync, mkdirSync, mkdtempSync, rmSync, statSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, win32 } from 'node:path';
import { Logger } from '@nestjs/common';

import { PYTHON_ENV, type RunProgram, WINACL_EXISTS } from '../admin/admin-token';

import {
  ALLOW_UNLIMITED_DATA_FOLDER,
  ALLOW_UNLIMITED_DATA_FOLDER_ENV,
  ensurePrivateDataDir,
} from './persistence.module';

const posixIt = process.platform !== 'win32' ? it : it.skip;

const USER_SID = 'S-1-5-21-1000000001-1000000002-1000000003-1001';
const OTHER_SID = 'S-1-5-21-1000000001-1000000002-1000000003-1002';
/** A stand-in for the installation's Python: the fake runner answers for this path. */
const FAKE_PYTHON = 'D:\\Polder\\runtime\\python\\python.exe'; // hygiene: allow
const WIN_ENV = { SystemRoot: 'D:\\WinRoot', [PYTHON_ENV]: FAKE_PYTHON }; // hygiene: allow

/** The host path of `win32.resolve(dir)` (on POSIX `\tmp\x` for `/tmp/x`). */
const hostPath = (path: string): string =>
  process.platform === 'win32' ? path : path.replace(/\\/g, '/');

/**
 * A fake POLDER_PYTHON. `mkdir` creates the folder on the real disk (as the real module does,
 * private) and prints its answer, or exits 3 when the path exists; `folder` prints what
 * polder_sdk.winacl prints, with `owner`, `linkOwner` and `grantsOthers` (decided by SID in the
 * real module: anyone but the user, SYSTEM, Administrators and CREATOR OWNER). `status` other
 * than 0 makes both fail with a diagnosis on stderr (creating nothing), and `stdout` replaces
 * the answer. Starting any other program fails the spec (#453).
 */
function fakeRun(
  options: {
    grantsOthers?: boolean;
    owner?: string;
    linkOwner?: string | null;
    status?: number;
    stdout?: string;
  } = {},
): {
  run: RunProgram;
  calls: [string, readonly string[], NodeJS.ProcessEnv | undefined][];
} {
  const calls: [string, readonly string[], NodeJS.ProcessEnv | undefined][] = [];
  const run: RunProgram = (command, args, runOptions) => {
    calls.push([command, args, runOptions?.env]);
    if (command !== FAKE_PYTHON) throw new Error(`the gateway started ${command} (#453)`);
    const [, , , verb, path = ''] = args;
    if (options.status !== undefined && options.status !== 0) {
      return {
        status: options.status,
        stdout: '',
        stderr: `winacl ${verb}: step open (win32 error 5)`,
      };
    }
    const answer: Record<string, unknown> = {
      owner: options.owner ?? USER_SID,
      dacl: `D:PAI(A;OICI;FA;;;${USER_SID})`,
      grants_others: options.grantsOthers ?? false,
      sid: USER_SID,
      admin: false,
    };
    if (verb === 'mkdir') {
      if (existsSync(hostPath(path))) return { status: WINACL_EXISTS, stdout: '' };
      if (options.stdout === undefined) mkdirSync(hostPath(path), { recursive: true });
    } else {
      answer['link_owner'] = options.linkOwner ?? null;
    }
    return { status: 0, stdout: options.stdout ?? `${JSON.stringify(answer)}\r\n` };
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

  it("Windows: creates a new folder private with one run of Polder's Python", () => {
    const { run, calls } = fakeRun();
    const dir = join(root, 'data');
    ensurePrivateDataDir(dir, 'win32', WIN_ENV, run);
    expect(statSync(dir).isDirectory()).toBe(true);
    // By absolute path, with SystemRoot as its only variable; nothing else is started.
    expect(calls).toEqual([
      [
        FAKE_PYTHON,
        ['-I', '-m', 'polder_sdk.winacl', 'mkdir', win32.resolve(dir)],
        { SystemRoot: 'D:\\WinRoot' }, // hygiene: allow
      ],
    ]);
    expect(warn).not.toHaveBeenCalled();
  });

  describe('Windows: a new folder that cannot be made private', () => {
    const cases: [string, NodeJS.ProcessEnv, Parameters<typeof fakeRun>[0], RegExp][] = [
      [
        'POLDER_PYTHON unset (a development start)',
        { SystemRoot: 'D:\\WinRoot' }, // hygiene: allow
        {},
        /POLDER_PYTHON is not the absolute path/,
      ],
      [
        'POLDER_PYTHON relative',
        { ...WIN_ENV, [PYTHON_ENV]: 'python.exe' },
        {},
        /POLDER_PYTHON is not the absolute path/,
      ],
      ['the Python fails', WIN_ENV, { status: 2 }, /\(win32 error 5\)/],
      [
        'the new folder is not private',
        WIN_ENV,
        {
          stdout: JSON.stringify({
            owner: USER_SID,
            dacl: 'D:AI(A;OICIID;FA;;;WD)',
            grants_others: true,
            sid: USER_SID,
            admin: false,
          }),
        },
        /grants_others":true/,
      ],
    ];

    it.each(cases)('%s: the database is not opened (fail closed)', (_l, env, options, why) => {
      const { run } = fakeRun(options);
      const dir = join(root, 'data');
      expect(() => ensurePrivateDataDir(dir, 'win32', env, run)).toThrow(
        new RegExp(
          `^SECURITY: the threads database is not opened: its new folder .* could not be made ` +
            `private .*POLDER_PYTHON.*${ALLOW_UNLIMITED_DATA_FOLDER}: true ` +
            `\\(${ALLOW_UNLIMITED_DATA_FOLDER_ENV}=true\\)`,
        ),
      );
      // Not made by Node.js either: the next start tries again.
      if (options?.stdout === undefined) expect(existsSync(dir)).toBe(false);
      expect(warn).toHaveBeenCalledWith(
        expect.stringMatching(/^SECURITY: could not create data folder .* private to your account/),
      );
      expect(warn).toHaveBeenCalledWith(expect.stringMatching(why));
    });

    it.each(cases)(
      '%s: with persistence.allowUnlimitedDataFolder, created anyway with a warning',
      (_l, env, options) => {
        const { run } = fakeRun(options);
        const dir = join(root, 'data');
        ensurePrivateDataDir(dir, 'win32', env, run, true);
        expect(statSync(dir).isDirectory()).toBe(true);
        expect(warn).toHaveBeenCalledWith(
          expect.stringMatching(
            /^SECURITY: data folder .* keeps the permissions of the folder above, and the threads database is opened there anyway \(persistence\.allowUnlimitedDataFolder is true\)/,
          ),
        );
      },
    );
  });

  it('Windows: a folder that appears before the Python creates it is checked, not taken', () => {
    const dir = join(root, 'data');
    const fake = fakeRun({ owner: OTHER_SID });
    const run: RunProgram = (command, args, options) => {
      if (args[3] === 'mkdir') mkdirSync(dir); // another account is first
      return fake.run(command, args, options);
    };
    ensurePrivateDataDir(dir, 'win32', WIN_ENV, run);
    expect(fake.calls.map(([, args]) => args[3])).toEqual(['mkdir', 'folder']);
    expect(warn).toHaveBeenCalledWith(
      expect.stringMatching(new RegExp(`^SECURITY: data folder .* belongs to ${OTHER_SID}`)),
    );
  });

  describe('Windows: an existing folder', () => {
    const existing = (options: Parameters<typeof fakeRun>[0]) => {
      const dir = join(root, 'data');
      mkdirSync(dir);
      const fake = fakeRun(options);
      ensurePrivateDataDir(dir, 'win32', WIN_ENV, fake.run);
      // Checked by one run of Polder's Python (`folder`, which follows a junction the user made
      // on purpose to the folder it leads to), never changed; nothing else is started (#453).
      expect(fake.calls.map(([command, args]) => [command, args])).toEqual([
        [FAKE_PYTHON, ['-I', '-m', 'polder_sdk.winacl', 'folder', win32.resolve(dir)]],
      ]);
    };

    it('owner-only, or the default per-user list: no warning', () => {
      existing({ grantsOthers: false });
      expect(warn).not.toHaveBeenCalled();
    });

    it('readable by other accounts: a SECURITY warning', () => {
      existing({ grantsOthers: true });
      expect(warn).toHaveBeenCalledWith(
        expect.stringMatching(/^SECURITY: data folder .* can be read by other accounts/),
      );
    });

    it('owned by another account: a SECURITY warning', () => {
      existing({ owner: OTHER_SID });
      expect(warn).toHaveBeenCalledWith(
        expect.stringMatching(new RegExp(`^SECURITY: data folder .* belongs to ${OTHER_SID}`)),
      );
    });

    it('a junction in its place that another account owns: a SECURITY warning', () => {
      existing({ linkOwner: OTHER_SID });
      expect(warn).toHaveBeenCalledWith(
        expect.stringMatching(/^SECURITY: data folder .* is a link or junction that belongs to /),
      );
    });

    it('an existing folder is never refused, also without POLDER_PYTHON: a warning', () => {
      const dir = join(root, 'data');
      mkdirSync(dir);
      const fake = fakeRun();
      ensurePrivateDataDir(dir, 'win32', { SystemRoot: 'D:\\WinRoot' }, fake.run); // hygiene: allow
      expect(fake.calls).toEqual([]);
      expect(warn).toHaveBeenCalledWith(
        expect.stringMatching(/^SECURITY: could not read the permissions of data folder /),
      );
    });

    it.each([
      ['the Python fails', { status: 2 }],
      ['the Python prints something else', { stdout: 'garbage' }],
      [
        'the Python answers as a token read does',
        {
          stdout: JSON.stringify({
            owner: USER_SID,
            dacl: 'D:P',
            grants_others: false,
            sid: USER_SID,
            admin: false,
            volume: '1',
          }),
        },
      ],
    ])('permissions that cannot be read (%s): a warning', (_label, options) => {
      existing(options);
      expect(warn).toHaveBeenCalledWith(
        expect.stringMatching(/^SECURITY: could not read the permissions of data folder /),
      );
      expect(warn).toHaveBeenCalledWith(expect.stringContaining('polder_sdk.winacl folder'));
    });
  });
});
