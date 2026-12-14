/**
 * Agent discovery (ADR 0025): the manifest rules of parseAgentManifest() and the folder rules
 * of discoverAgentManifests(). Every discovery test builds its own installation in a temporary
 * directory; the shipped manifests under agents/ are read as fixtures only.
 */

import { mkdirSync, mkdtempSync, realpathSync, rmSync, symlinkSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

import { AGENT_CAPABILITIES, AGENT_ID_PATTERN, AGENT_SOURCES } from '@polder-ai/shared-types';

import {
  AgentManifestError,
  BUILTIN_AGENT_IDS,
  discoverAgentManifests,
  KNOWN_AGENT_CAPABILITIES,
  MANIFEST_ID_PATTERN,
  MAX_MANIFEST_BYTES,
  parseAgentManifest,
} from './agent-manifests';
import { shippedManifestText as shipped } from './agent-manifests.test-utils';

/** A minimal valid manifest for `id`; `lines` replace fields, and `<omit>` leaves one out. */
function manifestText(id: string, lines: Record<string, string> = {}): string {
  const fields: Record<string, string> = {
    id,
    display_name: 'Example agent',
    version: '0.1.0',
    contract: '"1.0"',
    capabilities: '[search, media]',
    port: '7100',
    ...lines,
  };
  return Object.entries(fields)
    .filter(([, value]) => value !== '<omit>')
    .map(([key, value]) => `${key}: ${value}`)
    .join('\n');
}

describe('local constants', () => {
  it('BUILTIN_AGENT_IDS equals AGENT_SOURCES of the shared types, in order', () => {
    expect([...BUILTIN_AGENT_IDS]).toEqual([...AGENT_SOURCES]);
  });

  it('KNOWN_AGENT_CAPABILITIES equals AGENT_CAPABILITIES of the shared types', () => {
    expect([...KNOWN_AGENT_CAPABILITIES]).toEqual([...AGENT_CAPABILITIES]);
  });
});

describe('parseAgentManifest()', () => {
  it.each(BUILTIN_AGENT_IDS)('reads the shipped %s manifest', (id) => {
    const manifest = parseAgentManifest(shipped(id), id);
    expect(manifest).toMatchObject({ id, contract: '1.0', defaultEnabled: true });
    expect(manifest.capabilities).toContain('search');
    expect(manifest.capabilities).toContain('media');
  });

  it('keeps the fields the gateway uses and ignores unknown ones', () => {
    const text = manifestText('wiki', { future_field: '{nested: true}', default_enabled: 'true' });
    expect(parseAgentManifest(text, 'wiki')).toEqual({
      id: 'wiki',
      displayName: 'Example agent',
      version: '0.1.0',
      contract: '1.0',
      capabilities: ['search', 'media'],
      port: 7100,
      defaultEnabled: true,
    });
  });

  it('defaults default_enabled to false', () => {
    expect(parseAgentManifest(manifestText('wiki'), 'wiki').defaultEnabled).toBe(false);
  });

  it('accepts a contract minor this gateway does not know', () => {
    expect(parseAgentManifest(manifestText('wiki', { contract: '"1.7"' }), 'wiki').contract).toBe(
      '1.7',
    );
  });

  it('drops capabilities it does not know and duplicates', () => {
    const text = manifestText('wiki', { capabilities: '[search, teleport, ask, search]' });
    expect(parseAgentManifest(text, 'wiki').capabilities).toEqual(['search', 'ask']);
  });

  it('reads auth with a Polder token variable', () => {
    const text = manifestText('wiki', {
      auth: '{token_env: POLDER_WIKI_TOKEN, paths: [/projects]}',
    });
    expect(parseAgentManifest(text, 'wiki').auth).toEqual({
      tokenEnv: 'POLDER_WIKI_TOKEN',
      paths: ['/projects'],
    });
  });

  it.each<[string, Record<string, string>, string, RegExp]>([
    ['an id other than the directory name', {}, 'other', /id must equal the directory name/],
    ['an id with capitals', { id: 'Wiki' }, 'Wiki', /id must match/],
    ['an id with an underscore', { id: 'my_wiki' }, 'my_wiki', /id must match/],
    ['a missing id', { id: '<omit>' }, 'wiki', /id must be a non-empty string/],
    ['a missing display_name', { display_name: '<omit>' }, 'wiki', /display_name/],
    ['a missing version', { version: '<omit>' }, 'wiki', /version/],
    ['an unquoted contract', { contract: '1.0' }, 'wiki', /contract must be a quoted/],
    ['a contract without a minor', { contract: '"1"' }, 'wiki', /contract must be a quoted/],
    ['contract major 2', { contract: '"2.0"' }, 'wiki', /contract major 2 is not supported/],
    ['contract major 0', { contract: '"0.9"' }, 'wiki', /contract major 0 is not supported/],
    ['no search capability', { capabilities: '[ask, media]' }, 'wiki', /must include search/],
    ['capabilities not a list', { capabilities: 'search' }, 'wiki', /list of strings/],
    ['port 0', { port: '0' }, 'wiki', /port must be an integer between 1 and 65535/],
    ['port 65536', { port: '65536' }, 'wiki', /port must be/],
    ['a fractional port', { port: '80.5' }, 'wiki', /port must be/],
    ['a quoted port', { port: '"7100"' }, 'wiki', /port must be/],
    ['a missing port', { port: '<omit>' }, 'wiki', /port must be/],
    ['a quoted default_enabled', { default_enabled: '"yes"' }, 'wiki', /default_enabled/],
    [
      'a token variable outside the Polder namespace',
      { auth: '{token_env: AWS_SECRET_ACCESS_KEY}' },
      'wiki',
      /auth\.token_env must match/,
    ],
    [
      'a Polder variable that is not a token',
      { auth: '{token_env: POLDER_DATA_DIR}' },
      'wiki',
      /auth\.token_env must match/,
    ],
    ['auth not a mapping', { auth: 'POLDER_WIKI_TOKEN' }, 'wiki', /auth must be a mapping/],
    ['a relative auth path', { auth: '{paths: [projects]}' }, 'wiki', /auth\.paths/],
  ])('refuses %s', (_label, lines, dirName, error) => {
    expect(() => parseAgentManifest(manifestText('wiki', lines), dirName)).toThrow(error);
  });

  it('refuses a file that is not a mapping, or empty', () => {
    expect(() => parseAgentManifest('- id: wiki\n', 'wiki')).toThrow(/mapping at the top level/);
    expect(() => parseAgentManifest('# nothing\n\n', 'wiki')).toThrow(/is empty/);
  });

  it('reports invalid YAML by position, without quoting the text', () => {
    const secret = 'sentinel-do-not-log';
    const text = `id: wiki\ndisplay_name: [${secret}\n`;
    let error: unknown;
    try {
      parseAgentManifest(text, 'wiki');
    } catch (err) {
      error = err;
    }
    expect(error).toBeInstanceOf(AgentManifestError);
    expect((error as Error).message).toMatch(/^is not valid YAML \(line \d+, column \d+\)$/);
    expect((error as Error).message).not.toContain(secret);
  });

  it('never quotes a field value in its errors', () => {
    const secret = 'sentinel-do-not-log';
    for (const lines of <Record<string, string>[]>[
      { id: secret },
      { contract: `"${secret}"` },
      { auth: `{token_env: ${secret}}` },
      { port: secret },
    ]) {
      expect(() => parseAgentManifest(manifestText('wiki', lines), 'wiki')).toThrow(
        expect.objectContaining({ message: expect.not.stringContaining(secret) }),
      );
    }
  });

  it('uses the agent id pattern of the shared types', () => {
    expect(MANIFEST_ID_PATTERN.source).toBe(AGENT_ID_PATTERN.source);
  });
});

describe('discoverAgentManifests()', () => {
  let base: string;
  let root: string;
  let log: { warn: jest.Mock; error: jest.Mock };

  beforeEach(() => {
    base = realpathSync.native(mkdtempSync(join(tmpdir(), 'polder-discovery-')));
    root = join(base, 'install');
    mkdirSync(join(root, 'agents'), { recursive: true });
    log = { warn: jest.fn(), error: jest.fn() };
  });
  afterEach(() => rmSync(base, { recursive: true, force: true }));

  function agent(name: string, text: string): string {
    mkdirSync(join(root, 'agents', name), { recursive: true });
    const path = join(root, 'agents', name, 'agent.yaml');
    writeFileSync(path, text);
    return path;
  }

  function discover(options: { origin?: 'env' | 'marker' | 'cwd'; dataDir?: string | null } = {}) {
    return discoverAgentManifests(root, {
      origin: options.origin ?? 'marker',
      dataDir: options.dataDir ?? null,
      log,
    });
  }

  const ids = (found: ReturnType<typeof discover>): string[] => found.manifests.map((m) => m.id);

  it('finds the built-in agents in built-in order and logs nothing', () => {
    for (const id of ['filesystem', 'confluence', 'jira']) agent(id, shipped(id));
    expect(ids(discover())).toEqual(['confluence', 'jira', 'filesystem']);
    expect(ids(discover({ origin: 'env' }))).toEqual(['confluence', 'jira', 'filesystem']);
    expect(log.warn).not.toHaveBeenCalled();
    expect(log.error).not.toHaveBeenCalled();
  });

  it('skips discovery with a warning when the root is only the working directory', () => {
    agent('jira', shipped('jira'));
    expect(ids(discover({ origin: 'cwd' }))).toEqual([]);
    expect(log.warn).toHaveBeenCalledTimes(1);
    expect(log.warn.mock.calls[0][0]).toMatch(/^agent discovery skipped: /);
  });

  it('warns when the root has no agents folder', () => {
    rmSync(join(root, 'agents'), { recursive: true });
    expect(ids(discover())).toEqual([]);
    expect(log.warn).toHaveBeenCalledWith(expect.stringContaining('no agents folder'));
  });

  it('skips discovery when the agents folder lies inside the data directory', () => {
    agent('jira', shipped('jira'));
    expect(ids(discover({ dataDir: root }))).toEqual([]);
    expect(ids(discover({ dataDir: join(root, 'agents') }))).toEqual([]);
    expect(log.error).toHaveBeenCalledTimes(2);
    expect(log.error.mock.calls[0][0]).toMatch(/inside the data directory/);
  });

  it('reads an agents folder next to the data directory', () => {
    agent('jira', shipped('jira'));
    mkdirSync(join(base, 'data'));
    expect(ids(discover({ dataDir: join(base, 'data') }))).toEqual(['jira']);
    // A sibling whose name starts like the data directory is not inside it.
    expect(ids(discover({ dataDir: join(base, 'inst') }))).toEqual(['jira']);
  });

  it('skips one bad manifest with one error line naming the file, and keeps the others', () => {
    agent('confluence', shipped('confluence'));
    const bad = agent('jira', manifestText('jira', { contract: '"2.0"' }));
    expect(ids(discover())).toEqual(['confluence']);
    expect(log.error).toHaveBeenCalledTimes(1);
    expect(log.error).toHaveBeenCalledWith(
      `skipping agent manifest ${bad}: contract major 2 is not supported (this gateway speaks 1)`,
    );
  });

  it('logs a manifest of invalid YAML without its content', () => {
    const secret = 'sentinel-do-not-log';
    agent('jira', `id: jira\nport: [${secret}\n`);
    expect(ids(discover())).toEqual([]);
    expect(log.error).toHaveBeenCalledTimes(1);
    expect(log.error.mock.calls[0][0]).not.toContain(secret);
  });

  it('refuses a manifest whose id differs from its folder', () => {
    agent('jira', manifestText('confluence'));
    expect(ids(discover())).toEqual([]);
    expect(log.error.mock.calls[0][0]).toMatch(/id must equal the directory name "jira"/);
  });

  it('refuses a manifest larger than 64 KiB', () => {
    const path = agent('jira', shipped('jira') + `\n# ${'x'.repeat(MAX_MANIFEST_BYTES)}\n`);
    expect(ids(discover())).toEqual([]);
    expect(log.error).toHaveBeenCalledWith(
      `skipping agent manifest ${path}: larger than ${MAX_MANIFEST_BYTES} bytes`,
    );
  });

  it('skips a valid manifest of an agent this gateway does not support yet', () => {
    agent('jira', shipped('jira'));
    const path = agent('wiki', manifestText('wiki', { default_enabled: 'true' }));
    expect(ids(discover())).toEqual(['jira']);
    expect(log.warn).toHaveBeenCalledWith(
      `skipping agent manifest ${path}: agent "wiki" is not supported by this gateway yet`,
    );
    expect(log.error).not.toHaveBeenCalled();
  });

  it('ignores files and folders without a manifest next to the agents', () => {
    writeFileSync(join(root, 'agents', 'README.md'), '# Agents\n');
    mkdirSync(join(root, 'agents', '__pycache__'));
    agent('jira', shipped('jira'));
    expect(ids(discover())).toEqual(['jira']);
    expect(log.warn).not.toHaveBeenCalled();
    expect(log.error).not.toHaveBeenCalled();
  });

  it('refuses a manifest that is a folder', () => {
    mkdirSync(join(root, 'agents', 'jira', 'agent.yaml'), { recursive: true });
    expect(ids(discover())).toEqual([]);
    expect(log.error.mock.calls[0][0]).toMatch(/not a regular file/);
  });

  const posix = process.platform === 'win32' ? it.skip : it;

  posix('skips an agent folder that is a symlink', () => {
    const outside = join(base, 'outside', 'jira');
    mkdirSync(outside, { recursive: true });
    writeFileSync(join(outside, 'agent.yaml'), shipped('jira'));
    symlinkSync(outside, join(root, 'agents', 'jira'), 'dir');
    expect(ids(discover())).toEqual([]);
    expect(log.warn).toHaveBeenCalledWith(expect.stringContaining('a link, not a plain directory'));
  });

  posix('refuses a manifest that is a symlink', () => {
    const outside = join(base, 'outside.yaml');
    writeFileSync(outside, shipped('jira'));
    mkdirSync(join(root, 'agents', 'jira'));
    symlinkSync(outside, join(root, 'agents', 'jira', 'agent.yaml'));
    expect(ids(discover())).toEqual([]);
    expect(log.error.mock.calls[0][0]).toMatch(/not a regular file/);
  });
});
