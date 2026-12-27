/**
 * Unit tests for FusionClient — happy path and timeout-error mapping.
 */

import {
  FusionBusyError,
  FusionClient,
  FusionFailedError,
  FusionUnavailableError,
  streamErrorCode,
  streamErrorCodeOf,
} from './fusion.client';
import type { FusionConfig } from '../config/configuration';

const cfg: FusionConfig = {
  host: '127.0.0.1',
  port: 8001,
  endpoint: 'http://127.0.0.1:8001',
  timeoutMs: 1000,
  streamTimeoutMs: 5000,
  streamIdleTimeoutMs: 1000,
  tokenBudgetPerSource: 2000,
};

const encoder = new TextEncoder();
const tokenFrame = (text: string): Uint8Array =>
  encoder.encode(`data: ${JSON.stringify({ type: 'token', text })}\n\n`);
const doneFrame = (): Uint8Array => encoder.encode('data: {"type":"done","citations":[]}\n\n');
const sleep = (ms: number): Promise<void> => new Promise((r) => setTimeout(r, ms));

/** SSE body that emits each frame after its delay, then closes (unless `hang`). */
function timedBody(steps: { afterMs: number; frame: Uint8Array }[], hang = false) {
  let cancelled = false;
  return new ReadableStream<Uint8Array>({
    async start(controller) {
      for (const step of steps) {
        await sleep(step.afterMs);
        if (cancelled) return;
        controller.enqueue(step.frame);
      }
      if (!hang) controller.close();
    },
    cancel() {
      cancelled = true;
    },
  });
}

/** Run one stream to its end; resolves with the chunks and the error, if any. */
function collect(
  c: FusionConfig,
): Promise<{ chunks: { type: string; text?: string }[]; error?: Error }> {
  const chunks: { type: string; text?: string }[] = [];
  return new Promise((resolve) => {
    new FusionClient(c).synthesizeStream({ question: 'q', snippets: [] }).subscribe({
      next: (chunk) => chunks.push(chunk),
      complete: () => resolve({ chunks }),
      error: (error: Error) => resolve({ chunks, error }),
    });
  });
}

const sse = (body: ReadableStream<Uint8Array>): Response =>
  new Response(body, { status: 200, headers: { 'content-type': 'text/event-stream' } });

/** undici's socket error: an Error with a `code`. */
function socketError(code: string): Error {
  return Object.assign(new Error(`connect ${code}`), { code });
}

/** What native fetch throws when the request did not get a response. */
function fetchFailed(cause?: unknown): TypeError {
  return new TypeError('fetch failed', cause === undefined ? undefined : { cause });
}

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'content-type': 'application/json' },
  });
}

describe('FusionClient', () => {
  let fetchMock: jest.SpyInstance;
  afterEach(() => fetchMock?.mockRestore());

  it('POSTs the FusionRequest and returns the FusionResponse on 200', async () => {
    const client = new FusionClient(cfg);
    fetchMock = jest.spyOn(globalThis, 'fetch').mockResolvedValueOnce(
      jsonResponse({
        answer: 'the answer',
        citations: [{ snippetId: 'conf-1', positions: [0] }],
      }),
    );
    const res = await client.synthesize({ question: 'q', snippets: [] }, 'req-99');
    expect(res.answer).toBe('the answer');
    expect(res.citations).toHaveLength(1);
    const call = fetchMock.mock.calls[0];
    expect(call[0]).toBe('http://127.0.0.1:8001/synthesize');
    expect((call[1] as RequestInit).method).toBe('POST');
    const headers = (call[1] as RequestInit).headers as Record<string, string>;
    expect(headers['X-Request-ID']).toBe('req-99');
  });

  it('surfaces a non-2xx response as a thrown error', async () => {
    const client = new FusionClient(cfg);
    fetchMock = jest.spyOn(globalThis, 'fetch').mockResolvedValueOnce(jsonResponse({}, 500));
    const err = await client.synthesize({ question: 'q', snippets: [] }).catch((e: unknown) => e);
    expect(err).toBeInstanceOf(Error);
    expect((err as Error).message).toMatch(/HTTP 500/);
    expect(err).not.toBeInstanceOf(FusionUnavailableError);
    expect(err).not.toBeInstanceOf(FusionFailedError);
  });

  it.each([
    [{ detail: { code: 'context_overflow', message: 'fixed text' } }, 'context_overflow'],
    [{ detail: { code: 'inference_failed', message: 'fixed text' } }, 'inference_failed'],
    [{ detail: { code: 'something_new' } }, 'inference_failed'],
    ['not json at all', 'inference_failed'],
  ])('throws FusionFailedError for a 502 with %j (#318)', async (body, code) => {
    const client = new FusionClient(cfg);
    const res =
      typeof body === 'string' ? new Response(body, { status: 502 }) : jsonResponse(body, 502);
    fetchMock = jest.spyOn(globalThis, 'fetch').mockResolvedValueOnce(res);

    const err = await client.synthesize({ question: 'q', snippets: [] }).catch((e: unknown) => e);

    expect(err).toBeInstanceOf(FusionFailedError);
    expect((err as FusionFailedError).code).toBe(code);
    expect((err as Error).message).toBe(`fusion /synthesize returned HTTP 502 (${code})`);
  });

  it('throws FusionUnavailableError when fusion refuses the connection (ECONNREFUSED)', async () => {
    const client = new FusionClient(cfg);
    const refused = fetchFailed(socketError('ECONNREFUSED'));
    fetchMock = jest.spyOn(globalThis, 'fetch').mockRejectedValueOnce(refused);

    const err = await client.synthesize({ question: 'q', snippets: [] }).catch((e: unknown) => e);

    expect(err).toBeInstanceOf(FusionUnavailableError);
    expect((err as Error).message).toContain('ECONNREFUSED');
    expect((err as Error & { cause?: unknown }).cause).toBe(refused);
  });

  it('throws FusionUnavailableError when every address of localhost refuses (AggregateError)', async () => {
    const client = new FusionClient(cfg);
    // What undici throws for `localhost`: it tries ::1 and 127.0.0.1.
    const both = Object.assign(
      new AggregateError([socketError('ECONNREFUSED'), socketError('ECONNREFUSED')]),
      { code: 'ECONNREFUSED' },
    );
    fetchMock = jest.spyOn(globalThis, 'fetch').mockRejectedValueOnce(fetchFailed(both));

    const err = await client.synthesize({ question: 'q', snippets: [] }).catch((e: unknown) => e);

    expect(err).toBeInstanceOf(FusionUnavailableError);
  });

  it('reads an AggregateError without its own code by the errors it holds', async () => {
    const client = new FusionClient(cfg);
    const both = new AggregateError([socketError('ECONNREFUSED'), socketError('ECONNREFUSED')]);
    fetchMock = jest.spyOn(globalThis, 'fetch').mockRejectedValueOnce(fetchFailed(both));

    const err = await client.synthesize({ question: 'q', snippets: [] }).catch((e: unknown) => e);

    expect(err).toBeInstanceOf(FusionUnavailableError);
  });

  it.each([
    ['a reset mid-request', socketError('ECONNRESET')],
    ['a closed socket', socketError('UND_ERR_SOCKET')],
    ['an unknown host', socketError('ENOTFOUND')],
    [
      'a headers timeout',
      Object.assign(new Error('Headers Timeout Error'), {
        name: 'HeadersTimeoutError',
        code: 'UND_ERR_HEADERS_TIMEOUT',
      }),
    ],
    ['no cause at all', undefined],
  ])('leaves "fetch failed" from %s as it is', async (_label, cause) => {
    const client = new FusionClient(cfg);
    const failed = fetchFailed(cause);
    fetchMock = jest.spyOn(globalThis, 'fetch').mockRejectedValueOnce(failed);

    const err = await client.synthesize({ question: 'q', snippets: [] }).catch((e: unknown) => e);

    expect(err).toBe(failed);
    expect(err).not.toBeInstanceOf(FusionUnavailableError);
  });

  it('throws FusionUnavailableError when fusion answers 503, without its body', async () => {
    const client = new FusionClient(cfg);
    fetchMock = jest
      .spyOn(globalThis, 'fetch')
      .mockResolvedValueOnce(jsonResponse({ detail: 'inference at 127.0.0.1:8005 is down' }, 503));

    const err = await client.synthesize({ question: 'q', snippets: [] }).catch((e: unknown) => e);

    expect(err).toBeInstanceOf(FusionUnavailableError);
    expect((err as Error).message).toBe('fusion /synthesize returned HTTP 503');
  });

  it('leaves any other TypeError as it is', async () => {
    const client = new FusionClient(cfg);
    fetchMock = jest.spyOn(globalThis, 'fetch').mockRejectedValueOnce(new TypeError('Invalid URL'));

    const err = await client.synthesize({ question: 'q', snippets: [] }).catch((e: unknown) => e);

    expect(err).toBeInstanceOf(TypeError);
    expect(err).not.toBeInstanceOf(FusionUnavailableError);
  });

  it('synthesizeStream parses SSE frames into FusionStreamChunk events', async () => {
    const client = new FusionClient(cfg);
    const frames = [
      'data: {"type":"token","text":"Hello"}\n\n',
      'data: {"type":"token","text":" world"}\n\n',
      'data: {"type":"done","citations":[{"snippetId":"conf-1","positions":[0]}]}\n\n',
    ];
    const encoder = new TextEncoder();
    const body = new ReadableStream<Uint8Array>({
      start(controller) {
        // Split a frame across two chunks to exercise the line-buffer logic.
        controller.enqueue(encoder.encode(frames[0].slice(0, 10)));
        controller.enqueue(encoder.encode(frames[0].slice(10) + frames[1] + frames[2]));
        controller.close();
      },
    });
    fetchMock = jest
      .spyOn(globalThis, 'fetch')
      .mockResolvedValueOnce(
        new Response(body, { status: 200, headers: { 'content-type': 'text/event-stream' } }),
      );
    const chunks: any[] = [];
    await new Promise<void>((resolve, reject) => {
      client
        .synthesizeStream({ question: 'q', snippets: [] }, 'req-7')
        .subscribe({ next: (c) => chunks.push(c), complete: resolve, error: reject });
    });
    expect(chunks).toHaveLength(3);
    expect(chunks[0]).toEqual({ type: 'token', text: 'Hello' });
    expect(chunks[1]).toEqual({ type: 'token', text: ' world' });
    expect(chunks[2].type).toBe('done');
    expect(chunks[2].citations).toEqual([{ snippetId: 'conf-1', positions: [0] }]);
    const call = fetchMock.mock.calls[0];
    expect(call[0]).toBe('http://127.0.0.1:8001/synthesize/stream');
    expect((call[1] as RequestInit).method).toBe('POST');
    const headers = (call[1] as RequestInit).headers as Record<string, string>;
    expect(headers['X-Request-ID']).toBe('req-7');
    expect(headers['accept']).toBe('text/event-stream');
  });

  it('synthesizeStream surfaces non-2xx as a stream error', async () => {
    const client = new FusionClient(cfg);
    fetchMock = jest.spyOn(globalThis, 'fetch').mockResolvedValueOnce(jsonResponse({}, 500));
    await expect(
      new Promise((_resolve, reject) => {
        client.synthesizeStream({ question: 'q', snippets: [] }).subscribe({
          next: () => {
            /* ignore */
          },
          error: (err) => reject(err),
          complete: () => reject(new Error('should not complete')),
        });
      }),
    ).rejects.toThrow(/HTTP 500/);
  });

  it('synthesizeStream aborts the in-flight fetch when unsubscribed', async () => {
    const client = new FusionClient(cfg);
    let captured: AbortSignal | undefined;
    fetchMock = jest.spyOn(globalThis, 'fetch').mockImplementationOnce((_url, init) => {
      captured = (init as RequestInit).signal as AbortSignal;
      // Return a stream that never closes so we can observe the abort.
      const body = new ReadableStream<Uint8Array>({ start: () => undefined });
      return new Promise<Response>((resolve) => {
        setTimeout(() => resolve(new Response(body, { status: 200 })), 5);
      });
    });
    const sub = client
      .synthesizeStream({ question: 'q', snippets: [] })
      .subscribe({ next: () => undefined });
    // Allow the fetch microtask to attach the signal.
    await new Promise((r) => setTimeout(r, 10));
    sub.unsubscribe();
    expect(captured?.aborted).toBe(true);
  });

  describe('stream time limits', () => {
    const fast: FusionConfig = { ...cfg, streamTimeoutMs: 2000, streamIdleTimeoutMs: 60 };

    it('lets a long answer finish while tokens keep flowing past the idle window', async () => {
      // 8 tokens × 30ms = 240ms total, far beyond the 60ms idle window,
      // but never 60ms of silence — the old fixed cap is what cut these off.
      const steps = Array.from({ length: 8 }, (_, i) => ({
        afterMs: 30,
        frame: tokenFrame(`t${i}`),
      }));
      fetchMock = jest
        .spyOn(globalThis, 'fetch')
        .mockResolvedValueOnce(sse(timedBody([...steps, { afterMs: 30, frame: doneFrame() }])));

      const { chunks, error } = await collect(fast);

      expect(error).toBeUndefined();
      expect(chunks.filter((c) => c.type === 'token')).toHaveLength(8);
      expect(chunks.at(-1)?.type).toBe('done');
    });

    it('does not arm the idle window before the first chunk (queue + prefill)', async () => {
      fetchMock = jest.spyOn(globalThis, 'fetch').mockResolvedValueOnce(
        sse(
          timedBody([
            { afterMs: 150, frame: tokenFrame('late but fine') },
            { afterMs: 10, frame: doneFrame() },
          ]),
        ),
      );

      const { chunks, error } = await collect(fast);

      expect(error).toBeUndefined();
      expect(chunks.map((c) => c.type)).toEqual(['token', 'done']);
    });

    it('errors with a stalled message when the model goes silent mid-answer', async () => {
      fetchMock = jest
        .spyOn(globalThis, 'fetch')
        .mockResolvedValueOnce(sse(timedBody([{ afterMs: 5, frame: tokenFrame('half') }], true)));

      const { chunks, error } = await collect(fast);

      expect(chunks).toEqual([{ type: 'token', text: 'half' }]);
      expect(error?.message).toMatch(/fusion stream stalled: no data for 60ms/);
    });

    it('errors with a ceiling message when streamTimeoutMs is exceeded', async () => {
      const capped: FusionConfig = { ...cfg, streamTimeoutMs: 80, streamIdleTimeoutMs: 1000 };
      const steps = Array.from({ length: 20 }, (_, i) => ({
        afterMs: 20,
        frame: tokenFrame(`t${i}`),
      }));
      fetchMock = jest.spyOn(globalThis, 'fetch').mockResolvedValueOnce(sse(timedBody(steps)));

      const { chunks, error } = await collect(capped);

      expect(chunks.length).toBeGreaterThan(0);
      expect(chunks.length).toBeLessThan(20);
      expect(error?.message).toMatch(/fusion stream exceeded streamTimeoutMs \(80ms\)/);
    });
  });

  describe('a busy model and the deadline (#300)', () => {
    const busy = (headers: Record<string, string> = {}): Response =>
      new Response(
        JSON.stringify({ detail: { code: 'busy', message: 'upstream text', retryAfterS: 45 } }),
        { status: 429, headers: { 'content-type': 'application/json', ...headers } },
      );
    const sentBody = (): { timeoutMs?: unknown } =>
      JSON.parse((fetchMock.mock.calls[0][1] as RequestInit).body as string) as {
        timeoutMs?: unknown;
      };

    it.each([
      [{ 'retry-after': '45' }, 45],
      [{}, undefined],
      [{ 'retry-after': 'soon' }, undefined],
    ])('synthesize throws FusionBusyError for a 429 with %j', async (headers, seconds) => {
      fetchMock = jest.spyOn(globalThis, 'fetch').mockResolvedValueOnce(busy(headers));

      const err = await new FusionClient(cfg)
        .synthesize({ question: 'q', snippets: [] })
        .catch((e: unknown) => e);

      expect(err).toBeInstanceOf(FusionBusyError);
      expect((err as FusionBusyError).retryAfterS).toBe(seconds);
      expect((err as Error).message).not.toContain('upstream text');
    });

    it('synthesizeStream ends with FusionBusyError for a 429', async () => {
      fetchMock = jest
        .spyOn(globalThis, 'fetch')
        .mockResolvedValueOnce(busy({ 'retry-after': '45' }));

      const { chunks, error } = await collect(cfg);

      expect(chunks).toEqual([]);
      expect(error).toBeInstanceOf(FusionBusyError);
      expect((error as FusionBusyError).retryAfterS).toBe(45);
    });

    it.each([
      [120_000, 119_000],
      [1000, 900],
      [2.5, 2],
      [1, 1],
    ])('gives fusion a whole deadline just inside its own (%d ms)', async (limit, sent) => {
      fetchMock = jest
        .spyOn(globalThis, 'fetch')
        .mockResolvedValueOnce(jsonResponse({ answer: 'a', citations: [] }));
      // Only the body matters here: no timer that can fire.
      const timeout = jest
        .spyOn(AbortSignal, 'timeout')
        .mockReturnValue(new AbortController().signal);
      try {
        await new FusionClient({ ...cfg, timeoutMs: limit }).synthesize({
          question: 'q',
          snippets: [],
        });
      } finally {
        timeout.mockRestore();
      }
      expect(sentBody().timeoutMs).toBe(sent);
    });

    it('gives the stream its own, longer deadline', async () => {
      fetchMock = jest
        .spyOn(globalThis, 'fetch')
        .mockResolvedValueOnce(sse(timedBody([{ afterMs: 0, frame: doneFrame() }])));
      await collect({ ...cfg, streamTimeoutMs: 600_000 });
      expect(sentBody().timeoutMs).toBe(599_000);
    });

    it('names every failure once, for chunks and thrown errors alike', () => {
      expect(streamErrorCode('busy')).toBe('fusion_busy');
      expect(streamErrorCode('context_overflow')).toBe('fusion_context_overflow');
      expect(streamErrorCode('inference_failed')).toBe('fusion_error');
      expect(streamErrorCode(undefined)).toBe('fusion_error');
      expect(streamErrorCodeOf(new FusionBusyError(5))).toBe('fusion_busy');
      expect(streamErrorCodeOf(new FusionUnavailableError('down'))).toBe('fusion_unavailable');
      expect(streamErrorCodeOf(new FusionFailedError('x', 'context_overflow'))).toBe(
        'fusion_context_overflow',
      );
      expect(streamErrorCodeOf(new Error('x'))).toBeUndefined();
    });
  });

  it('propagates AbortError as a rejected promise (timeout)', async () => {
    const client = new FusionClient(cfg);
    fetchMock = jest.spyOn(globalThis, 'fetch').mockImplementationOnce(() => {
      const err = new Error('aborted');
      err.name = 'AbortError';
      return Promise.reject(err);
    });
    await expect(client.synthesize({ question: 'q', snippets: [] })).rejects.toThrow(/aborted/);
  });

  it('does not take a timeout for an unavailable fusion', async () => {
    const client = new FusionClient(cfg);
    const timeout = new Error('The operation was aborted due to timeout');
    timeout.name = 'TimeoutError';
    fetchMock = jest.spyOn(globalThis, 'fetch').mockRejectedValueOnce(timeout);

    const err = await client.synthesize({ question: 'q', snippets: [] }).catch((e: unknown) => e);

    expect(err).toBe(timeout);
  });
});
