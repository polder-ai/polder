/**
 * The per-user data directory, pinned to the rules of the Python SDK (`polder_sdk.paths`):
 * checkout mode resolves exactly as before, and `POLDER_DATA_DIR` moves the gateway's database
 * and log file and puts `<data>/config/polder.yaml` first in the lookup.
 *
 * Every test works in its own temporary directory tree, with a space and non-ASCII characters
 * in the data directory, and passes env and cwd explicitly; none touches the home directory.
 */

import { mkdirSync, mkdtempSync, readFileSync, realpathSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';

import { loadConfig, validate } from './configuration';
import {
  ENV_DATA_DIR,
  absoluteDirValue,
  brandingDir,
  dataDir,
  dataPlatformConfigFile,
  dbDir,
  logsDir,
  relocate,
} from './data-dir';
import { platformConfigPath } from './platform-config';

const quiet = (): void => undefined;

/** The cases polder_sdk.paths must agree on (packages/sdk/tests/test_paths.py reads them too). */
interface PathCases {
  dirValues: { value: string; posix: 'ok' | 'error'; win32: 'ok' | 'error' }[];
  relocate: { value: string; folder: string; result: string[] | null }[];
}
const CASES = JSON.parse(
  readFileSync(
    join(__dirname, '..', '..', '..', '..', 'packages', 'sdk', 'tests', 'path_cases.json'),
    'utf-8',
  ),
) as PathCases;
const MINIMAL = 'identity: {allowAnonymousIdentity: true}\n';

describe('data-dir', () => {
  let base: string;
  let repo: string;
  let data: string;

  beforeEach(() => {
    base = realpathSync.native(mkdtempSync(join(tmpdir(), 'polder-data-dir-')));
    repo = join(base, 'repo');
    data = join(base, 'Zoë Müller', 'App Data', 'Polder');
    mkdirSync(repo, { recursive: true });
  });
  afterEach(() => rmSync(base, { recursive: true, force: true }));

  function file(path: string, text = MINIMAL): string {
    mkdirSync(join(path, '..'), { recursive: true });
    writeFileSync(path, text);
    return path;
  }

  describe('dataDir()', () => {
    it.each([{}, { [ENV_DATA_DIR]: '' }, { [ENV_DATA_DIR]: '   ' }])(
      'is null in checkout mode (%j)',
      (env) => {
        expect(dataDir(env)).toBeNull();
        expect(dataPlatformConfigFile(env)).toBeNull();
        expect(dbDir(dataDir(env))).toBeNull();
        expect(logsDir(dataDir(env), 'api')).toBeNull();
      },
    );

    it('names the layout under an absolute directory', () => {
      const env = { [ENV_DATA_DIR]: data };
      expect(dataDir(env)).toBe(data);
      expect(dataPlatformConfigFile(env)).toBe(join(data, 'config', 'polder.yaml'));
      expect(dbDir(data)).toBe(join(data, 'db'));
      expect(logsDir(data, 'api')).toBe(join(data, 'logs', 'api'));
    });

    it('refuses a relative directory', () => {
      expect(() => dataDir({ [ENV_DATA_DIR]: 'relative/polder' })).toThrow(/absolute/);
    });
  });

  describe('brandingDir()', () => {
    it('is <root>/data/branding in checkout mode', () => {
      expect(brandingDir(dataDir({}), repo)).toBe(join(repo, 'data', 'branding'));
    });

    it('is <data>/branding with POLDER_DATA_DIR, as polder_sdk.paths.branding_dir', () => {
      expect(brandingDir(dataDir({ [ENV_DATA_DIR]: data }), repo)).toBe(join(data, 'branding'));
    });
  });

  describe('the cases shared with polder_sdk.paths', () => {
    const platforms: ['posix' | 'win32', NodeJS.Platform][] = [
      ['posix', 'linux'],
      ['win32', 'win32'],
    ];
    for (const [key, platform] of platforms) {
      it.each(CASES.dirValues)(`judges $value under ${key} rules`, (c) => {
        const check = (): string => absoluteDirValue(c.value, 'X', platform);
        if (c[key] === 'ok') {
          expect(check).not.toThrow();
        } else {
          expect(check).toThrow(/absolute/);
        }
      });
    }

    it.each(CASES.relocate)('relocates $value in data mode', (c) => {
      const target = join(data, 'index', 'filesystem');
      const run = (): string => relocate(c.value, repo, target, c.folder);
      if (c.result === null) {
        expect(run).toThrow(/use an absolute path for a location outside the data directory/);
      } else {
        expect(run()).toBe(join(target, ...c.result));
      }
    });

    it('still lets a checkout climb out, as before', () => {
      expect(relocate('data/../../../x', repo, null, 'data')).toBe(resolve(repo, '../../x'));
    });
  });

  describe('relocate()', () => {
    it.each(['data/threads.db', 'data', 'other/x.db', './data/x', '../up/x.db'])(
      'resolves %s against the root in checkout mode, as before',
      (path) => {
        expect(relocate(path, repo, null, 'data')).toBe(resolve(repo, path));
      },
    );

    it.each([
      ['data/threads.db', ['threads.db']],
      ['data', []],
      ['./data/api.log', ['api.log']],
      ['custom/threads.db', ['custom', 'threads.db']],
    ])('puts %s under the target in data mode', (path, rest) => {
      const target = join(data, 'db');
      expect(relocate(path, repo, target, 'data')).toBe(join(target, ...rest));
    });

    it.each([':memory:', '/srv/polder/threads.db'])('never moves %s', (path) => {
      expect(relocate(path, repo, join(data, 'db'), 'data')).toBe(path);
    });
  });

  describe('platformConfigPath()', () => {
    it('looks in <data>/config before the project root, after POLDER_CONFIG', () => {
      file(join(repo, 'polder.yaml'));
      const env = { POLDER_ROOT: repo, [ENV_DATA_DIR]: data };

      // Nothing in the data directory yet: the project root as before.
      expect(platformConfigPath({ env, cwd: repo })).toBe(join(repo, 'polder.yaml'));

      const inData = file(join(data, 'config', 'polder.yaml'));
      expect(platformConfigPath({ env, cwd: repo })).toBe(inData);

      const explicit = file(join(base, 'explicit.yaml'));
      expect(platformConfigPath({ env: { ...env, POLDER_CONFIG: explicit }, cwd: repo })).toBe(
        explicit,
      );
    });

    it('falls back to the repository example in data mode', () => {
      file(join(repo, 'polder.example.yaml'));
      const env = { POLDER_ROOT: repo, [ENV_DATA_DIR]: data };
      expect(platformConfigPath({ env, cwd: repo, warn: quiet })).toBe(
        join(repo, 'polder.example.yaml'),
      );
    });
  });

  describe('the gateway config', () => {
    it('keeps the database and the log file in the checkout without the variable', () => {
      file(join(repo, 'polder.yaml'));
      const cfg = loadConfig({ env: { POLDER_ROOT: repo }, cwd: repo, warn: quiet });
      expect(cfg.threads.databasePath).toBe(join(repo, 'data', 'threads.db'));
      expect(cfg.observability.logRotation.file).toBe(join(repo, 'data', 'api.log'));
    });

    it('moves the database to <data>/db and the log file to <data>/logs/api', () => {
      file(join(data, 'config', 'polder.yaml'));
      const cfg = loadConfig({
        env: { POLDER_ROOT: repo, [ENV_DATA_DIR]: data },
        cwd: repo,
        warn: quiet,
      });
      expect(cfg.configPath).toBe(join(data, 'config', 'polder.yaml'));
      expect(cfg.threads.databasePath).toBe(join(data, 'db', 'threads.db'));
      expect(cfg.observability.logRotation.file).toBe(join(data, 'logs', 'api', 'api.log'));
      // Inputs the installation ships stay at the project root.
      expect(cfg.api.webRoot).toBe(join(repo, 'apps', 'web', 'dist', 'web', 'browser'));
    });

    it('never moves an absolute database path', () => {
      const absolute = join(base, 'elsewhere', 'threads.db');
      const cfg = validate(
        { identity: { allowAnonymousIdentity: true }, threads: { databasePath: absolute } },
        'dev',
        repo,
        null,
        data,
      );
      expect(cfg.threads.databasePath).toBe(absolute);
    });

    it('stops the boot on a relative POLDER_DATA_DIR', () => {
      file(join(repo, 'polder.yaml'));
      expect(() =>
        loadConfig({ env: { POLDER_ROOT: repo, [ENV_DATA_DIR]: 'rel' }, cwd: repo, warn: quiet }),
      ).toThrow(/absolute/);
    });
  });
});
