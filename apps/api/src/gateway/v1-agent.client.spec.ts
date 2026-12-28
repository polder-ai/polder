/**
 * V1AgentClient: the health gate, the error messages, hit validation, and the mapping of a v1
 * hit onto a Snippet for each built-in agent's hit shape (agents/<id>/.../server/v1.py). The
 * web reads metadata.issue_key (jira), metadata.path and metadata.modified_at (filesystem);
 * each shape pins the keys it needs. fetch is mocked; every value is synthetic.
 */

import { Logger } from '@nestjs/common';
import {
  type AgentDocument,
  type AgentSearchHit,
  type AgentSource,
  isSnippetId,
} from '@polder-ai/shared-types';

import type { AgentConfig } from '../config/configuration';
import { loggedDocumentId } from '../guards/document-id';

import { AgentLateError, allowedLink, createAgentClients, V1AgentClient } from './v1-agent.client';

const ENDPOINT = 'http://127.0.0.1:7300';
const IMG_A = 'a'.repeat(64);
const IMG_B = 'b'.repeat(64);
/** Text an agent may echo in an error body; it must never reach an error message. */
const ECHO = 'secret-question-text';

function cfg(id: AgentSource, over: Partial<AgentConfig> = {}): AgentConfig {
  return {
    id,
    displayName: id,
    contract: '1.0',
    capabilities: ['search', 'media'],
    authTokenEnv: null,
    endpoint: ENDPOINT,
    timeoutMs: 2000,
    topK: 5,
    ...over,
  };
}

function doc(over: Partial<AgentDocument> = {}): AgentDocument {
  return {
    id: 'doc:0001',
    title: 'A document',
    source_url: null,
    path: null,
    author: null,
    created_at: null,
    modified_at: null,
    access: null,
    ...over,
  };
}

function hit(over: Partial<AgentSearchHit> = {}): AgentSearchHit {
  return {
    n: 1,
    score: 0.5,
    text: 'chunk text',
    chunk_index: 0,
    shard: 'S',
    document: doc(),
    images: [],
    extra: {},
    ...over,
  };
}

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'content-type': 'application/json' },
  });
}

function health(agent: string, contract = '1.0'): Response {
  return json({ status: 'ok', agent, version: '1.2.3', contract });
}

interface Call {
  url: string;
  init: RequestInit;
}

/**
 * Mocks fetch: `/healthz` answers `healthReply` (default: healthy for `agent`), `/v1/search`
 * answers `searchReply`. Returns the recorded calls.
 */
function mockAgent(
  agent: AgentSource,
  searchReply: () => Response | Promise<Response>,
  healthReply: () => Response | Promise<Response> = () => health(agent),
): Call[] {
  const calls: Call[] = [];
  jest.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
    const url = String(input);
    calls.push({ url, init: init ?? {} });
    if (url === `${ENDPOINT}/healthz`) return healthReply();
    if (url === `${ENDPOINT}/v1/search`) return searchReply();
    throw new Error(`unexpected fetch in a test: ${url}`);
  });
  return calls;
}

const healthCalls = (calls: Call[]): number =>
  calls.filter((c) => c.url.endsWith('/healthz')).length;

afterEach(() => jest.restoreAllMocks());

describe('V1AgentClient — mapping each agent shape', () => {
  it('confluence: page link, breadcrumb path, space_key and page_id, images with deep links', async () => {
    mockAgent('confluence', () =>
      json({
        hits: [
          hit({
            n: 1,
            score: 0.82,
            text: 'Deploy steps',
            chunk_index: 3,
            shard: 'ENG',
            document: doc({
              title: 'Deploy guide',
              source_url: 'https://wiki.example.com/pages/viewpage.action?pageId=42',
              path: 'ENG / Runbooks / Deploy guide',
              modified_at: '2026-03-01T09:30:00Z',
            }),
            images: [
              {
                media_id: IMG_A,
                file_name: 'diagram.png',
                mime: 'image/png',
                caption: 'Pipeline',
                width: 640,
                height: 480,
                source_url:
                  'https://wiki.example.com/pages/viewpage.action?preview=/42/7/diagram.png',
              },
            ],
            extra: { space_key: 'ENG', page_id: '42', source: 'page' },
          }),
        ],
      }),
    );

    const {
      snippets: [s],
    } = await new V1AgentClient(cfg('confluence')).search('q');

    expect(s).toEqual({
      id: 'confluence-1-3',
      source: 'confluence',
      title: 'Deploy guide',
      url: 'https://wiki.example.com/pages/viewpage.action?pageId=42',
      score: 0.82,
      text: 'Deploy steps',
      metadata: {
        space_key: 'ENG',
        page_id: '42',
        source: 'page',
        path: 'ENG / Runbooks / Deploy guide',
        modified_at: '2026-03-01',
      },
      images: [
        {
          id: IMG_A,
          url: `/api/media/confluence/${IMG_A}`,
          fileName: 'diagram.png',
          caption: 'Pipeline',
          mime: 'image/png',
          width: 640,
          height: 480,
          sourceUrl: 'https://wiki.example.com/pages/viewpage.action?preview=/42/7/diagram.png',
        },
      ],
    });
    expect(isSnippetId(s.id)).toBe(true);
  });

  it('jira: "KEY: summary" title, browse link, issue_key for the sources list', async () => {
    mockAgent('jira', () =>
      json({
        hits: [
          hit({
            n: 2,
            chunk_index: 1,
            shard: 'PROJ',
            document: doc({
              title: 'PROJ-12: Login fails',
              source_url: 'https://jira.example.com/browse/PROJ-12',
              path: 'PROJ-12',
              author: 'reporter',
              modified_at: '2026-01-02T11:00:00+01:00',
            }),
            extra: {
              issue_key: 'PROJ-12',
              project_key: 'PROJ',
              status: 'Open',
              issue_type: 'Bug',
              updated: '2026-01-02 11:00:00.0',
            },
          }),
        ],
      }),
    );

    const {
      snippets: [s],
    } = await new V1AgentClient(cfg('jira')).search('q');

    expect(s.id).toBe('jira-2-1');
    expect(isSnippetId(s.id)).toBe(true);
    expect(s.title).toBe('PROJ-12: Login fails');
    expect(s.url).toBe('https://jira.example.com/browse/PROJ-12');
    expect(s.metadata).toEqual({
      issue_key: 'PROJ-12',
      project_key: 'PROJ',
      status: 'Open',
      issue_type: 'Bug',
      updated: '2026-01-02 11:00:00.0',
      path: 'PROJ-12',
      modified_at: '2026-01-02',
    });
    expect('images' in s).toBe(false);
  });

  it('filesystem: file link, path, modified_at and created_at days, images without links', async () => {
    mockAgent('filesystem', () =>
      json({
        hits: [
          hit({
            n: 1,
            chunk_index: 19,
            shard: 'hr',
            document: doc({
              title: 'plan.pdf',
              source_url: 'file:///X:/share/hr/plan.pdf',
              path: 'X:\\share\\hr\\plan.pdf', // hygiene: allow
              created_at: '2025-12-31T00:00:00Z',
              modified_at: '2026-02-03T08:15:00.123456+00:00',
            }),
            images: [
              {
                media_id: IMG_B,
                file_name: null,
                mime: 'image/jpeg',
                caption: null,
                width: null,
                height: null,
              },
            ],
            extra: { domain: 'hr', root_key: 'r1', relpath: 'hr/plan.pdf', extension: '.pdf' },
          }),
        ],
      }),
    );

    const {
      snippets: [s],
    } = await new V1AgentClient(cfg('filesystem')).search('q');

    expect(s.id).toBe('filesystem-1-19');
    expect(isSnippetId(s.id)).toBe(true);
    expect(s.title).toBe('plan.pdf');
    expect(s.url).toBe('file:///X:/share/hr/plan.pdf');
    expect(s.metadata).toEqual({
      domain: 'hr',
      root_key: 'r1',
      relpath: 'hr/plan.pdf',
      extension: '.pdf',
      path: 'X:\\share\\hr\\plan.pdf', // hygiene: allow
      modified_at: '2026-02-03',
      created_at: '2025-12-31',
    });
    expect(s.images).toEqual([
      {
        id: IMG_B,
        url: `/api/media/filesystem/${IMG_B}`,
        caption: null,
        mime: 'image/jpeg',
        width: null,
        height: null,
      },
    ]);
  });

  it('an agent id with a hyphen still gives a snippet id of the citation shape', async () => {
    mockAgent('my-agent' as AgentSource, () => json({ hits: [hit({ n: 7, chunk_index: 12 })] }));
    const {
      snippets: [s],
    } = await new V1AgentClient(cfg('my-agent' as AgentSource)).search('q');
    expect(s.id).toBe('my-agent-7-12');
    expect(isSnippetId(s.id)).toBe(true);
  });
});

describe('V1AgentClient — mapping rules', () => {
  it('remembers the document id for the log, and not in the snippet', async () => {
    const id = `file:${IMG_A}`;
    mockAgent('filesystem', () => json({ hits: [hit({ document: doc({ id }) })] }));
    const { snippets } = await new V1AgentClient(cfg('filesystem')).search('q');
    expect(loggedDocumentId(snippets[0])).toBe(id);
    expect(JSON.stringify(snippets)).not.toContain(IMG_A);
  });

  it('titles fall back to the path, then to an empty string', async () => {
    mockAgent('confluence', () =>
      json({
        hits: [
          hit({ n: 1, document: doc({ title: '', path: 'ENG / Untitled' }) }),
          hit({ n: 2, document: doc({ title: '', path: null }) }),
        ],
      }),
    );
    const { snippets: out } = await new V1AgentClient(cfg('confluence')).search('q');
    expect(out.map((s) => s.title)).toEqual(['ENG / Untitled', '']);
  });

  it.each([
    ['https://wiki.example.com/x', true],
    ['HTTP://wiki.example.com/x', true],
    ['file:///X:/share/a.pdf', true],
    ['\\\\server.example.test\\share\\a.pdf', true],
    ['X:\\share\\a.pdf', true], // hygiene: allow
    ['x:/share/a.pdf', true],
    ['javascript:alert(1)', false],
    ['data:text/html,hi', false],
    ['//wiki.example.com/x', false],
    ['/relative/path', false],
    [' https://wiki.example.com/x', false],
    ['vbscript:x', false],
  ])('link %s is kept: %s', async (link, kept) => {
    expect(allowedLink(link)).toBe(kept ? link : '');
    mockAgent('confluence', () =>
      json({
        hits: [
          hit({
            document: doc({ source_url: link }),
            images: [{ media_id: IMG_A, source_url: link }],
          }),
        ],
      }),
    );
    const {
      snippets: [s],
    } = await new V1AgentClient(cfg('confluence')).search('q');
    expect(s.url).toBe(kept ? link : '');
    expect(s.images?.[0].sourceUrl).toBe(kept ? link : undefined);
  });

  it('extra never sets a reserved metadata key, and a boolean becomes a string', async () => {
    mockAgent('jira', () =>
      json({
        hits: [
          hit({
            document: doc({ path: 'real/path', modified_at: null }),
            extra: {
              rerankScore: 9,
              projectId: 'p',
              documentId: 'd',
              uploadId: 'u',
              path: 'forged/path',
              modified_at: '1999-01-01',
              created_at: '1999-01-01',
              resolved: true,
              votes: 3,
              sprint: null,
            },
          }),
        ],
      }),
    );
    const {
      snippets: [s],
    } = await new V1AgentClient(cfg('jira')).search('q');
    expect(s.metadata).toEqual({ resolved: 'true', votes: 3, sprint: null, path: 'real/path' });
  });

  it('a __proto__ key in extra does not change the metadata prototype', async () => {
    mockAgent(
      'jira',
      () =>
        new Response(
          `{"hits":[${JSON.stringify(hit()).replace('"extra":{}', '"extra":{"__proto__":null,"k":"v"}')}]}`,
          { status: 200, headers: { 'content-type': 'application/json' } },
        ),
    );
    const {
      snippets: [s],
    } = await new V1AgentClient(cfg('jira')).search('q');
    expect(Object.getPrototypeOf(s.metadata)).toBe(Object.prototype);
    expect(s.metadata).toEqual({ k: 'v' });
  });

  it('dedupes images by media id, and an empty list leaves the key absent', async () => {
    mockAgent('filesystem', () =>
      json({
        hits: [
          hit({
            n: 1,
            images: [
              { media_id: IMG_A, caption: 'first' },
              { media_id: IMG_B },
              { media_id: IMG_A, caption: 'again' },
            ],
          }),
          hit({ n: 2, images: [] }),
        ],
      }),
    );
    const {
      snippets: [withImages, without],
    } = await new V1AgentClient(cfg('filesystem')).search('q');
    expect(withImages.images?.map((i) => [i.id, i.caption, i.url])).toEqual([
      [IMG_A, 'first', `/api/media/filesystem/${IMG_A}`],
      [IMG_B, null, `/api/media/filesystem/${IMG_B}`],
    ]);
    expect('images' in without).toBe(false);
  });

  it('an agent without the media capability gets no images', async () => {
    mockAgent('jira', () => json({ hits: [hit({ images: [{ media_id: IMG_A }] })] }));
    const {
      snippets: [s],
    } = await new V1AgentClient(cfg('jira', { capabilities: ['search'] })).search('q');
    expect('images' in s).toBe(false);
  });

  it('drops invalid hits and repeated ranks with a warning that gives the count only', async () => {
    const warn = jest.spyOn(Logger.prototype, 'warn').mockImplementation(() => undefined);
    mockAgent('confluence', () =>
      json({
        hits: [
          hit({ n: 1, text: 'kept one' }),
          hit({ n: 1, text: `${ECHO} repeated` }),
          { ...hit({ n: 3 }), document: { title: ECHO } },
          hit({ n: 4, images: [{ media_id: 'not-a-sha256' }] }),
          'not a hit',
          hit({ n: 2, text: 'kept two' }),
        ],
      }),
    );
    const { snippets: out } = await new V1AgentClient(cfg('confluence')).search('q');
    expect(out.map((s) => s.text)).toEqual(['kept one', 'kept two']);
    expect(warn).toHaveBeenCalledTimes(1);
    const message = String(warn.mock.calls[0][0]);
    expect(message).toContain('dropped 4/6');
    expect(message).not.toContain(ECHO);
  });

  it('applies the score floor', async () => {
    jest.spyOn(Logger.prototype, 'warn').mockImplementation(() => undefined);
    mockAgent('jira', () => json({ hits: [hit({ n: 1, score: 0.9 }), hit({ n: 2, score: 0.1 })] }));
    const { snippets: out } = await new V1AgentClient(cfg('jira', { scoreFloor: 0.5 })).search('q');
    expect(out.map((s) => s.id)).toEqual(['jira-1-0']);
  });
});

describe('V1AgentClient — question filter (#479)', () => {
  const wire = {
    applied: true,
    date_from: '2024-01-01',
    date_to: null,
    file_types: ['pdf'],
  };

  it('passes the filter on with the agent it came from', async () => {
    mockAgent('filesystem', () => json({ hits: [hit()], question_filter: wire }));
    const out = await new V1AgentClient(cfg('filesystem')).search('q');
    expect(out.snippets).toHaveLength(1);
    expect(out.questionFilter).toEqual({
      source: 'filesystem',
      applied: true,
      dateFrom: '2024-01-01',
      dateTo: null,
      fileTypes: ['pdf'],
    });
  });

  it('has no filter key when the agent sends none', async () => {
    const warn = jest.spyOn(Logger.prototype, 'warn').mockImplementation(() => undefined);
    mockAgent('jira', () => json({ hits: [hit()] }));
    const out = await new V1AgentClient(cfg('jira')).search('q');
    expect('questionFilter' in out).toBe(false);
    expect(warn).not.toHaveBeenCalled();
  });

  it('drops a malformed filter, keeps the hits, and logs nothing of its content', async () => {
    const warn = jest.spyOn(Logger.prototype, 'warn').mockImplementation(() => undefined);
    mockAgent('jira', () =>
      json({ hits: [hit()], question_filter: { ...wire, file_types: [ECHO] } }),
    );
    const out = await new V1AgentClient(cfg('jira')).search('q');
    expect(out.snippets.map((s) => s.id)).toEqual(['jira-1-0']);
    expect('questionFilter' in out).toBe(false);
    expect(warn).toHaveBeenCalledTimes(1);
    expect(String(warn.mock.calls[0][0])).not.toContain(ECHO);
  });
});

describe('V1AgentClient — requests', () => {
  it('POSTs {query, top_k} without shards; X-Request-ID and redirect "error" on both calls', async () => {
    const calls = mockAgent('jira', () => json({ hits: [] }));
    const client = new V1AgentClient(cfg('jira'));

    await client.search('the question', { requestId: 'req-1' });
    await client.search('again', { requestId: 'req-2', topK: 12 });

    expect(calls.map((c) => [c.init.method, c.url])).toEqual([
      ['GET', `${ENDPOINT}/healthz`],
      ['POST', `${ENDPOINT}/v1/search`],
      ['POST', `${ENDPOINT}/v1/search`],
    ]);
    for (const c of calls) {
      expect(c.init.redirect).toBe('error');
      expect(c.init.signal).toBeInstanceOf(AbortSignal);
    }
    const header = (c: Call): string | undefined =>
      (c.init.headers as Record<string, string>)['X-Request-ID'];
    expect(calls.map(header)).toEqual(['req-1', 'req-1', 'req-2']);
    expect(JSON.parse(String(calls[1].init.body))).toEqual({ query: 'the question', top_k: 5 });
    expect(JSON.parse(String(calls[2].init.body))).toEqual({ query: 'again', top_k: 12 });
  });
});

describe('V1AgentClient — errors', () => {
  it.each([
    [422, 'jira /v1/search returned HTTP 422'],
    [500, 'jira /v1/search returned HTTP 500'],
    [503, 'jira is unavailable (HTTP 503)'],
  ])('HTTP %i: a stable message without the body', async (status, message) => {
    mockAgent('jira', () => json({ detail: [{ msg: 'invalid', input: ECHO }] }, status));
    const err = await new V1AgentClient(cfg('jira')).search(ECHO).catch((e: Error) => e);
    expect(err).toBeInstanceOf(Error);
    expect((err as Error).message).toBe(message);
    expect((err as Error).message).not.toContain(ECHO);
  });

  it.each([
    ['text that is not JSON', () => new Response(`${ECHO} oops`, { status: 200 })],
    ['no hits array', () => json({ hits: ECHO })],
    ['a body that is not an object', () => json([ECHO])],
    ['null', () => json(null)],
  ])('%s: "returned an invalid body"', async (_label, reply) => {
    mockAgent('confluence', reply);
    const err = (await new V1AgentClient(cfg('confluence'))
      .search('q')
      .catch((e: Error) => e)) as Error;
    expect(err.message).toBe('confluence /v1/search returned an invalid body');
  });

  it('a refused connection or a timeout: "is unreachable"', async () => {
    jest
      .spyOn(globalThis, 'fetch')
      .mockRejectedValueOnce(new TypeError('fetch failed'))
      .mockResolvedValueOnce(health('filesystem'))
      .mockRejectedValueOnce(new DOMException('The operation timed out.', 'TimeoutError'));
    const client = new V1AgentClient(cfg('filesystem'));
    // The message is the same; the kind tells a source that is gone from one that hangs (#537).
    await expect(client.search('q')).rejects.toMatchObject({
      message: 'filesystem is unreachable',
      kind: 'down',
    });
    await expect(client.search('q')).rejects.toMatchObject({
      message: 'filesystem is unreachable',
      kind: 'timeout',
    });
  });

  it('an error answer of the search is a failure, of the health check a source that is down', async () => {
    mockAgent('jira', () => json({}, 503));
    await expect(new V1AgentClient(cfg('jira')).search('q')).rejects.toMatchObject({
      kind: 'failed',
    });
    mockAgent(
      'jira',
      () => json({ hits: [] }),
      () => json({}, 503),
    );
    await expect(new V1AgentClient(cfg('jira')).search('q')).rejects.toMatchObject({
      kind: 'down',
    });
  });

  it('a search aborted because it took too long: the next one checks the health again (#537)', async () => {
    const calls = mockAgent('jira', () => json({ hits: [] }));
    const client = new V1AgentClient(cfg('jira'));
    await client.search('q');

    const late = new AbortController();
    late.abort(new AgentLateError('jira', 1000));
    await expect(client.search('q', { signal: late.signal })).rejects.toBeInstanceOf(
      AgentLateError,
    );
    await client.search('q');
    expect(healthCalls(calls)).toBe(2);
  });

  it('the caller aborting propagates as is and keeps the health check', async () => {
    const calls = mockAgent('jira', () => json({ hits: [] }));
    const client = new V1AgentClient(cfg('jira'));
    await client.search('q');

    const ctrl = new AbortController();
    let started: () => void = () => undefined;
    const inFlight = new Promise<void>((resolve) => (started = resolve));
    (globalThis.fetch as jest.Mock).mockImplementationOnce(
      (_url: string, init: RequestInit) =>
        new Promise((_resolve, reject) => {
          init.signal?.addEventListener('abort', () => reject(init.signal?.reason));
          started();
        }),
    );
    const pending = client.search('q', { signal: ctrl.signal });
    await inFlight;
    ctrl.abort();
    await expect(pending).rejects.toMatchObject({ name: 'AbortError' });

    await client.search('q');
    expect(healthCalls(calls)).toBe(1);
  });

  it('the caller aborting while the health check runs rejects at once', async () => {
    let answer: (r: Response) => void = () => undefined;
    mockAgent(
      'jira',
      () => json({ hits: [] }),
      () => new Promise<Response>((resolve) => (answer = resolve)),
    );
    const client = new V1AgentClient(cfg('jira'));
    const ctrl = new AbortController();
    const pending = client.search('q', { signal: ctrl.signal });
    ctrl.abort();
    await expect(pending).rejects.toMatchObject({ name: 'AbortError' });
    answer(health('jira'));
  });
});

describe('V1AgentClient — health gate', () => {
  it.each([
    ['another agent', () => health('confluence'), 'jira /healthz names another agent'],
    [
      'another contract',
      () => health('jira', '1.1'),
      'jira /healthz reports a contract other than 1.0',
    ],
    [
      'a body that is not a Health',
      () => json({ status: 'ok', agent: ECHO }),
      'jira /healthz returned an invalid body',
    ],
    ['HTTP 503', () => json({}, 503), 'jira is unavailable (HTTP 503)'],
    ['HTTP 404', () => json({ detail: ECHO }, 404), 'jira /healthz returned HTTP 404'],
  ])('%s: the agent is skipped without a search', async (_label, healthReply, message) => {
    const calls = mockAgent('jira', () => json({ hits: [] }), healthReply);
    await expect(new V1AgentClient(cfg('jira')).search('q')).rejects.toThrow(
      new RegExp(`^${message.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}$`),
    );
    expect(calls.map((c) => c.url)).toEqual([`${ENDPOINT}/healthz`]);
  });

  it('caches a passing check, and concurrent searches share one check', async () => {
    const calls = mockAgent('confluence', () => json({ hits: [] }));
    const client = new V1AgentClient(cfg('confluence'));

    await Promise.all([client.search('a'), client.search('b'), client.search('c')]);
    await client.search('d');

    expect(healthCalls(calls)).toBe(1);
    expect(calls.filter((c) => c.url.endsWith('/v1/search'))).toHaveLength(4);
  });

  it('checks again after a failed search, and after a failed check', async () => {
    let searchStatus = 500;
    let healthy = false;
    const calls = mockAgent(
      'filesystem',
      () => json({ hits: [] }, searchStatus),
      () => (healthy ? health('filesystem') : json({}, 503)),
    );
    const client = new V1AgentClient(cfg('filesystem'));

    await expect(client.search('q')).rejects.toThrow('filesystem is unavailable (HTTP 503)');
    healthy = true;
    await expect(client.search('q')).rejects.toThrow('filesystem /v1/search returned HTTP 500');
    searchStatus = 200;
    await expect(client.search('q')).resolves.toEqual({ snippets: [] });
    await expect(client.search('q')).resolves.toEqual({ snippets: [] });

    expect(calls.map((c) => c.url.slice(ENDPOINT.length))).toEqual([
      '/healthz',
      '/healthz',
      '/v1/search',
      '/healthz',
      '/v1/search',
      '/v1/search',
    ]);
  });

  it('bounds the health check by min(timeoutMs, 5000)', async () => {
    const timeout = jest.spyOn(AbortSignal, 'timeout');
    mockAgent('jira', () => json({ hits: [] }));
    await new V1AgentClient(cfg('jira', { timeoutMs: 90_000 })).search('q');
    expect(timeout.mock.calls.map((c) => c[0])).toEqual([5_000, 90_000]);

    timeout.mockClear();
    await new V1AgentClient(cfg('jira', { timeoutMs: 1_500 })).search('q');
    expect(timeout.mock.calls.map((c) => c[0])).toEqual([1_500, 1_500]);
  });
});

describe('createAgentClients', () => {
  it('builds one client per enabled agent, in config order', () => {
    const clients = createAgentClients({
      confluence: cfg('confluence'),
      filesystem: cfg('filesystem'),
    });
    expect([...clients.keys()]).toEqual(['confluence', 'filesystem']);
    expect(clients.get('filesystem')?.id).toBe('filesystem');
    expect(createAgentClients({}).size).toBe(0);
  });
});
