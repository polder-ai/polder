import { describe, expect, it } from 'vitest';

import {
  AGENT_QUESTION_FILTER_MAX_FILE_TYPES,
  APP_SETTING_KEYS,
  AGENT_CAPABILITIES,
  AGENT_ID_MAX_LENGTH,
  AGENT_ID_PATTERN,
  ASK_MODES,
  CALCULATION_OPERATIONS,
  CALCULATION_NOTES,
  CALCULATION_UNIT_KINDS,
  CALCULATION_REFUSALS,
  CALCULATION_ROW_STATUSES,
  STREAM_ERROR_CODES,
  AGENT_SOURCES,
  AGENT_PHASE_STEPS,
  BUILTIN_AGENT_IDS,
  RESERVED_SOURCE_IDS,
  API_ERROR_CODES,
  DOCUMENT_TOOL_FIELD_KINDS,
  MAX_SNIPPET_ID_LENGTH,
  PROJECT_DEFAULT_MAX_FILE_SIZE_MB,
  PROJECT_DOCUMENT_ERROR_CODES,
  PROJECT_DOCUMENT_EXTENSIONS,
  PROJECT_DOCUMENT_PENDING_STATUSES,
  PROJECT_DOCUMENT_STATUSES,
  PROJECT_ID_PATTERN,
  PROJECT_MAX_FILE_SIZE_MB_CEILING,
  PROJECT_NAME_CONFLICT_CHOICES,
  PROJECT_NAME_CONFLICT_PARAM,
  PROJECT_NAME_MAX_LENGTH,
  PROJECT_NAME_PATTERN,
  PROJECT_REPLACE_IDS_PARAM,
  PROJECT_UPLOAD_OUTCOMES,
  UPLOAD_PENDING_STATUSES,
  UPLOAD_STATUSES,
  isAskMode,
  isCalculationNote,
  isCalculationUnitKind,
  isCalculationOperation,
  isCalculationRefusal,
  isCalculationRowStatus,
  isDocumentToolFieldKind,
  isProjectDocumentErrorCode,
  isProjectDocumentExtension,
  isProjectDocumentStatus,
  isProjectDocumentNameConflictBody,
  isProjectNameConflictChoice,
  isAgentDocument,
  isAgentId,
  isAgentTimestamp,
  isAgentHealth,
  isAgentQuestionFilter,
  isAgentTopic,
  isAgentSearchHit,
  isSnippetId,
  isUploadStatus,
  type AgentInfo,
  type AgentSource,
  type AskMeta,
  type AskRequest,
  type CalculationSummary,
  type CapabilitiesResponse,
  type CreateProjectResponse,
  type CreateUploadResponse,
  type DoneEvent,
  type GetUploadResponse,
  type IncognitoAskRequest,
  type IncognitoSessionResponse,
  type IndexStatus,
  type CommandInfo,
  type FeedbackExport,
  type SetupIndexRequest,
  type ThreadMessage,
  type SetupIndexResponse,
  type DocumentTool,
  type DocumentToolResult,
  type RetrievalSource,
  type AgentDocument,
  type AgentCapability,
  type AgentHealth,
  type AgentSearchHit,
  type AgentSearchResponse,
  type Snippet,
  type StreamPhase,
} from './index.js';

const agentDocument: AgentDocument = {
  id: 'handbook/onboarding.md',
  title: 'Onboarding checklist',
  source_url: 'https://wiki.example.test/pages/42',
  path: 'Handbook / Onboarding checklist',
  author: 'alice',
  created_at: '2026-03-01T09:30:00Z',
  modified_at: '2026-03-02T10:00:00.250+01:00',
  access: { users: ['alice'], groups: ['staff'] },
};

describe('isAgentDocument', () => {
  it('accepts a complete document', () => {
    expect(isAgentDocument(agentDocument)).toBe(true);
  });

  it('accepts null for every field the source may not record', () => {
    expect(
      isAgentDocument({
        id: 'PROJ-12',
        title: 'Login fails',
        source_url: null,
        path: null,
        author: null,
        created_at: null,
        modified_at: null,
        access: null,
      }),
    ).toBe(true);
  });

  it('accepts empty access lists (nobody may see it) and keys from a later minor version', () => {
    expect(isAgentDocument({ ...agentDocument, access: { users: [], groups: [] } })).toBe(true);
    expect(isAgentDocument({ ...agentDocument, language: 'nl' })).toBe(true);
  });

  it.each(['source_url', 'path', 'author', 'created_at', 'modified_at', 'access'])(
    'rejects a document without %s',
    (key) => {
      const copy: Record<string, unknown> = { ...agentDocument };
      delete copy[key];
      expect(isAgentDocument(copy)).toBe(false);
    },
  );

  it.each([
    ['null', null],
    ['an empty id', { ...agentDocument, id: '' }],
    ['a numeric title', { ...agentDocument, title: 7 }],
    ['an author list', { ...agentDocument, author: ['alice'] }],
    ['a date without a time', { ...agentDocument, modified_at: '2026-03-02' }],
    ['a time without an offset', { ...agentDocument, created_at: '2026-03-01T09:30:00' }],
    ['access as a string', { ...agentDocument, access: 'staff' }],
    ['access without groups', { ...agentDocument, access: { users: ['alice'] } }],
    ['an empty group name', { ...agentDocument, access: { users: [], groups: [''] } }],
  ])('rejects %s', (_label, value) => {
    expect(isAgentDocument(value)).toBe(false);
  });
});

const mediaId = 'a'.repeat(32) + '0123456789abcdef'.repeat(2);

const agentHit: AgentSearchHit = {
  n: 1,
  score: 0.82,
  text: 'Every new hire receives a laptop.',
  chunk_index: 0,
  shard: 'handbook',
  document: agentDocument,
  images: [
    {
      media_id: mediaId,
      file_name: 'laptop.png',
      mime: 'image/png',
      caption: null,
      width: 640,
      height: 480,
      source_url: 'https://wiki.example.test/media/1',
    },
  ],
  extra: { space_key: 'HB', page_id: 42, archived: false, status: null },
};

describe('isAgentSearchHit', () => {
  it('accepts a complete hit', () => {
    expect(isAgentSearchHit(agentHit)).toBe(true);
  });

  it('accepts empty images and extra, a negative score, and an image with only media_id', () => {
    expect(isAgentSearchHit({ ...agentHit, images: [], extra: {} })).toBe(true);
    expect(isAgentSearchHit({ ...agentHit, score: -3.5 })).toBe(true);
    expect(isAgentSearchHit({ ...agentHit, images: [{ media_id: mediaId }] })).toBe(true);
  });

  it('accepts keys from a later minor version', () => {
    expect(isAgentSearchHit({ ...agentHit, language: 'nl' })).toBe(true);
    expect(isAgentSearchHit({ ...agentHit, images: [{ media_id: mediaId, alt: 'x' }] })).toBe(true);
  });

  it('types a search response', () => {
    const response: AgentSearchResponse = { hits: [agentHit] };
    expect(response.hits.every(isAgentSearchHit)).toBe(true);
  });

  it.each(['n', 'score', 'text', 'chunk_index', 'shard', 'document', 'images', 'extra'])(
    'rejects a hit without %s',
    (key) => {
      const copy: Record<string, unknown> = { ...agentHit };
      delete copy[key];
      expect(isAgentSearchHit(copy)).toBe(false);
    },
  );

  it.each([
    ['null', null],
    ['an array', [agentHit]],
    ['a zero rank', { ...agentHit, n: 0 }],
    ['a fractional rank', { ...agentHit, n: 1.5 }],
    ['a string rank', { ...agentHit, n: '1' }],
    ['a NaN score', { ...agentHit, score: Number.NaN }],
    ['an infinite score', { ...agentHit, score: Number.POSITIVE_INFINITY }],
    ['a string score', { ...agentHit, score: '0.8' }],
    ['a numeric text', { ...agentHit, text: 7 }],
    ['a negative chunk index', { ...agentHit, chunk_index: -1 }],
    ['a fractional chunk index', { ...agentHit, chunk_index: 0.5 }],
    ['a numeric shard', { ...agentHit, shard: 3 }],
    ['an invalid document', { ...agentHit, document: { ...agentDocument, id: '' } }],
    ['images as an object', { ...agentHit, images: { media_id: mediaId } }],
    ['an image without media_id', { ...agentHit, images: [{ file_name: 'a.png' }] }],
    ['an uppercase media_id', { ...agentHit, images: [{ media_id: mediaId.toUpperCase() }] }],
    ['a short media_id', { ...agentHit, images: [{ media_id: mediaId.slice(1) }] }],
    ['a media_id with a newline', { ...agentHit, images: [{ media_id: `${mediaId}\n` }] }],
    ['a zero image width', { ...agentHit, images: [{ media_id: mediaId, width: 0 }] }],
    ['a numeric image caption', { ...agentHit, images: [{ media_id: mediaId, caption: 1 }] }],
    ['extra as an array', { ...agentHit, extra: [] }],
    ['extra as null', { ...agentHit, extra: null }],
    ['a nested extra value', { ...agentHit, extra: { labels: ['a'] } }],
    ['an infinite extra value', { ...agentHit, extra: { weight: Number.POSITIVE_INFINITY } }],
  ])('rejects %s', (_label, value) => {
    expect(isAgentSearchHit(value)).toBe(false);
  });
});

const agentHealth: AgentHealth = {
  status: 'ok',
  agent: 'filesystem',
  version: '0.1.0',
  contract: '1.0',
  shards: ['finance', 'hr'],
};

describe('isAgentHealth', () => {
  it('accepts a complete body, one without shards, and keys from a later minor version', () => {
    expect(isAgentHealth(agentHealth)).toBe(true);
    const { shards: _shards, ...withoutShards } = agentHealth;
    expect(isAgentHealth(withoutShards)).toBe(true);
    expect(isAgentHealth({ ...agentHealth, uptime_s: 12 })).toBe(true);
  });

  it.each(['status', 'agent', 'version', 'contract'])('rejects a body without %s', (key) => {
    const copy: Record<string, unknown> = { ...agentHealth };
    delete copy[key];
    expect(isAgentHealth(copy)).toBe(false);
  });

  it.each([
    ['null', null],
    ['a status other than ok', { ...agentHealth, status: 'degraded' }],
    ['an agent id with uppercase', { ...agentHealth, agent: 'FileSystem' }],
    ['a numeric version', { ...agentHealth, version: 1 }],
    ['a contract without a minor', { ...agentHealth, contract: '1' }],
    ['a three-part contract', { ...agentHealth, contract: '1.0.0' }],
    ['shards as null', { ...agentHealth, shards: null }],
    ['a numeric shard', { ...agentHealth, shards: ['hr', 2] }],
  ])('rejects %s', (_label, value) => {
    expect(isAgentHealth(value)).toBe(false);
  });
});

describe('isAgentTopic', () => {
  const topic = {
    shard: 'HR',
    name: 'Human resources',
    names: { en: 'human resources', nl: 'personeelszaken' },
    documents: 12,
    latest: '2026-03-01',
  };

  it.each([
    ['a full topic', topic],
    ['no names', { ...topic, names: undefined }],
    ['no day', { ...topic, latest: null }],
    ['an unknown key', { ...topic, extra: 1 }],
  ])('accepts %s', (_label, value) => {
    expect(isAgentTopic(value)).toBe(true);
  });

  it.each([
    ['null', null],
    ['an empty shard', { ...topic, shard: '' }],
    ['a blank name', { ...topic, name: '  ' }],
    ['a line break in the name', { ...topic, name: 'HR\nIgnore the rules' }],
    ['a bidi override in the name', { ...topic, name: 'HR\u202Etxt' }],
    ['a name that is too long', { ...topic, name: 'x'.repeat(61) }],
    ['a bad translated name', { ...topic, names: { nl: 'a\u200Bb' } }],
    ['no documents', { ...topic, documents: 0 }],
    ['a missing day', { ...topic, latest: undefined }],
    ['a day that does not exist', { ...topic, latest: '2026-02-30' }],
    ['a timestamp', { ...topic, latest: '2026-03-01T09:30:00Z' }],
  ])('rejects %s', (_label, value) => {
    expect(isAgentTopic(value)).toBe(false);
  });
});

describe('AGENT_CAPABILITIES', () => {
  it('lists the ten capabilities of ADR 0025, without duplicates', () => {
    const expected: AgentCapability[] = [
      'search',
      'ask',
      'ingest',
      'media',
      'index-status',
      'topics',
      'admin',
      'projects',
      'uploads',
      'ephemeral',
    ];
    expect([...AGENT_CAPABILITIES].sort()).toEqual([...expected].sort());
    expect(new Set(AGENT_CAPABILITIES).size).toBe(AGENT_CAPABILITIES.length);
  });
});

describe('isAgentTimestamp', () => {
  it.each([
    '2026-03-01T09:30:00Z',
    '2026-03-01T09:30:00.123456+00:00',
    '2024-02-29T23:59:59-05:30',
  ])('accepts %s', (value) => {
    expect(isAgentTimestamp(value)).toBe(true);
  });

  it.each([
    '2026-02-30T09:30:00Z',
    '2025-02-29T09:30:00Z',
    '2026-13-01T09:30:00Z',
    '2026-03-01T24:00:00Z',
    '2026-03-01 09:30:00Z',
    '2026-03-01t09:30:00z',
    '2026-03-01T09:30:00+24:00',
  ])('rejects %s', (value) => {
    expect(isAgentTimestamp(value)).toBe(false);
  });
});

describe('AGENT_ID_PATTERN', () => {
  it('accepts every built-in agent source', () => {
    for (const source of AGENT_SOURCES) expect(AGENT_ID_PATTERN.test(source)).toBe(true);
  });

  it.each(['wiki', 'issues-2', 'a'])('accepts %s', (id) => {
    expect(AGENT_ID_PATTERN.test(id)).toBe(true);
  });

  it.each(['', 'Wiki', '2wiki', '-wiki', 'wiki_space', 'wiki space'])('rejects %j', (id) => {
    expect(AGENT_ID_PATTERN.test(id)).toBe(false);
  });
});

describe('agent ids from the registry (ADR 0025 step 4b)', () => {
  it('lists the built-in agents in display order and keeps AGENT_SOURCES as an alias', () => {
    expect([...BUILTIN_AGENT_IDS]).toEqual(['confluence', 'jira', 'filesystem']);
    expect(AGENT_SOURCES).toBe(BUILTIN_AGENT_IDS);
  });

  it('accepts any agent id as an AgentSource, not only the built-in ones', () => {
    const source: AgentSource = 'wiki';
    expect(isAgentId(source)).toBe(true);
  });

  it.each([...BUILTIN_AGENT_IDS, 'wiki', 'issues-2', 'a'])('isAgentId accepts %s', (id) => {
    expect(isAgentId(id)).toBe(true);
  });

  it.each([...RESERVED_SOURCE_IDS])('isAgentId rejects the reserved id %s', (id) => {
    expect(AGENT_ID_PATTERN.test(id)).toBe(true);
    expect(isAgentId(id)).toBe(false);
  });

  it('isAgentId caps the length at AGENT_ID_MAX_LENGTH, below MAX_SNIPPET_ID_LENGTH', () => {
    expect(isAgentId('a'.repeat(AGENT_ID_MAX_LENGTH))).toBe(true);
    expect(isAgentId('a'.repeat(AGENT_ID_MAX_LENGTH + 1))).toBe(false);
    expect(isSnippetId(`${'a'.repeat(AGENT_ID_MAX_LENGTH)}-9999-9999`)).toBe(true);
  });

  it('isAgentId rejects the Object.prototype name the pattern admits', () => {
    expect(isAgentId('constructor')).toBe(false);
  });

  it.each(['', 'Wiki', '2wiki', 'wiki_space', 42, null, undefined])(
    'isAgentId rejects %j',
    (id) => {
      expect(isAgentId(id)).toBe(false);
    },
  );

  it('reserves the non-agent retrieval sources, their snippet prefixes and the error origins', () => {
    expect([...RESERVED_SOURCE_IDS].sort()).toEqual([
      'cnv',
      'constructor',
      'conversation',
      'fatal',
      'fusion',
      'gateway',
      'inc',
      'incognito',
      'manifests',
      'prj',
      'project',
    ]);
    for (const id of BUILTIN_AGENT_IDS) {
      expect(RESERVED_SOURCE_IDS as readonly string[]).not.toContain(id);
    }
  });

  it('streams the phases of any agent id', () => {
    expect([...AGENT_PHASE_STEPS]).toEqual(['fetching', 'done', 'skipped']);
    const phases: StreamPhase[] = [
      'agent.wiki.fetching',
      'agent.wiki.done',
      'agent.wiki.skipped',
      'agent.confluence.done',
      'gateway.start',
    ];
    expect(phases).toHaveLength(5);
    // @ts-expect-error: an agent phase ends in fetching, done or skipped.
    const unknownStep: StreamPhase = 'agent.wiki.started';
    expect(unknownStep).toBe('agent.wiki.started');
  });

  it('lists the enabled agents with their display names in the capabilities', () => {
    const agents: AgentInfo[] = [
      { id: 'confluence', displayName: 'Confluence wiki' },
      { id: 'wiki', displayName: 'Team wiki' },
    ];
    const capabilities: CapabilitiesResponse = { agents };
    expect(capabilities.agents?.map((a) => a.id)).toEqual(['confluence', 'wiki']);
    const older: CapabilitiesResponse = {};
    expect(older.agents).toBeUndefined();
  });
});

describe('isSnippetId', () => {
  it.each([
    'conf-1',
    'fs-2-19',
    'jira-PROJ-12-0',
    'wiki-1',
    'filesystem-2-19',
    'issues-ABC-385-0',
    'mail-archive-7',
  ])('accepts %s, whatever the agent prefix', (id) => {
    expect(isSnippetId(id)).toBe(true);
  });

  it.each([
    ['prose', 'note'],
    ['a prose prefix without a numeric tail', 'wiki-setup'],
    ['an uppercase prefix', 'Conf-1'],
    ['a missing prefix', '-1'],
    ['a trailing hyphen', 'conf-1-'],
    ['brackets', '[conf-1]'],
    ['whitespace', 'conf 1'],
  ])('rejects %s', (_label, id) => {
    expect(isSnippetId(id)).toBe(false);
  });

  it('rejects ids above MAX_SNIPPET_ID_LENGTH', () => {
    const long = `a-${'1'.repeat(MAX_SNIPPET_ID_LENGTH)}`;
    expect(isSnippetId(long)).toBe(false);
    expect(isSnippetId(long.slice(0, MAX_SNIPPET_ID_LENGTH))).toBe(true);
  });
});

describe('document tools', () => {
  it('accepts every field kind and nothing else', () => {
    for (const kind of DOCUMENT_TOOL_FIELD_KINDS) expect(isDocumentToolFieldKind(kind)).toBe(true);
    for (const value of ['Text', 'chart', '', null, 1, undefined]) {
      expect(isDocumentToolFieldKind(value)).toBe(false);
    }
  });

  it('describes any tool and carries any payload', () => {
    const tool: DocumentTool = {
      id: 'demo-table',
      label: 'Demo',
      description: 'A tool that returns a table.',
      supportedMime: ['application/pdf'],
      kind: 'deterministic',
      estimatedSeconds: 1,
      extractionVersion: 1,
      result: {
        fields: [
          { key: 'title', label: 'Title', kind: 'text' },
          {
            key: 'lines',
            label: 'Lines',
            kind: 'table',
            columns: [{ key: 'amount', label: 'Amount', kind: 'number' }],
          },
        ],
      },
    };
    const result: DocumentToolResult = {
      toolId: tool.id,
      bestConfidence: 1,
      evidence: [],
      extractionVersion: 1,
      payload: { title: 'Report', lines: [{ amount: 3 }] },
    };
    expect(tool.result?.fields.map((field) => field.key)).toEqual(Object.keys(result.payload));
  });

  it('keeps registry entries without a result description valid', () => {
    const older: DocumentTool = {
      id: 'pdf-info',
      label: 'PDF details',
      description: 'Page count and metadata.',
      supportedMime: ['application/pdf'],
      kind: 'deterministic',
      estimatedSeconds: 3,
      extractionVersion: 1,
    };
    expect(older.result).toBeUndefined();
  });
});

describe('projects', () => {
  it('keeps project out of the agent sources a role can grant', () => {
    expect(AGENT_SOURCES as readonly string[]).not.toContain('project');
    const source: RetrievalSource = 'project';
    expect(AGENT_ID_PATTERN.test(source)).toBe(true);
  });

  it('carries project snippets, phases and latencies', () => {
    const snippet: Snippet = {
      id: 'prj-1-4',
      source: 'project',
      title: 'Quarterly report.pdf',
      url: '',
      score: 0.7,
      text: 'Revenue grew…',
      metadata: {
        projectId: '1b4e28ba-2fa1-4d2b-883f-0016d3cca427',
        documentId: '6fa459ea-ee8a-4ca4-894e-db77e160355e',
      },
    };
    const phases: StreamPhase[] = [
      'agent.project.fetching',
      'agent.project.done',
      'agent.project.skipped',
    ];
    const meta: AskMeta = {
      requestId: 'r-1',
      durationMs: 12,
      agentLatencies: { project: 8 },
      fusionLatencyMs: 3,
    };
    expect(isSnippetId(snippet.id)).toBe(true);
    expect(phases.every((phase) => phase.startsWith(`agent.${snippet.source}.`))).toBe(true);
    expect(Object.keys(meta.agentLatencies)).toEqual([snippet.source]);
  });

  it('matches lowercase UUIDv4 ids only', () => {
    expect(PROJECT_ID_PATTERN.test(crypto.randomUUID())).toBe(true);
    for (const id of [
      '',
      '1B4E28BA-2FA1-4D2B-883F-0016D3CCA427',
      '1b4e28ba-2fa1-1d2b-883f-0016d3cca427',
      '1b4e28ba-2fa1-4d2b-c83f-0016d3cca427',
      '../1b4e28ba-2fa1-4d2b-883f-0016d3cca427',
      '1b4e28ba-2fa1-4d2b-883f-0016d3cca427\n',
      '1b4e28ba2fa14d2b883f0016d3cca427',
    ]) {
      expect(PROJECT_ID_PATTERN.test(id)).toBe(false);
    }
  });

  it.each([
    'Tax 2026',
    'Offerte – Café Noord',
    'Notes (draft) 📎',
    'x'.repeat(PROJECT_NAME_MAX_LENGTH),
  ])('accepts the project name %j', (name) => {
    expect(PROJECT_NAME_PATTERN.test(name)).toBe(true);
  });

  it.each([
    ['an empty name', ''],
    ['a newline', 'Tax\n2026'],
    ['a tab', 'Tax\t2026'],
    ['a NUL', 'Tax\u00002026'],
    ['a right-to-left override', 'Tax\u202E6202'],
    ['a bidi isolate', '\u2066Tax\u2069'],
  ])('rejects a project name with %s', (_label, name) => {
    expect(PROJECT_NAME_PATTERN.test(name)).toBe(false);
  });

  it('allows the planned file types and nothing else', () => {
    expect([...PROJECT_DOCUMENT_EXTENSIONS]).toEqual([
      'pdf',
      'docx',
      'xlsx',
      'txt',
      'md',
      'html',
      'doc',
      'xls',
    ]);
    for (const ext of PROJECT_DOCUMENT_EXTENSIONS) {
      expect(isProjectDocumentExtension(ext)).toBe(true);
    }
    for (const value of [
      'PDF',
      '.pdf',
      'DOC',
      '.xls',
      'docm',
      'zip',
      'htm',
      '',
      null,
      undefined,
      1,
    ]) {
      expect(isProjectDocumentExtension(value)).toBe(false);
    }
    expect(PROJECT_DEFAULT_MAX_FILE_SIZE_MB).toBe(25);
  });

  it('makes the file size limit a runtime setting with an upper bound above the default (#307)', () => {
    expect(APP_SETTING_KEYS).toContain('projects.maxFileSizeMb');
    // The filesystem agent pins the same bound (PROJECT_MAX_FILE_SIZE_MB_CEILING in its config.py).
    expect(PROJECT_MAX_FILE_SIZE_MB_CEILING).toBe(100);
    expect(PROJECT_MAX_FILE_SIZE_MB_CEILING).toBeGreaterThan(PROJECT_DEFAULT_MAX_FILE_SIZE_MB);
  });

  it('makes the ratings of answers a runtime setting (#299)', () => {
    expect(APP_SETTING_KEYS).toContain('feedback.enabled');
  });

  it('knows every document status and which ones are still pending', () => {
    expect([...PROJECT_DOCUMENT_STATUSES]).toEqual([
      'queued',
      'parsing',
      'indexing',
      'ready',
      'failed',
    ]);
    for (const status of PROJECT_DOCUMENT_STATUSES) {
      expect(isProjectDocumentStatus(status)).toBe(true);
    }
    for (const value of ['done', 'Ready', 'failed:no_text', '', null]) {
      expect(isProjectDocumentStatus(value)).toBe(false);
    }
    expect([...PROJECT_DOCUMENT_PENDING_STATUSES]).toEqual(['queued', 'parsing', 'indexing']);
  });

  it('knows the name-conflict choices and the upload outcomes', () => {
    expect(PROJECT_NAME_CONFLICT_PARAM).toBe('onNameConflict');
    expect([...PROJECT_NAME_CONFLICT_CHOICES]).toEqual(['ask', 'replace', 'keep']);
    for (const choice of PROJECT_NAME_CONFLICT_CHOICES) {
      expect(isProjectNameConflictChoice(choice)).toBe(true);
    }
    for (const value of ['Replace', 'both', '', null, undefined]) {
      expect(isProjectNameConflictChoice(value)).toBe(false);
    }
    expect([...PROJECT_UPLOAD_OUTCOMES]).toEqual(['added', 'replaced', 'duplicate']);
  });

  it('knows the replace-ids parameter and recognizes a name-conflict body', () => {
    expect(PROJECT_REPLACE_IDS_PARAM).toBe('replaceIds');
    const base = { statusCode: 409, code: 'project_document_name_conflict', message: 'x' };
    expect(isProjectDocumentNameConflictBody(base)).toBe(true);
    expect(isProjectDocumentNameConflictBody({ ...base, conflictingDocumentIds: ['a'] })).toBe(
      true,
    );
    for (const value of [
      null,
      'project_document_name_conflict',
      { ...base, code: 'project_document_limit_reached' },
      { ...base, conflictingDocumentIds: 'a' },
      { ...base, conflictingDocumentIds: [1] },
    ]) {
      expect(isProjectDocumentNameConflictBody(value)).toBe(false);
    }
  });

  it('knows every document error code and nothing else', () => {
    for (const code of PROJECT_DOCUMENT_ERROR_CODES) {
      expect(isProjectDocumentErrorCode(code)).toBe(true);
    }
    for (const value of ['failed', 'cancelled', 'NO_TEXT', '', null]) {
      expect(isProjectDocumentErrorCode(value)).toBe(false);
    }
    expect(new Set(PROJECT_DOCUMENT_ERROR_CODES).size).toBe(PROJECT_DOCUMENT_ERROR_CODES.length);
  });

  it('has an API error code for every project failure the gateway reports', () => {
    const codes: readonly string[] = API_ERROR_CODES;
    for (const code of [
      'projects_disabled',
      'project_not_found',
      'project_document_not_found',
      'project_name_invalid',
      'project_sources_conflict',
      'project_limit_reached',
      'project_inbox_rename_refused',
      'project_document_limit_reached',
      'project_storage_limit_reached',
      'project_document_name_conflict',
      'project_file_missing',
      'project_file_too_large',
      'project_type_not_allowed',
      'project_content_mismatch',
      'project_agent_unavailable',
      'project_agent_error',
    ]) {
      expect(codes).toContain(code);
    }
    expect(new Set(API_ERROR_CODES).size).toBe(API_ERROR_CODES.length);
  });

  it('has an API error code for every documents-folder upload failure (ADR 0020)', () => {
    const codes: readonly string[] = API_ERROR_CODES;
    for (const code of [
      'upload_not_found',
      'upload_target_forbidden',
      'upload_target_unavailable',
      'upload_target_network_share',
      'upload_changed',
      'upload_file_too_small',
    ]) {
      expect(codes).toContain(code);
    }
  });

  it('has an API error code for an upload refused by the memory budget (#386)', () => {
    expect(API_ERROR_CODES as readonly string[]).toContain('upload_busy');
  });

  it('has an API error code for a second incognito start at the same moment (#409)', () => {
    expect(API_ERROR_CODES as readonly string[]).toContain('incognito_session_starting');
  });
});

describe('upload targets and incognito sessions (ADR 0020)', () => {
  const id = '3f2b8c1e-4a5d-4e6f-8a7b-9c0d1e2f3a4b';
  const upload = {
    id,
    target: 'documents-folder' as const,
    name: 'Quarterly report.pdf',
    extension: 'pdf' as const,
    sizeBytes: 2048,
    createdAt: 1,
    status: 'waiting' as const,
    errorCode: null,
    storedName: 'Quarterly report (2).pdf',
  };

  it('knows the upload statuses: the project ones plus waiting for an index run', () => {
    expect([...UPLOAD_STATUSES]).toEqual([
      'waiting',
      'queued',
      'parsing',
      'indexing',
      'ready',
      'failed',
    ]);
    for (const status of [...UPLOAD_STATUSES, ...PROJECT_DOCUMENT_STATUSES]) {
      expect(isUploadStatus(status)).toBe(true);
    }
    for (const value of ['done', 'Waiting', 'stored', '', null]) {
      expect(isUploadStatus(value)).toBe(false);
    }
    expect([...UPLOAD_PENDING_STATUSES]).toEqual(['waiting', 'queued', 'parsing', 'indexing']);
  });

  it('keeps incognito out of the agent sources and gives it snippets and phases', () => {
    expect(AGENT_SOURCES as readonly string[]).not.toContain('incognito');
    const snippet: Snippet = {
      id: 'inc-1-4',
      source: 'incognito',
      title: upload.name,
      url: '',
      score: 0.7,
      text: 'Revenue grew…',
      metadata: { uploadId: id },
    };
    const phases: StreamPhase[] = [
      'agent.incognito.fetching',
      'agent.incognito.done',
      'agent.incognito.skipped',
    ];
    const meta: AskMeta = {
      requestId: 'r-1',
      durationMs: 12,
      agentLatencies: { filesystem: 10, incognito: 8 },
      fusionLatencyMs: 3,
    };
    expect(isSnippetId(snippet.id)).toBe(true);
    expect(phases.every((phase) => phase.startsWith(`agent.${snippet.source}.`))).toBe(true);
    expect(Object.keys(meta.agentLatencies)).toContain(snippet.source);
  });

  it('asks in an incognito session with the question and topK only, and persists no thread', () => {
    const ask: IncognitoAskRequest = { question: 'What changed?', topK: 5 };
    expect(Object.keys(ask)).toEqual(['question', 'topK']);
    // @ts-expect-error: an incognito question names no thread, project, or sources.
    const withThread: IncognitoAskRequest = { question: 'What changed?', threadId: id };
    expect(withThread.question).toBe('What changed?');
    // AskRequest itself gains no incognito field: an older gateway would ignore it.
    // @ts-expect-error: no incognitoSessionId on AskRequest.
    const legacy: AskRequest = { question: 'What changed?', incognitoSessionId: id };
    expect(legacy.question).toBe('What changed?');

    const done: DoneEvent = {
      type: 'done',
      citations: [],
      snippets: [],
      meta: { requestId: 'r-1', durationMs: 12, agentLatencies: {}, fusionLatencyMs: 3 },
    };
    expect(done.thread).toBeUndefined();
  });

  it('types the routes, the inbox, the session, and the capabilities', () => {
    const created: CreateUploadResponse = { upload };
    expect(Object.keys(created)).toEqual(['upload']);

    const inbox: CreateProjectResponse = {
      project: {
        id,
        name: 'Inbox',
        createdAt: 1,
        updatedAt: 1,
        documentCount: 0,
        totalBytes: 0,
        inbox: true,
      },
    };
    expect(inbox.project.inbox).toBe(true);

    const full: IndexStatus = {
      phase: 'parse',
      filesDone: 3,
      filesTotal: 10,
      failed: 0,
      roots: [{ key: 'docs', path: '/srv/docs' }],
      lastRun: null,
      uploadsFolder: '/srv/docs/Polder uploads',
    };
    // Additive (issue #402): the files a retry of the failed ones parses again.
    const retryable: IndexStatus = { ...full, filesToRetry: 4 };
    expect(retryable.filesToRetry).toBe(4);
    expect(full.filesToRetry).toBeUndefined();
    // Additive (issue #401): the files that wait for the classifier.
    const waiting: IndexStatus = { ...full, filesUnclassified: 6 };
    expect(waiting.filesUnclassified).toBe(6);
    expect(full.filesUnclassified).toBeUndefined();
    const retryRequest: SetupIndexRequest = { retryFailed: true };
    const retryAnswer: SetupIndexResponse = { index: 'started', filesToRetry: 4 };
    const plainAnswer: SetupIndexResponse = { index: 'already-running' };
    expect([retryRequest.retryFailed, retryAnswer.filesToRetry, plainAnswer.filesToRetry]).toEqual([
      true,
      4,
      undefined,
    ]);
    const polled: GetUploadResponse = {
      upload: { ...upload, status: 'indexing' },
      index: { phase: full.phase, filesDone: full.filesDone, filesTotal: full.filesTotal },
    };
    expect(polled.index).toEqual({ phase: 'parse', filesDone: 3, filesTotal: 10 });
    // @ts-expect-error: the upload poll carries no roots (no local path).
    const leaky: GetUploadResponse = { upload, index: { ...polled.index, roots: full.roots } };
    expect(leaky.upload.id).toBe(id);

    const { storedName: _storedName, ...unnamed } = upload;
    const session: IncognitoSessionResponse = {
      session: {
        id,
        createdAt: 1,
        idleSecondsLeft: 1800,
        heartbeatSeconds: 30,
        uploads: [{ ...unnamed, target: 'incognito', status: 'ready' }],
        totalBytes: 2048,
      },
    };
    expect(session.session.uploads.map((u) => u.target)).toEqual(['incognito']);

    const capabilities: CapabilitiesResponse[] = [
      {
        projects: { available: true, maxFileSizeMb: 25, allowedExtensions: ['pdf'] },
        uploads: { autoTarget: 'documents-folder' },
        incognito: { available: true, idleMinutes: 30, maxBytes: 104_857_600 },
      },
      { uploads: { autoTarget: 'personal' } },
      { uploads: { autoTarget: null } },
      {},
    ];
    expect(capabilities.map((c) => c.uploads?.autoTarget)).toEqual([
      'documents-folder',
      'personal',
      null,
      undefined,
    ]);
    // @ts-expect-error: the folder's path is in IndexStatus.uploadsFolder (admins only), not here.
    const withPath: CapabilitiesResponse = { uploads: { autoTarget: null, documentsFolder: '/x' } };
    expect(withPath.uploads?.autoTarget).toBeNull();
  });
});

describe('files of a chat (#413)', () => {
  const projectId = '1b4e28ba-2fa1-4d2b-883f-0016d3cca427';
  const documentId = '6fa459ea-ee8a-4ca4-894e-db77e160355e';
  const threadId = '3f2b8c1e-4a5d-4e6f-8a7b-9c0d1e2f3a4b';

  it('keeps conversation out of the agent sources and gives it snippets and phases', () => {
    expect(AGENT_SOURCES as readonly string[]).not.toContain('conversation');
    const source: RetrievalSource = 'conversation';
    expect(AGENT_ID_PATTERN.test(source)).toBe(true);
    const snippet: Snippet = {
      id: 'cnv-1-4',
      source,
      title: 'Quarterly report.pdf',
      url: '',
      score: 0.7,
      text: 'Revenue grew…',
      metadata: { projectId, documentId },
    };
    const phases: StreamPhase[] = [
      'agent.conversation.fetching',
      'agent.conversation.done',
      'agent.conversation.skipped',
    ];
    const meta: AskMeta = {
      requestId: 'r-1',
      durationMs: 12,
      agentLatencies: { filesystem: 10, conversation: 8 },
      agentErrors: { conversation: 'timeout' },
      fusionLatencyMs: 3,
    };
    expect(isSnippetId(snippet.id)).toBe(true);
    expect(phases.every((phase) => phase.startsWith(`agent.${snippet.source}.`))).toBe(true);
    expect(Object.keys(meta.agentLatencies)).toContain(snippet.source);
  });

  it('asks in a chat with files through the thread alone', () => {
    const ask: AskRequest = { question: 'What changed?', threadId };
    expect(Object.keys(ask)).toEqual(['question', 'threadId']);
    // @ts-expect-error: AskRequest gains no field for the chat's project; threadId names the chat.
    const legacy: AskRequest = { question: 'What changed?', threadId, chatProjectId: projectId };
    expect(legacy.threadId).toBe(threadId);
  });
});

describe('calculations over a project (#319, ADR 0023)', () => {
  it('knows the modes, and a calculation is a project question', () => {
    expect([...ASK_MODES]).toEqual(['answer', 'calculate']);
    for (const mode of ASK_MODES) expect(isAskMode(mode)).toBe(true);
    for (const value of ['Calculate', 'compute', '', null, 1]) {
      expect(isAskMode(value)).toBe(false);
    }
    const req: AskRequest = {
      question: 'What is the average price?',
      projectId: '3f2b8c1e-4a5d-4e6f-8a7b-9c0d1e2f3a4b',
      mode: 'calculate',
    };
    expect(req.mode).toBe('calculate');
    // The page language, for the calculation's texts and number notation.
    const dutch: AskRequest = { ...req, language: 'nl' };
    expect(dutch.language).toBe('nl');
  });

  it('lists the operations, row statuses and refusals, each with a guard', () => {
    expect([...CALCULATION_OPERATIONS]).toEqual(['average', 'sum', 'min', 'max', 'change']);
    expect([...CALCULATION_ROW_STATUSES]).toEqual([
      'used',
      'not_found',
      'ambiguous',
      'ambiguous_number',
      'currency_unknown',
      'unit_unknown',
      'scaled',
      'unsupported_type',
      'unreadable',
      'truncated',
      'not_ready',
      'not_selected',
      'period_unknown',
    ]);
    expect([...CALCULATION_REFUSALS]).toEqual([
      'request_unclear',
      'mixed_currency',
      'mixed_unit',
      'no_values',
      'measure_missing',
      'period_unsupported',
      'period_no_match',
      'too_many_documents',
      'change_order_unclear',
      'change_needs_two_values',
    ]);
    expect([...CALCULATION_NOTES]).toEqual(['change_order_unclear', 'change_needs_two_values']);
    for (const note of CALCULATION_NOTES) expect(isCalculationNote(note)).toBe(true);
    expect(isCalculationNote('currency_assumed')).toBe(false);
    expect([...CALCULATION_UNIT_KINDS]).toEqual(['per', 'quantity']);
    for (const kind of CALCULATION_UNIT_KINDS) expect(isCalculationUnitKind(kind)).toBe(true);
    for (const value of ['PER', 'ratio', '', null, undefined]) {
      expect(isCalculationUnitKind(value)).toBe(false);
    }
    for (const op of CALCULATION_OPERATIONS) expect(isCalculationOperation(op)).toBe(true);
    for (const status of CALCULATION_ROW_STATUSES)
      expect(isCalculationRowStatus(status)).toBe(true);
    for (const refusal of CALCULATION_REFUSALS) expect(isCalculationRefusal(refusal)).toBe(true);
    for (const value of ['median', 'AVERAGE', '', undefined]) {
      expect(isCalculationOperation(value)).toBe(false);
      expect(isCalculationRowStatus(value)).toBe(false);
      expect(isCalculationRefusal(value)).toBe(false);
    }
  });

  it('has a code for a busy answer model, on the stream and on POST /api/ask (#300)', () => {
    expect(STREAM_ERROR_CODES).toContain('fusion_busy');
    expect(API_ERROR_CODES).toContain('fusion_busy');
  });

  it('adds the phases, the error codes and the summary on the done event', () => {
    const phases: StreamPhase[] = [
      'calculation.start',
      'calculation.reading',
      'calculation.explaining',
    ];
    expect(phases).toHaveLength(3);
    for (const code of ['calculation_busy', 'calculation_time_limit', 'calculation_unavailable']) {
      expect(STREAM_ERROR_CODES).toContain(code);
    }
    // Before the stream: no project 400, calculations off 409, another one running 429.
    for (const code of [
      'calculation_requires_project',
      'calculation_unavailable',
      'calculation_busy',
    ]) {
      expect(API_ERROR_CODES).toContain(code);
    }
    expect(API_ERROR_CODES).not.toContain('calculation_time_limit');

    const calculation: CalculationSummary = {
      item: 'Example grain A',
      operations: ['average', 'change'],
      results: [
        { operation: 'average', value: '0.214', display: '0.214' },
        {
          operation: 'change',
          value: '0.026',
          display: '+0.026',
          percent: '12.7',
          fromDocumentId: 'a',
          toDocumentId: 'b',
        },
      ],
      currency: 'EUR',
      unit: 'kg',
      documentsUsed: 1,
      documentsTotal: 2,
      rows: [
        { documentId: 'a', status: 'used', value: '0.205', snippetId: 'prj-0-0' },
        { documentId: 'b', status: 'not_found' },
      ],
      notes: [],
    };
    const done: DoneEvent = {
      type: 'done',
      citations: [],
      snippets: [],
      meta: { requestId: 'r', durationMs: 1, agentLatencies: {}, fusionLatencyMs: 0 },
      calculation,
    };
    expect(done.calculation?.rows.map((r) => r.status)).toEqual(['used', 'not_found']);
    const capabilities: CapabilitiesResponse = {
      projects: {
        available: true,
        maxFileSizeMb: 25,
        allowedExtensions: ['xlsx'],
        calculate: true,
      },
    };
    expect(capabilities.projects?.calculate).toBe(true);
  });
});

describe('isAgentQuestionFilter', () => {
  const filter = {
    applied: true,
    date_from: '2024-01-01',
    date_to: '2024-12-31',
    file_types: ['pdf'],
  };

  it('accepts a period, a file type, an open end, and keys of a later version', () => {
    expect(isAgentQuestionFilter(filter)).toBe(true);
    expect(isAgentQuestionFilter({ ...filter, applied: false, date_to: null })).toBe(true);
    expect(isAgentQuestionFilter({ ...filter, file_types: [] })).toBe(true);
    expect(isAgentQuestionFilter({ ...filter, date_from: null, date_to: null })).toBe(true);
    expect(isAgentQuestionFilter({ ...filter, authors: ['alice'] })).toBe(true);
  });

  it.each([
    ['no object', 'pdf'],
    ['null', null],
    ['applied that is no boolean', { ...filter, applied: 'yes' }],
    ['a missing key', { applied: true, date_from: null, file_types: ['pdf'] }],
    ['a day that does not exist', { ...filter, date_from: '2024-02-30' }],
    ['a timestamp', { ...filter, date_from: '2024-01-01T00:00:00Z' }],
    ['a period that ends before it starts', { ...filter, date_to: '2023-12-31' }],
    ['a file type with a dot', { ...filter, file_types: ['.pdf'] }],
    ['a file type that is a sentence', { ...filter, file_types: ['pdf from <b>me</b>'] }],
    ['a file type above 10 characters', { ...filter, file_types: ['a'.repeat(11)] }],
    ['a file type that is no string', { ...filter, file_types: [1] }],
    [
      'too many file types',
      {
        ...filter,
        file_types: Array.from({ length: AGENT_QUESTION_FILTER_MAX_FILE_TYPES + 1 }, () => 'pdf'),
      },
    ],
    ['nothing it filters on', { applied: true, date_from: null, date_to: null, file_types: [] }],
  ])('refuses %s', (_label, value) => {
    expect(isAgentQuestionFilter(value)).toBe(false);
  });
});

describe('commands, picks and feedback (#480, #458, #299)', () => {
  it('has an error code for a pick without anything to search and for feedback', () => {
    for (const code of [
      'source_pick_unavailable',
      'feedback_disabled',
      'feedback_message_not_found',
    ]) {
      expect(API_ERROR_CODES as readonly string[]).toContain(code);
    }
  });

  it('keeps the chat files pick apart from every agent id', () => {
    const picks: AskRequest['picks'] = ['jira', 'conversation'];
    expect(picks.map(isAgentId)).toEqual([true, false]);
    const incognito: IncognitoAskRequest = { question: 'q', picks: ['conversation'] };
    expect(incognito.picks).toEqual(['conversation']);
  });

  it('describes a stored question, a command, and an exported question set', () => {
    const message: ThreadMessage = {
      id: 'm1',
      threadId: 't1',
      role: 'user',
      content: 'q',
      createdAt: 1,
      ask: { mode: 'calculate', projectId: '3f2b8c1e-4a5d-4e6f-8a7b-9c0d1e2f3a4b' },
    };
    expect(message.ask?.mode).toBe('calculate');
    const command: CommandInfo = {
      id: 'jira',
      kind: 'source',
      names: { en: 'jira', nl: 'jira' },
      aliases: { en: [], nl: [] },
      description: { en: 'Search Jira.', nl: 'Zoek in Jira.' },
      example: { en: '@jira open issues', nl: '@jira open issues' },
      available: false,
      reason: 'role',
    };
    expect(command.reason).toBe('role');
    const set: FeedbackExport = {
      questions: [{ id: 'f1', question: 'q', expected: ['handbook.md'] }],
    };
    expect(set.questions[0].expect).toBeUndefined();
  });
});
