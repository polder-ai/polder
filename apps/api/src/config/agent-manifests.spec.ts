/**
 * Agent discovery (ADR 0025): the manifest rules of parseAgentManifest() and the folder rules
 * of discoverAgentManifests(). Every discovery test builds its own installation in a temporary
 * directory; the shipped manifests under agents/ are read as fixtures only.
 */

import {
  mkdirSync,
  mkdtempSync,
  readFileSync,
  realpathSync,
  rmSync,
  symlinkSync,
  writeFileSync,
} from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

import { load } from 'js-yaml';

import {
  AGENT_CAPABILITIES,
  AGENT_ID_MAX_LENGTH,
  AGENT_ID_PATTERN,
  BUILTIN_AGENT_IDS as SHARED_BUILTIN_AGENT_IDS,
  RESERVED_SOURCE_IDS,
} from '@polder-ai/shared-types';

import {
  AgentManifestError,
  BUILTIN_AGENT_IDS,
  discoverAgentManifests,
  isValidAgentId,
  KNOWN_AGENT_CAPABILITIES,
  LINKED_FOLDER_REASON,
  linkedFolderReason,
  MANIFEST_ID_PATTERN,
  MAX_AGENT_ID_LENGTH,
  MAX_DISPLAY_NAME_LENGTH,
  MAX_MANIFEST_BYTES,
  parseAgentManifest,
  registryOrder,
  RESERVED_AGENT_IDS,
  RESERVED_DISPLAY_NAMES,
  SYNCED_FOLDER_REASON,
} from './agent-manifests';
import { REPO_ROOT, shippedManifestText as shipped } from './agent-manifests.test-utils';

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
  it('BUILTIN_AGENT_IDS equals BUILTIN_AGENT_IDS of the shared types, in order', () => {
    expect([...BUILTIN_AGENT_IDS]).toEqual([...SHARED_BUILTIN_AGENT_IDS]);
  });

  it('RESERVED_AGENT_IDS equals RESERVED_SOURCE_IDS of the shared types', () => {
    expect([...RESERVED_AGENT_IDS]).toEqual([...RESERVED_SOURCE_IDS]);
  });

  it('isValidAgentId accepts any id of the pattern that is not reserved', () => {
    expect(['confluence', 'wiki', 'team-wiki'].every(isValidAgentId)).toBe(true);
    expect(['project', 'prj', 'fatal', 'Wiki', 'my_wiki', '', 7].some(isValidAgentId)).toBe(false);
  });

  it('isValidAgentId rejects manifests, constructor and an id above MAX_AGENT_ID_LENGTH', () => {
    expect(['manifests', 'constructor'].some(isValidAgentId)).toBe(false);
    expect(isValidAgentId('a'.repeat(MAX_AGENT_ID_LENGTH))).toBe(true);
    expect(isValidAgentId('a'.repeat(MAX_AGENT_ID_LENGTH + 1))).toBe(false);
  });

  it('MAX_AGENT_ID_LENGTH equals AGENT_ID_MAX_LENGTH of the shared types', () => {
    expect(MAX_AGENT_ID_LENGTH).toBe(AGENT_ID_MAX_LENGTH);
  });

  it('RESERVED_DISPLAY_NAMES holds every source name the web app ships, in every locale', () => {
    const i18n = join(REPO_ROOT, 'apps', 'web', 'public', 'i18n');
    for (const locale of ['en', 'nl']) {
      const common = JSON.parse(readFileSync(join(i18n, locale, 'common.json'), 'utf-8')) as {
        sources: Record<string, string>;
      };
      for (const name of Object.values(common.sources)) {
        expect(RESERVED_DISPLAY_NAMES).toContain(name);
      }
    }
  });

  it('registryOrder puts the built-in agents first, then the others by id', () => {
    expect(registryOrder(['wiki', 'filesystem', 'archive', 'confluence', 'wiki'])).toEqual([
      'confluence',
      'filesystem',
      'archive',
      'wiki',
    ]);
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

  it('drops the built-in-only capabilities from another agent, with one warning', () => {
    const warn = jest.fn();
    const text = manifestText('wiki', {
      capabilities: '[search, projects, media, uploads, ephemeral, admin]',
    });
    expect(parseAgentManifest(text, 'wiki', warn).capabilities).toEqual(['search', 'media']);
    expect(warn).toHaveBeenCalledTimes(1);
    expect(warn.mock.calls[0][0]).toMatch(
      /^capabilities projects, uploads, ephemeral, admin are for the built-in agents only/,
    );
  });

  it('keeps those capabilities for a built-in agent', () => {
    const warn = jest.fn();
    const manifest = parseAgentManifest(shipped('filesystem'), 'filesystem', warn);
    expect(manifest.capabilities).toEqual(
      expect.arrayContaining(['projects', 'uploads', 'ephemeral', 'admin']),
    );
    expect(manifest.auth?.tokenEnv).toBe('POLDER_FILESYSTEM_PROJECTS_TOKEN');
    expect(warn).not.toHaveBeenCalled();
  });

  it.each(['POLDER_WIKI_TOKEN', 'POLDER_WIKI_API_TOKEN', 'POLDER_WIKI_READ_ONLY_TOKEN'])(
    'reads a token variable in the agent namespace: %s',
    (name) => {
      const text = manifestText('wiki', { auth: `{token_env: ${name}}` });
      expect(parseAgentManifest(text, 'wiki').auth?.tokenEnv).toBe(name);
    },
  );

  it('reads a token variable of a hyphenated id with underscores', () => {
    const text = manifestText('team-wiki', { auth: '{token_env: POLDER_TEAM_WIKI_TOKEN}' });
    expect(parseAgentManifest(text, 'team-wiki').auth?.tokenEnv).toBe('POLDER_TEAM_WIKI_TOKEN');
  });

  it.each<[string, string]>([
    ['wiki', 'POLDER_FILESYSTEM_PROJECTS_TOKEN'],
    ['wiki', 'POLDER_WIKIPEDIA_TOKEN'],
    ['wiki', 'POLDER_ADMIN_TOKEN'],
    ['filesystem-projects', 'POLDER_FILESYSTEM_PROJECTS_TOKEN'],
    ['document-tools', 'POLDER_DOCUMENT_TOOLS_TOKEN'],
    ['control', 'POLDER_CONTROL_TOKEN'],
  ])('refuses for %s a token variable outside its own namespace: %s', (id, name) => {
    const text = manifestText(id, { auth: `{token_env: ${name}}` });
    expect(() => parseAgentManifest(text, id)).toThrow(/auth\.token_env must match \^POLDER_/);
  });

  it('refuses an id above MAX_AGENT_ID_LENGTH, and accepts one of that length', () => {
    const long = 'a'.repeat(MAX_AGENT_ID_LENGTH);
    expect(parseAgentManifest(manifestText(long), long).id).toBe(long);
    const longer = `${long}a`;
    expect(() => parseAgentManifest(manifestText(longer), longer)).toThrow(
      `id must be at most ${MAX_AGENT_ID_LENGTH} characters`,
    );
  });

  it('accepts a display_name of MAX_DISPLAY_NAME_LENGTH characters', () => {
    const name = 'é'.repeat(MAX_DISPLAY_NAME_LENGTH);
    const text = manifestText('wiki', { display_name: JSON.stringify(name) });
    expect(parseAgentManifest(text, 'wiki').displayName).toBe(name);
  });

  it.each<[string, string]>([
    ['too long', 'x'.repeat(MAX_DISPLAY_NAME_LENGTH + 1)],
    ['a control character', 'Team\u0007wiki'],
    ['a newline', 'Team\nwiki'],
    ['a right-to-left override', 'Team \u202ewiki'],
    ['a bidi isolate', 'Team \u2066wiki\u2069'],
    ['a zero-width joiner', 'Jira\u200d'],
    ['a line separator', 'Team\u2028wiki'],
  ])('refuses a display_name with %s', (_label, name) => {
    // As a YAML double-quoted string, every character outside printable ASCII escaped.
    const quoted = [...name]
      .map((c) =>
        /^[\x20-\x7e]$/.test(c) && c !== '"' && c !== '\\'
          ? c
          : `\\u${(c.codePointAt(0) ?? 0).toString(16).padStart(4, '0')}`,
      )
      .join('');
    const text = manifestText('wiki', { display_name: `"${quoted}"` });
    expect(() => parseAgentManifest(text, 'wiki')).toThrow(AgentManifestError);
    expect(() => parseAgentManifest(text, 'wiki')).toThrow(/^display_name must/);
  });

  it.each(['Files', 'jira', ' CONFLUENCE ', 'Bestanden', 'this chat', 'Project'])(
    'refuses another agent named like a built-in source: %j',
    (name) => {
      const text = manifestText('wiki', { display_name: JSON.stringify(name) });
      expect(() => parseAgentManifest(text, 'wiki')).toThrow(
        /display_name must differ from the names of the built-in sources/,
      );
    },
  );

  it('lets a built-in agent keep any display name', () => {
    const text = manifestText('jira', { display_name: 'Jira' });
    expect(parseAgentManifest(text, 'jira').displayName).toBe('Jira');
  });

  it.each<[string, Record<string, string>, string, RegExp]>([
    ['an id other than the directory name', {}, 'other', /id must equal the directory name/],
    ['the reserved id manifests', { id: 'manifests' }, 'manifests', /id "manifests" is reserved/],
    [
      'the reserved id constructor',
      { id: 'constructor' },
      'constructor',
      /id "constructor" is reserved/,
    ],
    ['an id with capitals', { id: 'Wiki' }, 'Wiki', /id must match/],
    ['an id with an underscore', { id: 'my_wiki' }, 'my_wiki', /id must match/],
    ['the reserved id project', { id: 'project' }, 'project', /id "project" is reserved/],
    ['the reserved id prj', { id: 'prj' }, 'prj', /id "prj" is reserved/],
    ['the reserved id fatal', { id: 'fatal' }, 'fatal', /id "fatal" is reserved/],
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

  it('admits a valid manifest of any agent, after the built-in ones and by id (step 4b)', () => {
    agent('wiki', manifestText('wiki', { default_enabled: 'true' }));
    agent('jira', shipped('jira'));
    agent('archive', manifestText('archive', { display_name: 'Archive' }));
    agent('confluence', shipped('confluence'));
    const found = discover();
    expect(ids(found)).toEqual(['confluence', 'jira', 'archive', 'wiki']);
    expect(found.manifests[3]).toMatchObject({
      displayName: 'Example agent',
      defaultEnabled: true,
    });
    expect(log.warn).not.toHaveBeenCalled();
    expect(log.error).not.toHaveBeenCalled();
  });

  it('skips an agent whose display name another agent before it has, ignoring case', () => {
    agent('jira', shipped('jira'));
    agent('archive', manifestText('archive', { display_name: 'Team wiki' }));
    const wiki = agent('wiki', manifestText('wiki', { display_name: 'TEAM WIKI' }));
    const issues = agent('issues', manifestText('issues', { display_name: 'jira issues' }));
    expect(ids(discover())).toEqual(['jira', 'archive']);
    expect(log.error).toHaveBeenCalledTimes(2);
    expect(log.error).toHaveBeenCalledWith(
      `skipping agent manifest ${issues}: display_name must differ from the display name of ` +
        'the jira agent, ignoring case',
    );
    expect(log.error).toHaveBeenCalledWith(
      `skipping agent manifest ${wiki}: display_name must differ from the display name of ` +
        'the archive agent, ignoring case',
    );
  });

  it('warns once with the file when it drops a built-in-only capability', () => {
    const path = agent('wiki', manifestText('wiki', { capabilities: '[search, admin]' }));
    const found = discover();
    expect(found.manifests[0]?.capabilities).toEqual(['search']);
    expect(log.warn).toHaveBeenCalledTimes(1);
    expect(log.warn).toHaveBeenCalledWith(
      expect.stringMatching(/: capabilities admin are for the built-in agents only/),
    );
    expect((log.warn.mock.calls[0][0] as string).startsWith(`agent manifest ${path}: `)).toBe(true);
  });

  it('skips a manifest with a reserved id with one error line', () => {
    agent('jira', shipped('jira'));
    const path = agent('project', manifestText('project'));
    expect(ids(discover())).toEqual(['jira']);
    expect(log.error).toHaveBeenCalledWith(
      expect.stringContaining(`skipping agent manifest ${path}: id "project" is reserved`),
    );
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

  describe('linkedFolderReason', () => {
    const readable = (): string => '../elsewhere';
    const unreadable = (): string => {
      throw Object.assign(new Error('EINVAL'), { code: 'EINVAL' });
    };

    it('calls a link a link outside Windows, without reading it', () => {
      expect(linkedFolderReason('/x/agents/jira', 'linux', unreadable)).toBe(LINKED_FOLDER_REASON);
      expect(linkedFolderReason('/x/agents/jira', 'darwin', unreadable)).toBe(LINKED_FOLDER_REASON);
    });

    it('calls a Windows symlink or junction a link', () => {
      expect(linkedFolderReason('/install/agents/jira', 'win32', readable)).toBe(
        LINKED_FOLDER_REASON,
      );
    });

    it('says to move a folder OneDrive manages out of the synced folder', () => {
      // A cloud files reparse point is no link: readlink fails on it.
      const reason = linkedFolderReason('/install/agents/jira', 'win32', unreadable);
      expect(reason).toBe(SYNCED_FOLDER_REASON);
      expect(reason).toMatch(/OneDrive/);
      expect(reason).toMatch(/Move the Polder folder out of the synced folder/);
    });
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

/**
 * The corpus tools/tests/test_agent_discovery.py runs too (agent_discovery.admit_agents): run-all
 * starts no agent that is not built in unless the gateway admits its manifest. Add a case
 * there, not here.
 */
describe('the admission corpus shared with tools/agent_discovery.py', () => {
  interface AdmissionCase {
    name: string;
    agents: Record<string, string>;
    admitted: string[];
    ports?: Record<string, number>;
  }
  const corpus = load(
    readFileSync(
      join(REPO_ROOT, 'tools', 'tests', 'fixtures', 'agent-manifests', 'cases.yaml'),
      'utf-8',
    ),
  ) as { cases: AdmissionCase[] };

  it('has cases', () => {
    expect(corpus.cases.length).toBeGreaterThan(0);
  });

  it.each(corpus.cases.map((c) => [c.name, c] as const))('%s', (_name, c) => {
    const base = realpathSync.native(mkdtempSync(join(tmpdir(), 'polder-admission-')));
    try {
      const root = join(base, 'install');
      for (const [folder, text] of Object.entries(c.agents)) {
        mkdirSync(join(root, 'agents', folder), { recursive: true });
        writeFileSync(join(root, 'agents', folder, 'agent.yaml'), text);
      }
      const log = { warn: jest.fn(), error: jest.fn() };
      const found = discoverAgentManifests(root, { origin: 'marker', dataDir: null, log });
      expect(found.manifests.map((m) => m.id)).toEqual(c.admitted);
      const skipped = Object.keys(c.agents).length - c.admitted.length;
      expect(log.error).toHaveBeenCalledTimes(skipped);
      for (const [id, port] of Object.entries(c.ports ?? {})) {
        expect(found.manifests.find((m) => m.id === id)?.port).toBe(port);
      }
    } finally {
      rmSync(base, { recursive: true, force: true });
    }
  });
});
