/**
 * Unit tests for ChatStreamService — the orchestration layer behind
 * the SSE controller. Uses RxJS Subjects to drive synthetic gateway
 * and fusion event sequences and asserts the resulting StreamEvent flow.
 */

import { Subject, of, throwError } from 'rxjs';
import type { FusionStreamChunk, Snippet, StreamEvent } from '@polder-ai/shared-types';

import { ChatStreamService } from './chat-stream.service';
import { FUSION_CONTEXT_OVERFLOW_MESSAGE } from '../fusion/fusion.client';
import type { FanOutEvent, GatewayService } from '../gateway/gateway.service';
import type { FusionService } from '../fusion/fusion.service';
import type { RerankService } from '../rerank/rerank.service';
import type { ThreadsService } from '../threads/threads.service';

const noopThreads = {
  getOwned: jest.fn(),
  buildThreadSummary: jest.fn().mockResolvedValue(undefined),
  create: jest.fn(),
  persistMessage: jest.fn().mockResolvedValue({ id: 'm-1' }),
  deriveTitle: jest.fn().mockReturnValue('t'),
} as unknown as ThreadsService;

// A pass-through reranker keeps the test orchestration close to
// the pre-rerank flow. Tests must `await flushMicrotasks()` between the
// fan-out completion and the first fusion-stream emission so the rerank
// promise has resolved and the fusion subscription is in place.
const passthroughRerank = {
  rerank: jest.fn().mockImplementation(async (_q: string, snippets) => ({
    snippets,
    applied: false,
    latencyMs: null,
    fallbackReason: 'disabled',
  })),
} as unknown as RerankService;

// Pass-through relevance gate (always keep the summary).
const passthroughRelevance = {
  filter: jest.fn().mockImplementation(async (_q: string, summary?: string) => summary),
} as unknown as import('../threads/thread-relevance.service').ThreadRelevanceService;

async function flushMicrotasks(): Promise<void> {
  // Two ticks: one to resolve the rerank promise, one for the .then() body
  // (which subscribes to the fusion stream) to actually run.
  await Promise.resolve();
  await Promise.resolve();
}

function snippet(id: string): Snippet {
  return { id, source: 'confluence', title: id, url: 'http://x', score: 1, text: id, metadata: {} };
}

describe('ChatStreamService.stream', () => {
  it('emits gateway.start, per-agent transitions, fusion.start, tokens and done', async () => {
    const fanOut$ = new Subject<FanOutEvent>();
    const fusion$ = new Subject<FusionStreamChunk>();

    const gateway = {
      fanOutObservable: jest.fn().mockReturnValue(fanOut$.asObservable()),
    } as unknown as GatewayService;
    const fusion = {
      synthesizeStream: jest.fn().mockReturnValue(fusion$.asObservable()),
    } as unknown as FusionService;
    const svc = new ChatStreamService(
      gateway,
      fusion,
      passthroughRerank,
      noopThreads,
      passthroughRelevance,
    );

    const events: StreamEvent[] = [];
    const completed = new Promise<void>((resolve, reject) => {
      svc.stream({ question: 'q' }, 'req-1').subscribe({
        next: (e) => events.push(e),
        complete: resolve,
        error: reject,
      });
    });

    // Drive gateway events.
    fanOut$.next({ source: 'confluence', phase: 'agent.confluence.fetching' });
    fanOut$.next({ source: 'jira', phase: 'agent.jira.fetching' });
    fanOut$.next({ source: 'filesystem', phase: 'agent.filesystem.fetching' });
    fanOut$.next({
      source: 'confluence',
      phase: 'agent.confluence.done',
      latencyMs: 12,
      snippets: [snippet('conf-1')],
    });
    fanOut$.next({
      source: 'jira',
      phase: 'agent.jira.skipped',
      latencyMs: 30,
      error: 'connection refused',
    });
    fanOut$.next({
      source: 'filesystem',
      phase: 'agent.filesystem.done',
      latencyMs: 18,
      snippets: [snippet('fs-0')],
    });
    fanOut$.complete();
    // Wait for rerank.then() to subscribe to the fusion stream.
    await flushMicrotasks();

    // Drive fusion events.
    fusion$.next({ type: 'token', text: 'Hello' });
    fusion$.next({ type: 'token', text: ' world' });
    fusion$.next({
      type: 'done',
      citations: [{ snippetId: 'conf-1', positions: [0] }],
    });
    fusion$.complete();

    await completed;

    // First event = gateway.start.
    expect(events[0]).toEqual({ type: 'phase', phase: 'gateway.start', meta: {} });
    // fetching phases for all three agents present.
    const phases = events
      .filter((e): e is Extract<StreamEvent, { type: 'phase' }> => e.type === 'phase')
      .map((e) => e.phase);
    expect(phases).toEqual(
      expect.arrayContaining([
        'gateway.start',
        'agent.confluence.fetching',
        'agent.jira.fetching',
        'agent.filesystem.fetching',
        'agent.confluence.done',
        'agent.jira.skipped',
        'agent.filesystem.done',
        'fusion.start',
        'fusion.streaming',
      ]),
    );
    // jira.skipped meta carries the reason.
    const jiraSkipped = events.find(
      (e): e is Extract<StreamEvent, { type: 'phase' }> =>
        e.type === 'phase' && e.phase === 'agent.jira.skipped',
    );
    expect(jiraSkipped?.meta?.['reason']).toMatch(/connection refused/);
    // Tokens were forwarded.
    const tokens = events.filter(
      (e): e is Extract<StreamEvent, { type: 'token' }> => e.type === 'token',
    );
    expect(tokens.map((t) => t.text).join('')).toBe('Hello world');
    // Last event is done with full meta.
    const last = events[events.length - 1];
    if (last.type !== 'done') throw new Error('expected done as last event');
    expect(last.citations).toEqual([{ snippetId: 'conf-1', positions: [0] }]);
    expect(last.snippets).toHaveLength(2);
    expect(last.meta.requestId).toBe('req-1');
    expect(last.meta.agentLatencies['confluence']).toBe(12);
    expect(last.meta.agentErrors?.['jira']).toMatch(/connection refused/);
    expect(last.interrupted).toBeUndefined();
    expect(last.answerCode).toBeUndefined();
    expect(last.uncited).toBeUndefined();
  });

  it('falls back to the no_results answer when no snippets are produced', async () => {
    const fanOut$ = new Subject<FanOutEvent>();
    const gateway = {
      fanOutObservable: jest.fn().mockReturnValue(fanOut$.asObservable()),
    } as unknown as GatewayService;
    const fusion = {
      synthesizeStream: jest.fn(),
    } as unknown as FusionService;
    const svc = new ChatStreamService(
      gateway,
      fusion,
      passthroughRerank,
      noopThreads,
      passthroughRelevance,
    );

    const events: StreamEvent[] = [];
    const completed = new Promise<void>((resolve, reject) => {
      svc.stream({ question: 'q' }, 'req-2').subscribe({
        next: (e) => events.push(e),
        complete: resolve,
        error: reject,
      });
    });

    fanOut$.next({ source: 'confluence', phase: 'agent.confluence.fetching' });
    fanOut$.next({
      source: 'confluence',
      phase: 'agent.confluence.skipped',
      latencyMs: 5,
      error: 'timeout',
    });
    fanOut$.complete();

    await completed;

    expect(fusion.synthesizeStream).not.toHaveBeenCalled();
    const last = events[events.length - 1];
    if (last.type !== 'done') throw new Error('expected done event');
    expect(last.citations).toEqual([]);
    expect(last.snippets).toEqual([]);
    expect(last.answerCode).toBe('no_results');
    // The gateway's own answer is never uncited (issue #26).
    expect(last.uncited).toBeUndefined();
    // Fallback answer arrived as a single token.
    const tokens = events.filter(
      (e): e is Extract<StreamEvent, { type: 'token' }> => e.type === 'token',
    );
    expect(tokens.map((t) => t.text).join('')).toBe('No information found in the sources.');
    // A non-fatal gateway-sourced error precedes the fallback so the web
    // app can render a "no sources reached" treatment.
    const errors = events.filter(
      (e): e is Extract<StreamEvent, { type: 'error' }> => e.type === 'error',
    );
    expect(errors).toHaveLength(1);
    expect(errors[0].source).toBe('gateway');
    expect(errors[0].code).toBe('no_sources_reached');
    expect(errors[0].message).toMatch(/No sources reached/);
    // Order: gateway error must arrive before the token + done.
    const errorIdx = events.findIndex((e) => e.type === 'error');
    const tokenIdx = events.findIndex((e) => e.type === 'token');
    const doneIdx = events.findIndex((e) => e.type === 'done');
    expect(errorIdx).toBeLessThan(tokenIdx);
    expect(tokenIdx).toBeLessThan(doneIdx);
  });

  it('streams the no_results answer in the configured language, answerCode unchanged', async () => {
    const gateway = {
      fanOutObservable: jest.fn().mockReturnValue(of()),
    } as unknown as GatewayService;
    const fusion = { synthesizeStream: jest.fn() } as unknown as FusionService;
    const persistMessage = jest.fn().mockResolvedValue({ id: 'm-1' });
    const threads = {
      ...noopThreads,
      create: jest.fn().mockResolvedValue({ id: 't-1' }),
      persistMessage,
    } as unknown as ThreadsService;
    const svc = new ChatStreamService(
      gateway,
      fusion,
      passthroughRerank,
      threads,
      passthroughRelevance,
      'nl',
    );

    const events: StreamEvent[] = [];
    await new Promise<void>((resolve, reject) => {
      svc.stream({ question: 'q' }, 'req-nl', { userId: 'u-1' }).subscribe({
        next: (e) => events.push(e),
        complete: resolve,
        error: reject,
      });
    });

    const tokens = events.filter(
      (e): e is Extract<StreamEvent, { type: 'token' }> => e.type === 'token',
    );
    expect(tokens.map((t) => t.text).join('')).toBe('Geen informatie gevonden in de bronnen.');
    const last = events[events.length - 1];
    if (last.type !== 'done') throw new Error('expected done event');
    expect(last.answerCode).toBe('no_results');
    expect(persistMessage).toHaveBeenLastCalledWith(
      expect.objectContaining({
        role: 'assistant',
        content: 'Geen informatie gevonden in de bronnen.',
      }),
    );
  });
  it('emits a fusion-sourced error event when the fusion stream fails', async () => {
    const gateway = {
      fanOutObservable: jest.fn().mockReturnValue(
        of({
          source: 'confluence',
          phase: 'agent.confluence.done',
          latencyMs: 5,
          snippets: [snippet('conf-1')],
        } as FanOutEvent),
      ),
    } as unknown as GatewayService;
    const fusion = {
      synthesizeStream: jest.fn().mockReturnValue(throwError(() => new Error('boom'))),
    } as unknown as FusionService;
    const svc = new ChatStreamService(
      gateway,
      fusion,
      passthroughRerank,
      noopThreads,
      passthroughRelevance,
    );

    const events: StreamEvent[] = [];
    await new Promise<void>((resolve, reject) => {
      svc.stream({ question: 'q' }, 'req-3').subscribe({
        next: (e) => events.push(e),
        complete: resolve,
        error: reject,
      });
    });

    const fatal = events.find(
      (e): e is Extract<StreamEvent, { type: 'error' }> => e.type === 'error',
    );
    expect(fatal).toBeDefined();
    expect(fatal?.source).toBe('fusion');
    expect(fatal?.code).toBe('fusion_unavailable');
    expect(fatal?.message).toMatch(/boom/);
  });

  it('ends with a fatal stream_failed error when the fan-out itself fails', async () => {
    const gateway = {
      fanOutObservable: jest.fn().mockReturnValue(throwError(() => new Error('fan-out exploded'))),
    } as unknown as GatewayService;
    const fusion = { synthesizeStream: jest.fn() } as unknown as FusionService;
    const svc = new ChatStreamService(
      gateway,
      fusion,
      passthroughRerank,
      noopThreads,
      passthroughRelevance,
    );

    const events: StreamEvent[] = [];
    await new Promise<void>((resolve, reject) => {
      svc.stream({ question: 'q' }, 'req-7').subscribe({
        next: (e) => events.push(e),
        complete: resolve,
        error: reject,
      });
    });

    const last = events[events.length - 1];
    expect(last).toEqual({
      type: 'error',
      source: 'fatal',
      code: 'stream_failed',
      message: 'fan-out exploded',
    });
    expect(fusion.synthesizeStream).not.toHaveBeenCalled();
  });

  it('fans out to the resolved ctx.sources, not the requested ones (roles and permissions)', () => {
    const gateway = {
      fanOutObservable: jest.fn().mockReturnValue(new Subject<FanOutEvent>().asObservable()),
    } as unknown as GatewayService;
    const fusion = { synthesizeStream: jest.fn() } as unknown as FusionService;
    const svc = new ChatStreamService(
      gateway,
      fusion,
      passthroughRerank,
      noopThreads,
      passthroughRelevance,
    );

    const sub = svc
      .stream({ question: 'q', sources: ['jira'] }, 'req-5', { sources: ['filesystem'] })
      .subscribe();
    sub.unsubscribe();

    expect(gateway.fanOutObservable).toHaveBeenCalledWith(
      'q',
      expect.objectContaining({ sources: ['filesystem'] }),
    );
  });

  it('falls back to req.sources without ctx.sources (legacy / test path)', () => {
    const gateway = {
      fanOutObservable: jest.fn().mockReturnValue(new Subject<FanOutEvent>().asObservable()),
    } as unknown as GatewayService;
    const fusion = { synthesizeStream: jest.fn() } as unknown as FusionService;
    const svc = new ChatStreamService(
      gateway,
      fusion,
      passthroughRerank,
      noopThreads,
      passthroughRelevance,
    );

    svc
      .stream({ question: 'q', sources: ['jira'] }, 'req-6')
      .subscribe()
      .unsubscribe();

    expect(gateway.fanOutObservable).toHaveBeenCalledWith(
      'q',
      expect.objectContaining({ sources: ['jira'] }),
    );
  });

  describe('fusion failure after tokens arrived', () => {
    function setup() {
      const fusion$ = new Subject<FusionStreamChunk>();
      const gateway = {
        fanOutObservable: jest.fn().mockReturnValue(
          of({
            source: 'confluence',
            phase: 'agent.confluence.done',
            latencyMs: 5,
            snippets: [snippet('conf-1')],
          } as FanOutEvent),
        ),
      } as unknown as GatewayService;
      const fusion = {
        synthesizeStream: jest.fn().mockReturnValue(fusion$.asObservable()),
      } as unknown as FusionService;
      const svc = new ChatStreamService(
        gateway,
        fusion,
        passthroughRerank,
        noopThreads,
        passthroughRelevance,
      );
      const events: StreamEvent[] = [];
      const completed = new Promise<void>((resolve, reject) => {
        svc.stream({ question: 'q' }, 'req-4').subscribe({
          next: (e) => events.push(e),
          complete: resolve,
          error: reject,
        });
      });
      return { fusion$, events, completed };
    }

    function expectInterruptedDone(events: StreamEvent[]): void {
      // Not fatal: no error event, so the web app keeps the text it already showed.
      expect(events.some((e) => e.type === 'error')).toBe(false);
      const tokens = events.filter(
        (e): e is Extract<StreamEvent, { type: 'token' }> => e.type === 'token',
      );
      expect(tokens.map((t) => t.text).join('')).toBe('A partial answer');
      const last = events[events.length - 1];
      if (last.type !== 'done') throw new Error('expected done as last event');
      expect(last.interrupted).toBe(true);
      expect(last.citations).toEqual([]);
      // Sources stay available for the partial answer.
      expect(last.snippets.map((s) => s.id)).toEqual(['conf-1']);
    }

    it('ends with an interrupted done when the fusion stream errors (e.g. timeout)', async () => {
      const { fusion$, events, completed } = setup();
      await flushMicrotasks();

      fusion$.next({ type: 'token', text: 'A partial' });
      fusion$.next({ type: 'token', text: ' answer' });
      fusion$.error(new Error('fusion stream exceeded streamTimeoutMs (600000ms)'));
      await completed;

      expectInterruptedDone(events);
    });

    it('treats a fusion-side error chunk mid-answer as an interruption', async () => {
      const { fusion$, events, completed } = setup();
      await flushMicrotasks();

      fusion$.next({ type: 'token', text: 'A partial' });
      fusion$.next({ type: 'token', text: ' answer' });
      fusion$.next({ type: 'error', message: 'inference server went away' });
      fusion$.complete();
      await completed;

      expectInterruptedDone(events);
    });

    it('keeps a fusion error chunk before any token fatal', async () => {
      const { fusion$, events, completed } = setup();
      await flushMicrotasks();

      fusion$.next({ type: 'error', message: 'Fusion model not found' });
      fusion$.complete();
      await completed;

      const err = events.find(
        (e): e is Extract<StreamEvent, { type: 'error' }> => e.type === 'error',
      );
      expect(err?.source).toBe('fusion');
      expect(err?.code).toBe('fusion_error');
      expect(err?.message).toMatch(/Fusion model not found/);
    });

    it('reports a context overflow with its own code and the gateway text (#318)', async () => {
      const { fusion$, events, completed } = setup();
      await flushMicrotasks();

      fusion$.next({ type: 'error', code: 'context_overflow', message: 'from fusion' });
      fusion$.complete();
      await completed;

      const err = events.find(
        (e): e is Extract<StreamEvent, { type: 'error' }> => e.type === 'error',
      );
      expect(err?.source).toBe('fusion');
      expect(err?.code).toBe('fusion_context_overflow');
      expect(err?.message).toBe(FUSION_CONTEXT_OVERFLOW_MESSAGE);
      expect(events.some((e) => e.type === 'token')).toBe(false);
    });

    it.each([
      [
        'fusion_error',
        (f: Subject<FusionStreamChunk>) => {
          f.next({ type: 'error', code: 'inference_failed', message: 'no answer' });
          f.complete();
        },
      ],
      ['fusion_unavailable', (f: Subject<FusionStreamChunk>) => f.error(new Error('refused'))],
    ])(
      'ends a %s before any token without an empty answer, naming the thread',
      async (code, fail) => {
        const fusion$ = new Subject<FusionStreamChunk>();
        const gateway = {
          fanOutObservable: jest.fn().mockReturnValue(
            of({
              source: 'confluence',
              phase: 'agent.confluence.done',
              latencyMs: 5,
              snippets: [snippet('conf-1')],
            } as FanOutEvent),
          ),
        } as unknown as GatewayService;
        const synthesizeStream = jest.fn().mockReturnValue(fusion$.asObservable());
        const fusion = { synthesizeStream } as unknown as FusionService;
        const persistMessage = jest.fn().mockResolvedValue({ id: 'm-1' });
        const threads = {
          ...noopThreads,
          create: jest.fn().mockResolvedValue({ id: 't-1' }),
          persistMessage,
        } as unknown as ThreadsService;
        const svc = new ChatStreamService(
          gateway,
          fusion,
          passthroughRerank,
          threads,
          passthroughRelevance,
        );
        const events: StreamEvent[] = [];
        const completed = new Promise<void>((resolve, reject) => {
          svc.stream({ question: 'q' }, 'req-5', { userId: 'u-1' }).subscribe({
            next: (e) => events.push(e),
            complete: resolve,
            error: reject,
          });
        });
        // Thread setup and the fan-out run first; wait until fusion is subscribed.
        for (let i = 0; i < 20 && synthesizeStream.mock.calls.length === 0; i++) {
          await flushMicrotasks();
        }
        expect(synthesizeStream).toHaveBeenCalledTimes(1);

        fail(fusion$);
        await completed;

        // The question was stored in a new thread: the error names it, as `done` would have.
        expect(events[events.length - 1]).toMatchObject({ type: 'error', code, threadId: 't-1' });
        expect(events.some((e) => e.type === 'done')).toBe(false);
        expect(persistMessage).not.toHaveBeenCalledWith(
          expect.objectContaining({ role: 'assistant' }),
        );
      },
    );
  });

  describe('uncited answers (issue #26)', () => {
    async function run(chunks: FusionStreamChunk[], error?: Error): Promise<StreamEvent[]> {
      const fusion$ = new Subject<FusionStreamChunk>();
      const gateway = {
        fanOutObservable: jest.fn().mockReturnValue(
          of({
            source: 'confluence',
            phase: 'agent.confluence.done',
            latencyMs: 5,
            snippets: [snippet('conf-1')],
          } as FanOutEvent),
        ),
      } as unknown as GatewayService;
      const fusion = {
        synthesizeStream: jest.fn().mockReturnValue(fusion$.asObservable()),
      } as unknown as FusionService;
      const persistMessage = jest.fn().mockResolvedValue({ id: 'm-1' });
      const threads = { ...noopThreads, persistMessage } as unknown as ThreadsService;
      const svc = new ChatStreamService(
        gateway,
        fusion,
        passthroughRerank,
        threads,
        passthroughRelevance,
      );
      const events: StreamEvent[] = [];
      const completed = new Promise<void>((resolve, reject) => {
        svc.stream({ question: 'q' }, 'req-u').subscribe({
          next: (e) => events.push(e),
          complete: resolve,
          error: reject,
        });
      });
      await flushMicrotasks();
      for (const chunk of chunks) fusion$.next(chunk);
      if (error) fusion$.error(error);
      else fusion$.complete();
      await completed;
      return events;
    }

    function lastDone(events: StreamEvent[]): Extract<StreamEvent, { type: 'done' }> {
      const last = events[events.length - 1];
      if (last.type !== 'done') throw new Error('expected done as last event');
      return last;
    }

    it('passes uncited: true from the fusion done chunk through to the done event', async () => {
      const events = await run([
        { type: 'token', text: 'An answer without a source.' },
        { type: 'done', citations: [], uncited: true },
      ]);
      const done = lastDone(events);
      expect(done.uncited).toBe(true);
      expect(done.citations).toEqual([]);
      expect(done.answerCode).toBeUndefined();
    });

    it.each([
      [
        'false',
        { type: 'done', citations: [{ snippetId: 'conf-1', positions: [0] }], uncited: false },
      ],
      ['absent (older fusion)', { type: 'done', citations: [] }],
    ] as [string, FusionStreamChunk][])(
      'leaves uncited out when fusion sends it %s',
      async (_label, chunk) => {
        const events = await run([{ type: 'token', text: 'An answer.' }, chunk]);
        expect(lastDone(events).uncited).toBeUndefined();
      },
    );

    it('marks a partial answer interrupted, not uncited', async () => {
      const events = await run([
        { type: 'token', text: 'A partial' },
        { type: 'done', citations: [], uncited: true },
        { type: 'error', message: 'inference server went away' },
      ]);
      const done = lastDone(events);
      expect(done.interrupted).toBe(true);
      expect(done.uncited).toBeUndefined();
    });
  });
});
