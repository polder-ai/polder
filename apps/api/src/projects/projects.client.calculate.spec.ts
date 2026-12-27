/**
 * ProjectsAgentClient.startCalculation (#319, ADR 0023) with fetch mocked: the request (token,
 * body with `ordered`, NDJSON accept), the NDJSON line reader (lines and UTF-8 characters split
 * across chunks, CRLF, blank lines, a last line without a newline, unknown line types skipped),
 * the contract checks on each line (figures with their documents, notes), and the error mapping
 * when starting (429 calculation_busy, 503, 409 calculation_unavailable, unreachable) and while
 * reading (the caller's abort, the time limit). Also `features()`, which carries the agent's
 * `calculate` flag to the capability.
 */

import { Logger } from '@nestjs/common';

import type { AgentEndpointConfig, ProjectsConfig } from '../config/configuration';

import {
  type AgentCalculationEvent,
  ProjectsAgentClient,
  ProjectsAgentHttpError,
  ProjectsAgentResponseError,
  ProjectsAgentUnavailableError,
  ProjectsCalculationBusyError,
  ProjectsCalculationTimeoutError,
  ndjsonLines,
  parseCalculationLine,
} from './projects.client';
import type { ProjectsAgentAuth } from './projects.tokens';

const PID = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa';
const DOC_A = 'bbbbbbbb-bbbb-4bbb-9bbb-bbbbbbbbbbbb';
const DOC_B = 'cccccccc-cccc-4ccc-8ccc-cccccccccccc';
const FAKE_TOKEN = 'fake-projects-token-for-tests';
const auth: ProjectsAgentAuth = { header: () => `Bearer ${FAKE_TOKEN}` };

const cfg: ProjectsConfig = {
  enabled: true,
  maxFileSizeMb: 25,
  allowedExtensions: ['xlsx'],
  maxDocumentsPerProject: 200,
  maxProjectsPerUser: 50,
  maxBytesPerUser: 1024,
  timeoutMs: 1000,
  topK: 8,
  maxSources: 16,
  scoreFloor: null,
  calculateTimeoutMs: 5_000,
};
const agent: AgentEndpointConfig = { endpoint: 'http://127.0.0.1:7777', timeoutMs: 1, topK: 5 };

const RESULT_LINE = {
  type: 'result',
  request: { item: 'Example grain A', measure: 'price per kg', operations: ['average'] },
  rows: [
    {
      documentId: DOC_A,
      status: 'used',
      value: '0.205',
      unit: 'kg',
      currency: 'EUR',
      excerpt: 'Example grain A 0,205',
    },
    {
      documentId: DOC_B,
      status: 'not_found',
      value: null,
      unit: null,
      currency: null,
      excerpt: null,
    },
  ],
  results: [{ operation: 'average', value: '0.205', display: '0.205' }],
  notes: [],
  currency: 'EUR',
  unit: 'kg',
  documentsUsed: 1,
  documentsTotal: 2,
  explanation: null,
  refusal: null,
};

const BODY = {
  question: 'Average price?',
  language: 'en' as const,
  documentIds: [DOC_A, DOC_B],
  ordered: false,
};

/** A streamed response whose body is `chunks`, as bytes, one read each. */
function ndjsonResponse(chunks: (string | Uint8Array)[], status = 200): Response {
  const encoder = new TextEncoder();
  const body = new ReadableStream<Uint8Array>({
    start(controller) {
      for (const chunk of chunks) {
        controller.enqueue(typeof chunk === 'string' ? encoder.encode(chunk) : chunk);
      }
      controller.close();
    },
  });
  return new Response(body, { status, headers: { 'content-type': 'application/x-ndjson' } });
}

function jsonResponse(body: unknown, status: number): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'content-type': 'application/json' },
  });
}

async function collect(
  events: AsyncIterable<AgentCalculationEvent>,
): Promise<AgentCalculationEvent[]> {
  const out: AgentCalculationEvent[] = [];
  for await (const evt of events) out.push(evt);
  return out;
}

describe('ProjectsAgentClient.startCalculation', () => {
  let fetchMock: jest.SpyInstance;

  beforeEach(() => {
    fetchMock = jest.spyOn(global, 'fetch');
    jest.spyOn(Logger.prototype, 'warn').mockImplementation(() => undefined);
  });
  afterEach(() => jest.restoreAllMocks());

  const client = (config: ProjectsConfig = cfg, credential: ProjectsAgentAuth | null = auth) =>
    new ProjectsAgentClient(config, agent, credential);

  /** Starts a calculation and reads every event. */
  const calculate = async (
    c: ProjectsAgentClient = client(),
    options: Parameters<ProjectsAgentClient['startCalculation']>[2] = {},
  ): Promise<AgentCalculationEvent[]> => collect(await c.startCalculation(PID, BODY, options));

  it('posts the question, the language and the ids with the token, and reads each line', async () => {
    fetchMock.mockResolvedValueOnce(
      ndjsonResponse([
        `${JSON.stringify({
          type: 'request',
          request: { item: 'Example grain A', measure: null, operations: ['average'] },
        })}\n`,
        `${JSON.stringify({ type: 'progress', done: 1, total: 2 })}\n`,
        `${JSON.stringify(RESULT_LINE)}\n`,
      ]),
    );

    const events = await calculate(client(), { requestId: 'req-9' });

    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe(`http://127.0.0.1:7777/projects/${PID}/calculate`);
    expect(init.method).toBe('POST');
    expect(init.redirect).toBe('error');
    expect(init.headers).toMatchObject({
      Authorization: `Bearer ${FAKE_TOKEN}`,
      accept: 'application/x-ndjson',
      'X-Request-ID': 'req-9',
    });
    expect(JSON.parse(String(init.body))).toEqual(BODY);
    expect(events.map((e) => e.type)).toEqual(['request', 'progress', 'result']);
    expect(events[1]).toEqual({ type: 'progress', done: 1, total: 2 });
    const result = events[2] as Extract<AgentCalculationEvent, { type: 'result' }>;
    expect(result.result.rows.map((r) => r.documentId)).toEqual([DOC_A, DOC_B]);
    expect(result.result.results).toEqual([
      { operation: 'average', value: '0.205', display: '0.205' },
    ]);
    expect(result.result.notes).toEqual([]);
  });

  it('reads where the lowest value is, the change from first to last, and the notes', () => {
    const line = JSON.stringify({
      ...RESULT_LINE,
      results: [
        { operation: 'min', value: '0.2', display: '0,2', documentIds: [DOC_A], percent: null },
        {
          operation: 'change',
          value: '-0.007',
          display: '-0,007',
          documentIds: [],
          fromDocumentId: DOC_A,
          toDocumentId: DOC_B,
          percent: '-3.4',
          percentDisplay: '-3,4',
        },
      ],
      notes: ['change_needs_two_values'],
    });
    const event = parseCalculationLine(line) as Extract<AgentCalculationEvent, { type: 'result' }>;
    expect(event.result.results).toEqual([
      { operation: 'min', value: '0.2', display: '0,2', documentIds: [DOC_A] },
      {
        operation: 'change',
        value: '-0.007',
        display: '-0,007',
        fromDocumentId: DOC_A,
        toDocumentId: DOC_B,
        percent: '-3.4',
        percentDisplay: '-3,4',
      },
    ]);
    expect(event.result.notes).toEqual(['change_needs_two_values']);
  });

  it('reads whether the unit is a basis or a quantity, and does without one (#452)', () => {
    const line = JSON.stringify({
      ...RESULT_LINE,
      rows: [
        { ...RESULT_LINE.rows[0], unitKind: 'per' },
        { ...RESULT_LINE.rows[1], unitKind: null },
      ],
      unitKind: 'per',
    });
    const event = parseCalculationLine(line) as Extract<AgentCalculationEvent, { type: 'result' }>;
    expect(event.result.unitKind).toBe('per');
    expect(event.result.rows.map((r) => r.unitKind)).toEqual(['per', undefined]);
    expect('unitKind' in event.result.rows[1]).toBe(false);

    const quantity = parseCalculationLine(
      JSON.stringify({ ...RESULT_LINE, unitKind: 'quantity' }),
    ) as Extract<AgentCalculationEvent, { type: 'result' }>;
    expect(quantity.result.unitKind).toBe('quantity');

    // An agent before #452 sends no unitKind: the result reads as it did.
    const older = parseCalculationLine(JSON.stringify(RESULT_LINE)) as Extract<
      AgentCalculationEvent,
      { type: 'result' }
    >;
    expect('unitKind' in older.result).toBe(false);
    expect(older.result.rows.every((r) => !('unitKind' in r))).toBe(true);
  });

  it('reads a unit kind it does not know as none, not as a broken result (#452)', () => {
    const line = JSON.stringify({
      ...RESULT_LINE,
      rows: [{ ...RESULT_LINE.rows[0], unitKind: 'ratio' }, RESULT_LINE.rows[1]],
      unitKind: 'ratio',
    });
    const event = parseCalculationLine(line) as Extract<AgentCalculationEvent, { type: 'result' }>;
    expect(event.type).toBe('result');
    expect('unitKind' in event.result).toBe(false);
    expect('unitKind' in event.result.rows[0]).toBe(false);
    expect(event.result.rows).toHaveLength(2);
  });

  it('reads how many documents a selection of periods kept, and does without one (#353)', () => {
    const selection = {
      ...RESULT_LINE,
      rows: [RESULT_LINE.rows[0], { ...RESULT_LINE.rows[1], status: 'not_selected' }],
      documentsSelected: 1,
    };
    const event = parseCalculationLine(JSON.stringify(selection)) as Extract<
      AgentCalculationEvent,
      { type: 'result' }
    >;
    expect(event.result.documentsSelected).toBe(1);
    expect(event.result.rows[1].status).toBe('not_selected');
    const none = parseCalculationLine(
      JSON.stringify({ ...RESULT_LINE, documentsSelected: null }),
    ) as Extract<AgentCalculationEvent, { type: 'result' }>;
    expect(none.result).not.toHaveProperty('documentsSelected');
    expect(() =>
      parseCalculationLine(JSON.stringify({ ...RESULT_LINE, documentsSelected: 'all' })),
    ).toThrow(ProjectsAgentResponseError);
  });

  it('joins lines and characters split across chunks; skips blank lines and unknown types', async () => {
    const progress = JSON.stringify({ type: 'progress', done: 2, total: 2 });
    const result = JSON.stringify({
      ...RESULT_LINE,
      rows: [{ ...RESULT_LINE.rows[0], excerpt: 'Example grain A € 0,205' }, RESULT_LINE.rows[1]],
    });
    const resultBytes = new TextEncoder().encode(result);
    // Cut inside the three bytes of "€", so the decoder must hold the first part.
    const euro = result.indexOf('€');
    const cut = new TextEncoder().encode(result.slice(0, euro)).length + 1;
    fetchMock.mockResolvedValueOnce(
      ndjsonResponse([
        progress.slice(0, 10),
        `${progress.slice(10)}\r\n\n`,
        `${JSON.stringify({ type: 'heartbeat' })}\n`,
        resultBytes.slice(0, cut),
        resultBytes.slice(cut),
        // The last line has no newline.
      ]),
    );

    const events = await calculate();

    expect(events.map((e) => e.type)).toEqual(['progress', 'result']);
    const last = events[1] as Extract<AgentCalculationEvent, { type: 'result' }>;
    expect(last.result.rows[0].excerpt).toBe('Example grain A € 0,205');
  });

  it('refuses a line that breaks the contract', async () => {
    for (const line of [
      'not json',
      JSON.stringify({ type: 'progress', done: 3, total: 2 }),
      JSON.stringify({ ...RESULT_LINE, refusal: 'something_new' }),
      JSON.stringify({
        ...RESULT_LINE,
        rows: [{ ...RESULT_LINE.rows[0], value: '1e3' }],
      }),
      JSON.stringify({ ...RESULT_LINE, rows: [{ ...RESULT_LINE.rows[0], value: null }] }),
      JSON.stringify({ ...RESULT_LINE, notes: ['currency_assumed'] }),
      JSON.stringify({ ...RESULT_LINE, rows: [{ ...RESULT_LINE.rows[0], unitKind: 1 }] }),
      JSON.stringify({
        ...RESULT_LINE,
        results: [{ operation: 'average', value: '0.205', display: '0.205 <b>' }],
      }),
      JSON.stringify({
        ...RESULT_LINE,
        results: [{ operation: 'min', value: '1', display: '1', documentIds: [7] }],
      }),
    ]) {
      expect(() => parseCalculationLine(line)).toThrow(ProjectsAgentResponseError);
    }
    fetchMock.mockResolvedValueOnce(ndjsonResponse(['{"type":"progress"\n']));
    await expect(calculate()).rejects.toBeInstanceOf(ProjectsAgentResponseError);
  });

  it('passes an error line on, with its code only', () => {
    expect(parseCalculationLine(JSON.stringify({ type: 'error', code: 'time_limit' }))).toEqual({
      type: 'error',
      code: 'time_limit',
    });
  });

  it('refuses when starting: 429 calculation_busy, 503, 409 calculation_unavailable, unreachable', async () => {
    const running = jsonResponse({ detail: 'calculation_busy' }, 429);
    running.headers.set('retry-after', '10');
    fetchMock.mockResolvedValueOnce(running);
    const busy = await client()
      .startCalculation(PID, BODY)
      .catch((e: unknown) => e);
    expect(busy).toBeInstanceOf(ProjectsCalculationBusyError);
    expect((busy as ProjectsCalculationBusyError).retryAfterS).toBe(10);
    fetchMock.mockResolvedValueOnce(jsonResponse({ detail: 'calculation_busy' }, 503));
    await expect(client().startCalculation(PID, BODY)).rejects.toBeInstanceOf(
      ProjectsAgentUnavailableError,
    );
    fetchMock.mockResolvedValueOnce(jsonResponse({ detail: 'calculation_unavailable' }, 409));
    const err = await client()
      .startCalculation(PID, BODY)
      .catch((e: unknown) => e);
    expect(err).toBeInstanceOf(ProjectsAgentHttpError);
    expect((err as ProjectsAgentHttpError).status).toBe(409);
    expect((err as ProjectsAgentHttpError).detail).toBe('calculation_unavailable');
    fetchMock.mockRejectedValueOnce(new TypeError('fetch failed'));
    await expect(client().startCalculation(PID, BODY)).rejects.toBeInstanceOf(
      ProjectsAgentUnavailableError,
    );
  });

  it('makes no call without a token', async () => {
    await expect(client(cfg, null).startCalculation(PID, BODY)).rejects.toBeInstanceOf(
      ProjectsAgentUnavailableError,
    );
    expect(fetchMock).not.toHaveBeenCalled();
  });

  /** A fetch whose body sends one progress line, then waits until the request is aborted. */
  function hangingAfterProgress(): { aborted: () => boolean } {
    let seen: AbortSignal | undefined;
    fetchMock.mockImplementationOnce(async (_url: string, init: RequestInit) => {
      seen = init.signal ?? undefined;
      const body = new ReadableStream<Uint8Array>({
        start(controller) {
          controller.enqueue(
            new TextEncoder().encode(
              `${JSON.stringify({ type: 'progress', done: 1, total: 2 })}\n`,
            ),
          );
          seen?.addEventListener('abort', () => controller.error(seen?.reason));
        },
      });
      return new Response(body, { status: 200 });
    });
    return { aborted: () => seen?.aborted === true };
  }

  it("aborts the agent's request when the caller aborts, and rethrows the caller's reason", async () => {
    const fetchState = hangingAfterProgress();
    const stop = new AbortController();
    const events: AgentCalculationEvent[] = [];
    const run = (async () => {
      const started = await client().startCalculation(PID, BODY, { signal: stop.signal });
      for await (const evt of started) {
        events.push(evt);
        stop.abort();
      }
    })();
    const err = await run.catch((e: unknown) => e);
    expect(events).toEqual([{ type: 'progress', done: 1, total: 2 }]);
    expect(fetchState.aborted()).toBe(true);
    expect((err as Error).name).toBe('AbortError');
  });

  it('ends with ProjectsCalculationTimeoutError after projects.calculateTimeoutMs', async () => {
    const fetchState = hangingAfterProgress();
    const err = await calculate(client({ ...cfg, calculateTimeoutMs: 20 })).catch(
      (e: unknown) => e,
    );
    expect(err).toBeInstanceOf(ProjectsCalculationTimeoutError);
    expect(fetchState.aborted()).toBe(true);
  });

  it('cancels the body when the reader stops early', async () => {
    let cancelled = false;
    const body = new ReadableStream<Uint8Array>({
      start(controller) {
        controller.enqueue(new TextEncoder().encode('a\nb\n'));
      },
      cancel() {
        cancelled = true;
      },
    });
    for await (const line of ndjsonLines(body)) {
      expect(line).toBe('a');
      break;
    }
    expect(cancelled).toBe(true);
  });

  it('features(): calculate only when the agent serves projects and says so', async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse({ available: true, calculate: true }, 200));
    expect(await client().features()).toEqual({ available: true, calculate: true });
    fetchMock.mockResolvedValueOnce(jsonResponse({ available: true }, 200));
    expect(await client().features()).toEqual({ available: true, calculate: false });
    fetchMock.mockResolvedValueOnce(jsonResponse({ available: false, calculate: true }, 200));
    expect(await client().features()).toEqual({ available: false, calculate: false });
    fetchMock.mockRejectedValueOnce(new TypeError('fetch failed'));
    expect(await client().features()).toEqual({ available: false, calculate: false });
  });
});
