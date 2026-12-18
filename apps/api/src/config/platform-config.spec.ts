/**
 * The platform-file lookup and `${VAR}` resolution, pinned to the rules of the Python SDK
 * (polder_sdk.platform_config, polder_sdk.profile.project_root, polder_sdk.env): the gateway
 * and the platform services must always read the same file the same way.
 *
 * Every test works in its own temporary directory tree and passes env and cwd explicitly.
 */

import { mkdirSync, mkdtempSync, realpathSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

import {
  BUNDLE_MARKER,
  PlatformConfigError,
  UnresolvedEnvVarError,
  isBundleRoot,
  platformConfigPath,
  projectRoot,
  readPlatformFile,
  resolveEnvRefs,
  resolveProjectRoot,
} from './platform-config';

describe('platform config lookup', () => {
  let base: string;

  /** base/repo/apps/api: the working directory of a gateway started with pnpm --filter. */
  let repo: string;
  let cwd: string;

  beforeEach(() => {
    base = realpathSync.native(mkdtempSync(join(tmpdir(), 'polder-config-')));
    repo = join(base, 'repo');
    cwd = join(repo, 'apps', 'api');
    mkdirSync(cwd, { recursive: true });
  });
  afterEach(() => rmSync(base, { recursive: true, force: true }));

  function file(path: string, text = 'api: {}\n'): string {
    mkdirSync(join(path, '..'), { recursive: true });
    writeFileSync(path, text);
    return path;
  }

  describe('projectRoot()', () => {
    it('uses POLDER_ROOT when set, even without markers', () => {
      const elsewhere = join(base, 'elsewhere');
      expect(projectRoot({ env: { POLDER_ROOT: elsewhere }, cwd })).toBe(elsewhere);
    });

    it('resolves a relative POLDER_ROOT against the working directory', () => {
      expect(projectRoot({ env: { POLDER_ROOT: '../..' }, cwd })).toBe(repo);
    });

    it.each([
      ['polder.yaml', (r: string) => file(join(r, 'polder.yaml'))],
      ['polder.example.yaml', (r: string) => file(join(r, 'polder.example.yaml'))],
      ['a profiles/ directory', (r: string) => mkdirSync(join(r, 'profiles'))],
    ])('finds the nearest ancestor with %s', (_label, mark) => {
      mark(repo);
      expect(projectRoot({ env: {}, cwd })).toBe(repo);
    });

    it('prefers the nearest marker over one further up', () => {
      file(join(repo, 'polder.example.yaml'));
      file(join(cwd, 'polder.yaml'));
      expect(projectRoot({ env: {}, cwd })).toBe(cwd);
    });

    it('does not count a directory named like a marker file', () => {
      mkdirSync(join(repo, 'polder.yaml'));
      file(join(base, 'polder.example.yaml'));
      expect(projectRoot({ env: {}, cwd })).toBe(base);
    });

    it('falls back to the working directory without any marker', () => {
      expect(projectRoot({ env: {}, cwd })).toBe(cwd);
    });
  });

  describe('resolveProjectRoot()', () => {
    it('says the root came from POLDER_ROOT', () => {
      const elsewhere = join(base, 'elsewhere');
      expect(resolveProjectRoot({ env: { POLDER_ROOT: elsewhere }, cwd })).toEqual({
        root: elsewhere,
        origin: 'env',
      });
    });

    it('says the root came from a marker', () => {
      mkdirSync(join(repo, 'profiles'));
      expect(resolveProjectRoot({ env: {}, cwd })).toEqual({ root: repo, origin: 'marker' });
    });

    it('says the root is only the working directory without any marker', () => {
      expect(resolveProjectRoot({ env: {}, cwd })).toEqual({ root: cwd, origin: 'cwd' });
    });

    it('treats a blank POLDER_ROOT as unset', () => {
      expect(resolveProjectRoot({ env: { POLDER_ROOT: '  ' }, cwd }).origin).toBe('cwd');
    });
  });

  describe('isBundleRoot()', () => {
    it('is true for a root with a bundle.json file', () => {
      expect(BUNDLE_MARKER).toBe('bundle.json');
      file(join(repo, BUNDLE_MARKER), '{}');
      expect(isBundleRoot(repo)).toBe(true);
    });

    it('is false without the marker, for a directory of that name, and for a missing root', () => {
      expect(isBundleRoot(repo)).toBe(false);
      mkdirSync(join(repo, BUNDLE_MARKER));
      expect(isBundleRoot(repo)).toBe(false);
      expect(isBundleRoot(join(base, 'missing'))).toBe(false);
    });
  });

  describe('platformConfigPath()', () => {
    it('1. POLDER_CONFIG wins over the files in the project root', () => {
      file(join(repo, 'polder.yaml'));
      const own = file(join(base, 'own', 'gateway.yaml'));
      expect(platformConfigPath({ env: { POLDER_CONFIG: own }, cwd })).toBe(own);
    });

    it('resolves a relative POLDER_CONFIG against the working directory', () => {
      const own = file(join(cwd, 'local.yaml'));
      expect(platformConfigPath({ env: { POLDER_CONFIG: 'local.yaml' }, cwd })).toBe(own);
    });

    it('fails when POLDER_CONFIG points to a missing file', () => {
      file(join(repo, 'polder.yaml'));
      expect(() =>
        platformConfigPath({ env: { POLDER_CONFIG: join(base, 'missing.yaml') }, cwd }),
      ).toThrow(
        new PlatformConfigError(
          `POLDER_CONFIG points to a missing file: ${join(base, 'missing.yaml')}`,
        ),
      );
    });

    it('ignores a blank POLDER_CONFIG', () => {
      const config = file(join(repo, 'polder.yaml'));
      expect(platformConfigPath({ env: { POLDER_CONFIG: '  ' }, cwd })).toBe(config);
    });

    it('2+3. polder.yaml in the project root, preferred over the example', () => {
      file(join(repo, 'polder.example.yaml'));
      const config = file(join(repo, 'polder.yaml'));
      const warn = jest.fn();
      expect(platformConfigPath({ env: {}, cwd, warn })).toBe(config);
      expect(warn).not.toHaveBeenCalled();
    });

    it('2. the project root comes from POLDER_ROOT when set', () => {
      file(join(repo, 'polder.yaml'));
      const other = file(join(base, 'other', 'polder.yaml'));
      expect(platformConfigPath({ env: { POLDER_ROOT: join(base, 'other') }, cwd })).toBe(other);
    });

    it('4. polder.example.yaml with a warning, once per file', () => {
      const example = file(join(repo, 'polder.example.yaml'));
      const warn = jest.fn();
      expect(platformConfigPath({ env: {}, cwd, warn })).toBe(example);
      expect(platformConfigPath({ env: {}, cwd, warn })).toBe(example);
      expect(warn).toHaveBeenCalledTimes(1);
      expect(warn).toHaveBeenCalledWith(`no polder.yaml in ${repo}; using polder.example.yaml`);
    });

    it('returns null when there is no file at all', () => {
      expect(platformConfigPath({ env: {}, cwd })).toBeNull();
    });
  });

  describe('readPlatformFile()', () => {
    it('returns the top-level mapping; an empty file is an empty mapping', () => {
      expect(readPlatformFile(file(join(base, 'a.yaml'), 'api:\n  port: 3000\n'))).toEqual({
        api: { port: 3000 },
      });
      expect(readPlatformFile(file(join(base, 'b.yaml'), ''))).toEqual({});
      expect(
        readPlatformFile(file(join(base, 'b2.yaml'), '\uFEFF\n  \r\n# only a comment\n')),
      ).toEqual({});
      expect(readPlatformFile(file(join(base, 'b3.yaml'), '---\n'))).toEqual({});
    });

    it('refuses a file with more than 100 aliases', () => {
      const many = 'a: &a 1\nlist:\n' + '  - *a\n'.repeat(101);
      expect(() => readPlatformFile(file(join(base, 'aliases.yaml'), many))).toThrow(
        /is not valid YAML/,
      );
      const some = 'a: &a 1\nlist:\n' + '  - *a\n'.repeat(100);
      expect(readPlatformFile(file(join(base, 'aliases-ok.yaml'), some))['list']).toHaveLength(100);
    });

    it('reads merge keys like PyYAML, and keeps timestamps as strings', () => {
      const text =
        'defaults: &d\n  timeoutMs: 5000\n  topK: 8\nagent:\n  <<: *d\n  topK: 4\n' +
        'when: 2026-10-01T06:00:00+02:00\n';
      expect(readPlatformFile(file(join(base, 'm.yaml'), text))).toEqual({
        defaults: { timeoutMs: 5000, topK: 8 },
        agent: { timeoutMs: 5000, topK: 4 },
        when: '2026-10-01T06:00:00+02:00',
      });
    });

    it('rejects invalid YAML and a non-mapping top level', () => {
      expect(() => readPlatformFile(file(join(base, 'c.yaml'), 'api: [unclosed\n'))).toThrow(
        /is not valid YAML/,
      );
      expect(() => readPlatformFile(file(join(base, 'd.yaml'), '- a\n- b\n'))).toThrow(
        /must contain a mapping at the top level/,
      );
    });
  });
});

describe('resolveEnvRefs()', () => {
  const env = { HOST: 'sso.example.test', EMPTY: '' };

  it('resolves required references and defaults, recursively', () => {
    expect(
      resolveEnvRefs(
        {
          issuer: 'https://${HOST}/realms/polder',
          list: ['${HOST}', '${UNSET:-fallback}'],
          blank: '${EMPTY:-used-when-empty}',
          nothing: '${UNSET:-}',
        },
        env,
      ),
    ).toEqual({
      issuer: 'https://sso.example.test/realms/polder',
      list: ['sso.example.test', 'fallback'],
      blank: 'used-when-empty',
      nothing: '',
    });
  });

  it('keeps non-string leaves and the $${ escape', () => {
    expect(resolveEnvRefs({ port: 3000, on: true, none: null, text: 'a $${HOST} b' }, env)).toEqual(
      {
        port: 3000,
        on: true,
        none: null,
        text: 'a ${HOST} b',
      },
    );
  });

  it('reports every missing variable with its location at once', () => {
    let error: unknown;
    try {
      resolveEnvRefs(
        { keycloak: { issuer: '${SSO_URL}' }, origins: ['${ORIGIN}'] },
        env,
        'identity',
      );
    } catch (err) {
      error = err;
    }
    expect(error).toBeInstanceOf(UnresolvedEnvVarError);
    expect((error as UnresolvedEnvVarError).missing).toEqual([
      { name: 'SSO_URL', path: 'identity.keycloak.issuer' },
      { name: 'ORIGIN', path: 'identity.origins[0]' },
    ]);
    expect((error as Error).message).toBe(
      'Unset environment variable(s): SSO_URL (at identity.keycloak.issuer), ORIGIN (at identity.origins[0])',
    );
  });

  it('treats an empty variable without a default as missing', () => {
    expect(() => resolveEnvRefs('${EMPTY}', env)).toThrow(/EMPTY \(at <root>\)/);
  });

  it('keeps a __proto__ key as a plain key instead of changing the prototype of the copy', () => {
    const parsed = JSON.parse('{"api": {"__proto__": {"admin": true}, "port": 3000}}') as unknown;
    const api = (resolveEnvRefs(parsed, env) as { api: Record<string, unknown> }).api;
    expect(Object.getPrototypeOf(api)).toBe(Object.prototype);
    expect(api['admin']).toBeUndefined();
    expect(Object.keys(api)).toEqual(['__proto__', 'port']);
  });

  it('refuses a tree that expands beyond the node limit (aliases of aliases)', () => {
    // One shared array referenced ten times per level: 10^6 nodes after five levels.
    let level: unknown = ['x'];
    for (let i = 0; i < 6; i++) level = Array.from({ length: 10 }, () => level);
    expect(() => resolveEnvRefs({ root: level }, env)).toThrow(/too large to resolve/);
  });
});
