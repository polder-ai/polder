/**
 * ChatStreamService persistence tests — drives the streaming flow with a
 * userId in the invocation context and asserts that user + assistant
 * messages are persisted, follow-up turns include the prior assistant
 * answer in threadSummary, and partial assistant content is persisted on
 * cancellation.
 */

import { from, of, Subject } from 'rxjs';
import { ConfigService } from '@nestjs/config';
import { DataSource } from 'typeorm';
import type {
  FusionStreamChunk,
  QuestionFilter,
  Snippet,
  StreamEvent,
} from '@polder-ai/shared-types';

import { answerText } from '../common/answer-texts';
import { ChatStreamService } from './chat-stream.service';
import { ThreadsService } from '../threads/threads.service';
import type { FanOutEvent, GatewayService } from '../gateway/gateway.service';
import type { FollowupRewriteService } from '../fusion/followup-rewrite.service';
import { FusionBusyError } from '../fusion/fusion.client';
import type { FusionService } from '../fusion/fusion.service';
import type { RerankService } from '../rerank/rerank.service';

// Pass-through reranker; tests already use a setTimeout(20)
// barrier between the fan-out completion and the fusion emissions, which
// is enough for the rerank promise to resolve and the fusion stream to be
// subscribed before the test pumps fusion events.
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
import { createInMemoryDataSource } from '../persistence/test-utils';
import { UserEntity } from '../persistence/entities/user.entity';
import { ThreadEntity } from '../persistence/entities/thread.entity';
import { MessageEntity } from '../persistence/entities/message.entity';

function snippet(id: string): Snippet {
  return { id, source: 'confluence', title: id, url: 'http://x', score: 1, text: id, metadata: {} };
}

function buildThreadsSvc(ds: DataSource): ThreadsService {
  const cfg = {
    get: (k: string) =>
      k === 'threads'
        ? {
            databasePath: ':memory:',
            lastN: 10,
            followupContextTurns: 1,
            autoTitleMaxChars: 60,
          }
        : undefined,
  } as unknown as ConfigService;
  return new ThreadsService(cfg, ds.getRepository(ThreadEntity), ds.getRepository(MessageEntity));
}

describe('ChatStreamService threads integration', () => {
  let ds: DataSource;
  beforeEach(async () => {
    ds = await createInMemoryDataSource();
    await ds
      .getRepository(UserEntity)
      .insert({ id: 'user-a', createdAt: Date.now(), lastSeenAt: Date.now() });
  });
  afterEach(async () => {
    await ds.destroy();
  });

  it('persists both user and assistant messages on a fresh thread', async () => {
    const threads = buildThreadsSvc(ds);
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
      threads,
      passthroughRelevance,
    );

    const events: StreamEvent[] = [];
    const stream$ = svc.stream({ question: 'hi' }, 'req-1', { userId: 'user-a' });
    const completed = new Promise<void>((resolve, reject) => {
      stream$.subscribe({ next: (e) => events.push(e), complete: resolve, error: reject });
    });

    // Wait for setup (thread create + user msg persist) to finish before
    // driving gateway events. The setup runs in a microtask chain.
    await new Promise((r) => setTimeout(r, 20));

    fanOut$.next({
      source: 'confluence',
      phase: 'agent.confluence.done',
      latencyMs: 5,
      snippets: [snippet('conf-1')],
    });
    fanOut$.complete();
    // Allow the rerank promise to resolve and subscribe to the fusion stream.
    await new Promise((r) => setTimeout(r, 5));

    fusion$.next({ type: 'token', text: 'Hello ' });
    fusion$.next({ type: 'token', text: 'world' });
    fusion$.next({ type: 'done', citations: [{ snippetId: 'conf-1', positions: [0] }] });
    fusion$.complete();
    await completed;

    const allMessages = await ds.getRepository(MessageEntity).find({ order: { createdAt: 'ASC' } });
    expect(allMessages).toHaveLength(2);
    expect(allMessages[0].role).toBe('user');
    expect(allMessages[0].content).toBe('hi');
    expect(allMessages[1].role).toBe('assistant');
    expect(allMessages[1].content).toBe('Hello world');
    expect(allMessages[1].mode).toBe('local');
    expect(allMessages[1].interrupted).toBe(0);
    expect(allMessages[1].uncited).toBe(0);

    const done = events.find((e): e is Extract<StreamEvent, { type: 'done' }> => e.type === 'done');
    expect(done?.thread).toBeDefined();
    expect(done?.thread?.threadId).toBe(allMessages[0].threadId);
    expect(done?.thread?.messageId).toBe(allMessages[1].id);
  });

  it('feeds prior assistant content as threadSummary on follow-up', async () => {
    const threads = buildThreadsSvc(ds);
    // Pre-seed a thread with a prior turn.
    const t = await threads.create('user-a', 't');
    await threads.persistMessage({
      threadId: t.id,
      role: 'user',
      content: 'first question',
    });
    await threads.persistMessage({
      threadId: t.id,
      role: 'assistant',
      content: 'first answer',
    });

    const fanOut$ = new Subject<FanOutEvent>();
    const fusion$ = new Subject<FusionStreamChunk>();
    const gateway = {
      fanOutObservable: jest.fn().mockReturnValue(fanOut$.asObservable()),
    } as unknown as GatewayService;
    const synthSpy = jest.fn().mockReturnValue(fusion$.asObservable());
    const fusion = { synthesizeStream: synthSpy } as unknown as FusionService;
    const svc = new ChatStreamService(
      gateway,
      fusion,
      passthroughRerank,
      threads,
      passthroughRelevance,
    );

    const completed = new Promise<void>((resolve, reject) => {
      svc
        .stream({ question: 'second question', threadId: t.id }, 'req-2', { userId: 'user-a' })
        .subscribe({
          next: () => undefined,
          complete: resolve,
          error: reject,
        });
    });
    await new Promise((r) => setTimeout(r, 20));

    fanOut$.next({
      source: 'confluence',
      phase: 'agent.confluence.done',
      latencyMs: 1,
      snippets: [snippet('conf-1')],
    });
    fanOut$.complete();
    await new Promise((r) => setTimeout(r, 5));
    fusion$.next({ type: 'token', text: 'second answer' });
    fusion$.next({ type: 'done', citations: [] });
    fusion$.complete();
    await completed;

    expect(synthSpy).toHaveBeenCalled();
    const summaryArg = synthSpy.mock.calls[0][3] as string | undefined;
    expect(summaryArg).toContain('first question');
    expect(summaryArg).toContain('first answer');
  });

  it('sends no threadSummary when the question repeats the previous one (#420)', async () => {
    const threads = buildThreadsSvc(ds);
    // Pre-seed a thread with a prior turn.
    const t = await threads.create('user-a', 't');
    await threads.persistMessage({
      threadId: t.id,
      role: 'user',
      content: 'What is the notice period of the contract?',
    });
    await threads.persistMessage({
      threadId: t.id,
      role: 'assistant',
      content: 'first answer',
    });

    const fanOut$ = new Subject<FanOutEvent>();
    const fusion$ = new Subject<FusionStreamChunk>();
    const gateway = {
      fanOutObservable: jest.fn().mockReturnValue(fanOut$.asObservable()),
    } as unknown as GatewayService;
    const synthSpy = jest.fn().mockReturnValue(fusion$.asObservable());
    const fusion = { synthesizeStream: synthSpy } as unknown as FusionService;
    const svc = new ChatStreamService(
      gateway,
      fusion,
      passthroughRerank,
      threads,
      passthroughRelevance,
    );

    const completed = new Promise<void>((resolve, reject) => {
      svc
        .stream(
          { question: 'what is the notice period of the contract', threadId: t.id },
          'req-3',
          {
            userId: 'user-a',
          },
        )
        .subscribe({
          next: () => undefined,
          complete: resolve,
          error: reject,
        });
    });
    await new Promise((r) => setTimeout(r, 20));

    fanOut$.next({
      source: 'confluence',
      phase: 'agent.confluence.done',
      latencyMs: 1,
      snippets: [snippet('conf-1')],
    });
    fanOut$.complete();
    await new Promise((r) => setTimeout(r, 5));
    fusion$.next({ type: 'token', text: 'second answer' });
    fusion$.next({ type: 'done', citations: [] });
    fusion$.complete();
    await completed;

    expect(synthSpy).toHaveBeenCalled();
    expect(synthSpy.mock.calls[0][3]).toBeUndefined();
  });

  it('persists partial assistant content on cancellation', async () => {
    const threads = buildThreadsSvc(ds);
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
      threads,
      passthroughRelevance,
    );

    const sub = svc.stream({ question: 'q' }, 'req-3', { userId: 'user-a' }).subscribe({
      next: () => undefined,
    });
    await new Promise((r) => setTimeout(r, 20));

    fanOut$.next({
      source: 'confluence',
      phase: 'agent.confluence.done',
      latencyMs: 1,
      snippets: [snippet('conf-1')],
    });
    fanOut$.complete();
    await new Promise((r) => setTimeout(r, 5));
    fusion$.next({ type: 'token', text: 'partial' });
    // Cancel mid-stream by unsubscribing.
    sub.unsubscribe();
    // Give the persist promise a tick.
    await new Promise((r) => setTimeout(r, 30));

    const messages = await ds.getRepository(MessageEntity).find({ order: { createdAt: 'ASC' } });
    expect(messages.length).toBeGreaterThanOrEqual(2);
    const assistant = messages.find((m) => m.role === 'assistant');
    expect(assistant?.content).toBe('partial');
    expect(assistant?.interrupted).toBe(1);
  });

  it('persists a partial answer as interrupted when fusion fails mid-answer', async () => {
    const threads = buildThreadsSvc(ds);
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
      threads,
      passthroughRelevance,
    );

    const events: StreamEvent[] = [];
    const completed = new Promise<void>((resolve, reject) => {
      svc.stream({ question: 'q' }, 'req-4', { userId: 'user-a' }).subscribe({
        next: (e) => events.push(e),
        complete: resolve,
        error: reject,
      });
    });
    await new Promise((r) => setTimeout(r, 20));

    fanOut$.next({
      source: 'confluence',
      phase: 'agent.confluence.done',
      latencyMs: 1,
      snippets: [snippet('conf-1')],
    });
    fanOut$.complete();
    await new Promise((r) => setTimeout(r, 5));
    fusion$.next({ type: 'token', text: 'Up to ' });
    fusion$.next({ type: 'token', text: 'here' });
    fusion$.error(new Error('fusion stream stalled: no data for 30000ms'));
    await completed;

    const done = events.find((e): e is Extract<StreamEvent, { type: 'done' }> => e.type === 'done');
    expect(done?.interrupted).toBe(true);
    expect(done?.thread?.messageId).toBeDefined();

    // The reload path (thread detail DTO) carries the flag and the sources.
    const detail = await threads.detail('user-a', done!.thread!.threadId);
    const assistant = detail.messages.find((m) => m.role === 'assistant');
    expect(assistant?.content).toBe('Up to here');
    expect(assistant?.interrupted).toBe(true);
    expect(assistant?.snippets?.map((s) => s.id)).toEqual(['conf-1']);
    // A complete user message never carries the flag.
    expect(detail.messages.find((m) => m.role === 'user')?.interrupted).toBeUndefined();
  });

  it("persists fusion's uncited flag and returns it on reload (issue #26)", async () => {
    const threads = buildThreadsSvc(ds);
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
      threads,
      passthroughRelevance,
    );

    const events: StreamEvent[] = [];
    const completed = new Promise<void>((resolve, reject) => {
      svc.stream({ question: 'q' }, 'req-5', { userId: 'user-a' }).subscribe({
        next: (e) => events.push(e),
        complete: resolve,
        error: reject,
      });
    });
    await new Promise((r) => setTimeout(r, 20));

    fanOut$.next({
      source: 'confluence',
      phase: 'agent.confluence.done',
      latencyMs: 1,
      snippets: [snippet('conf-1')],
    });
    fanOut$.complete();
    await new Promise((r) => setTimeout(r, 5));
    fusion$.next({ type: 'token', text: 'No source backs this.' });
    fusion$.next({ type: 'done', citations: [], uncited: true });
    fusion$.complete();
    await completed;

    const done = events.find((e): e is Extract<StreamEvent, { type: 'done' }> => e.type === 'done');
    expect(done?.uncited).toBe(true);

    const detail = await threads.detail('user-a', done!.thread!.threadId);
    expect(detail.messages.find((m) => m.role === 'assistant')?.uncited).toBe(true);
    expect(detail.messages.find((m) => m.role === 'user')?.uncited).toBeUndefined();
  });

  describe('a failed answer is recorded in the thread (#389)', () => {
    function harness(threadId?: string) {
      const threads = buildThreadsSvc(ds);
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
        threads,
        passthroughRelevance,
      );
      const events: StreamEvent[] = [];
      const stream$ = svc.stream({ question: 'Which secret question?', threadId }, 'req-f', {
        userId: 'user-a',
      });
      let completed = false;
      let harnessSub: { unsubscribe(): void } | undefined;
      const done = new Promise<void>((resolve, reject) => {
        const sub = stream$.subscribe({
          next: (e) => events.push(e),
          complete: () => {
            completed = true;
            resolve();
          },
          error: reject,
        });
        harnessSub = sub;
      });
      const retrieve = async (): Promise<void> => {
        await new Promise((r) => setTimeout(r, 20));
        fanOut$.next({
          source: 'confluence',
          phase: 'agent.confluence.done',
          latencyMs: 1,
          snippets: [snippet('conf-1')],
        });
        fanOut$.complete();
        await new Promise((r) => setTimeout(r, 5));
      };
      const stored = async (): Promise<Array<[string, string]>> => {
        const rows = await ds.getRepository(MessageEntity).find({ order: { createdAt: 'ASC' } });
        return rows.map((m) => [m.role, m.content]);
      };
      return {
        threads,
        fanOut$,
        fusion$,
        events,
        done,
        retrieve,
        stored,
        isCompleted: () => completed,
        stop: () => harnessSub?.unsubscribe(),
      };
    }

    it('stores the code of fusion_unavailable, never the upstream text, before completing', async () => {
      const h = harness();
      await h.retrieve();
      h.fusion$.error(new Error('connect ECONNREFUSED 192.0.2.1:8001'));
      await h.done;

      const error = h.events.find((e) => e.type === 'error');
      expect(error).toMatchObject({ source: 'fusion', code: 'fusion_unavailable' });
      // The row was stored before the stream completed: a reload right after the error finds it.
      expect(await h.stored()).toEqual([
        ['user', 'Which secret question?'],
        ['error', 'fusion_unavailable'],
      ]);
      const threadId = (error as Extract<StreamEvent, { type: 'error' }>).threadId!;
      const detail = await h.threads.detail('user-a', threadId);
      expect(detail.messages.at(-1)).toMatchObject({
        role: 'error',
        content: 'fusion_unavailable',
      });
    });

    it.each([
      ['context_overflow', 'fusion_context_overflow'],
      ['busy', 'fusion_busy'],
      ['inference_failed', 'fusion_error'],
    ] as const)(
      'stores %s from fusion as %s and completes after the store',
      async (fusionCode, code) => {
        const h = harness();
        await h.retrieve();
        h.fusion$.next({ type: 'error', code: fusionCode, message: 'upstream said something' });
        h.fusion$.complete();
        await h.done;

        expect(h.events.find((e) => e.type === 'error')).toMatchObject({ code });
        expect(await h.stored()).toEqual([
          ['user', 'Which secret question?'],
          ['error', code],
        ]);
      },
    );

    it('keeps a busy question (429) for a retry after a reload, which replaces the turn (#300)', async () => {
      const first = harness();
      await first.retrieve();
      first.fusion$.error(new FusionBusyError(45));
      await first.done;

      const error = first.events.find((e) => e.type === 'error') as Extract<
        StreamEvent,
        { type: 'error' }
      >;
      expect(error).toMatchObject({
        source: 'fusion',
        code: 'fusion_busy',
        message: 'The answer model is busy with other questions. Try again in a moment.',
      });
      // What a reload reads: the question and the code of its failure.
      const reloaded = await first.threads.detail('user-a', error.threadId!);
      expect(reloaded.messages.map((m) => [m.role, m.content])).toEqual([
        ['user', 'Which secret question?'],
        ['error', 'fusion_busy'],
      ]);

      const retry = harness(error.threadId);
      await retry.retrieve();
      retry.fusion$.next({ type: 'token', text: 'The answer.' });
      retry.fusion$.next({ type: 'done', citations: [] });
      retry.fusion$.complete();
      await retry.done;

      const answered = await retry.threads.detail('user-a', error.threadId!);
      expect(answered.messages.map((m) => [m.role, m.content])).toEqual([
        ['user', 'Which secret question?'],
        ['assistant', 'The answer.'],
      ]);
      expect(answered.thread.messageCount).toBe(2);
    });

    it('stores stream_failed when the fan-out fails', async () => {
      const h = harness();
      await new Promise((r) => setTimeout(r, 20));
      h.fanOut$.error(new Error('fan-out broke'));
      await h.done;

      expect(await h.stored()).toEqual([
        ['user', 'Which secret question?'],
        ['error', 'stream_failed'],
      ]);
    });

    it('a retry of the failed question replaces the failed turn instead of storing it twice (#458)', async () => {
      const threads = buildThreadsSvc(ds);
      const thread = await threads.create('user-a');
      await threads.persistMessage({
        threadId: thread.id,
        role: 'user',
        content: 'Which secret question?',
      });
      await new Promise((r) => setTimeout(r, 3));
      await threads.persistMessage({
        threadId: thread.id,
        role: 'error',
        content: 'fusion_unavailable',
      });
      await new Promise((r) => setTimeout(r, 3));

      const fanOut$ = new Subject<FanOutEvent>();
      const gateway = {
        fanOutObservable: jest.fn().mockReturnValue(fanOut$.asObservable()),
      } as unknown as GatewayService;
      const fusion = { synthesizeStream: jest.fn() } as unknown as FusionService;
      const svc = new ChatStreamService(
        gateway,
        fusion,
        passthroughRerank,
        threads,
        passthroughRelevance,
      );
      const finished = new Promise<void>((resolve, reject) =>
        svc
          .stream({ question: 'Which secret question?', threadId: thread.id }, 'req-r', {
            userId: 'user-a',
          })
          .subscribe({ complete: resolve, error: reject }),
      );
      await new Promise((r) => setTimeout(r, 20));
      fanOut$.complete();
      await finished;

      const detail = await threads.detail('user-a', thread.id);
      expect(detail.messages.map((m) => m.role)).toEqual(['user', 'assistant']);
      expect(detail.thread.messageCount).toBe(2);
    });

    it('a stop before the first token stores nothing but the question', async () => {
      const h = harness();
      await h.retrieve();
      h.stop();
      await new Promise((r) => setTimeout(r, 30));

      expect(h.isCompleted()).toBe(false);
      expect(await h.stored()).toEqual([['user', 'Which secret question?']]);
    });

    it('a failure after tokens stays a partial answer, no failure row', async () => {
      const h = harness();
      await h.retrieve();
      h.fusion$.next({ type: 'token', text: 'Half' });
      h.fusion$.error(new Error('stalled'));
      await h.done;

      expect(await h.stored()).toEqual([
        ['user', 'Which secret question?'],
        ['assistant', 'Half'],
      ]);
    });
  });

  describe('a setup that fails (#458)', () => {
    function failingSetup(threads: ThreadsService, threadId: string): Promise<StreamEvent[]> {
      const rewrite = {
        enabled: true,
        searchQuery: jest.fn().mockRejectedValue(new Error('rewrite broke')),
      } as unknown as FollowupRewriteService;
      const svc = new ChatStreamService(
        { fanOutObservable: jest.fn() } as unknown as GatewayService,
        { synthesizeStream: jest.fn() } as unknown as FusionService,
        passthroughRerank,
        threads,
        passthroughRelevance,
        undefined,
        undefined,
        undefined,
        rewrite,
      );
      const events: StreamEvent[] = [];
      return new Promise((resolve, reject) =>
        svc
          .stream({ question: 'And then?', threadId, picks: ['jira'] }, 'req-s', {
            userId: 'user-a',
          })
          .subscribe({
            next: (e) => events.push(e),
            complete: () => resolve(events),
            error: reject,
          }),
      );
    }

    async function seeded(threads: ThreadsService): Promise<string> {
      const thread = await threads.create('user-a');
      await threads.persistMessage({ threadId: thread.id, role: 'user', content: 'First?' });
      await new Promise((r) => setTimeout(r, 3));
      await threads.persistMessage({ threadId: thread.id, role: 'assistant', content: 'Yes.' });
      await new Promise((r) => setTimeout(r, 3));
      return thread.id;
    }

    it('records stream_failed after the stored question, which keeps its options', async () => {
      const threads = buildThreadsSvc(ds);
      const threadId = await seeded(threads);

      const events = await failingSetup(threads, threadId);

      expect(events.at(-1)).toMatchObject({ type: 'error', code: 'stream_failed', threadId });
      const { messages } = await threads.detail('user-a', threadId);
      expect(messages.slice(2)).toEqual([
        expect.objectContaining({ role: 'user', content: 'And then?', ask: { picks: ['jira'] } }),
        expect.objectContaining({ role: 'error', content: 'stream_failed' }),
      ]);
    });

    it('records nothing when the question was not stored', async () => {
      const threads = buildThreadsSvc(ds);
      const threadId = await seeded(threads);
      jest.spyOn(threads, 'dropFailedTurn').mockRejectedValue(new Error('locked'));

      const events = await failingSetup(threads, threadId);

      expect(events.at(-1)).toMatchObject({ type: 'error', code: 'stream_failed' });
      const { messages } = await threads.detail('user-a', threadId);
      expect(messages.map((m) => m.role)).toEqual(['user', 'assistant']);
    });
  });

  describe('question filters (#479)', () => {
    const questionFilter: QuestionFilter = {
      source: 'confluence',
      applied: true,
      dateFrom: '2024-01-01',
      dateTo: '2024-12-31',
      fileTypes: ['pdf'],
    };

    it.each([
      ['a model answer', [snippet('conf-1')], undefined],
      ['a no_results answer', [], 'no_results'],
    ])('sends them with done and returns them on reload: %s', async (_label, found, answerCode) => {
      const threads = buildThreadsSvc(ds);
      const svc = new ChatStreamService(
        {
          fanOutObservable: () =>
            of<FanOutEvent>({
              source: 'confluence',
              phase: 'agent.confluence.done',
              latencyMs: 1,
              snippets: found,
              questionFilter,
            }),
        } as unknown as GatewayService,
        {
          synthesizeStream: () =>
            of<FusionStreamChunk[]>({ type: 'token', text: 'A.' }, { type: 'done', citations: [] }),
        } as unknown as FusionService,
        passthroughRerank,
        threads,
        passthroughRelevance,
      );
      const events: StreamEvent[] = [];
      await new Promise<void>((resolve, reject) =>
        svc
          .stream({ question: 'The PDFs from 2024?' }, 'req-q', { userId: 'user-a' })
          .subscribe({ next: (e) => events.push(e), complete: resolve, error: reject }),
      );

      const done = events.at(-1);
      if (done?.type !== 'done') throw new Error('no done event');
      expect(done.answerCode).toBe(answerCode);
      expect(done.questionFilters).toEqual([questionFilter]);
      const { messages } = await threads.detail('user-a', done.thread!.threadId);
      expect(messages.find((m) => m.role === 'assistant')?.questionFilters).toEqual([
        questionFilter,
      ]);
    });
  });

  describe('a missing source (#537)', () => {
    const NOTES = {
      en: '\n\nNo response from Jira; this answer may be incomplete, and a count or total may be too low.',
      nl: '\n\nGeen antwoord van Jira; dit antwoord kan onvolledig zijn, en een aantal of totaal kan te laag zijn.',
    };

    async function ask(
      chunks: FusionStreamChunk[],
      { found = [snippet('conf-1')], language = 'en' as 'en' | 'nl', request = {} } = {},
    ) {
      const threads = buildThreadsSvc(ds);
      const fanOutObservable = jest.fn(() =>
        of<FanOutEvent[]>(
          { source: 'confluence', phase: 'agent.confluence.done', latencyMs: 1, snippets: found },
          {
            source: 'jira',
            phase: 'agent.jira.skipped',
            latencyMs: 9,
            error: 'jira is unreachable',
            missing: { id: 'jira', displayName: 'Jira issues' },
          },
        ),
      );
      const svc = new ChatStreamService(
        { fanOutObservable } as unknown as GatewayService,
        { synthesizeStream: () => from(chunks) } as unknown as FusionService,
        passthroughRerank,
        threads,
        passthroughRelevance,
        language,
      );
      const events: StreamEvent[] = [];
      await new Promise<void>((resolve, reject) =>
        svc
          .stream({ question: 'How many?', ...request }, 'req-m', { userId: 'user-a' })
          .subscribe({ next: (e) => events.push(e), complete: resolve, error: reject }),
      );
      const done = events.at(-1);
      if (done?.type !== 'done') throw new Error('no done event');
      const { messages } = await threads.detail('user-a', done.thread!.threadId);
      return {
        done,
        text: events.flatMap((e) => (e.type === 'token' ? [e.text] : [])).join(''),
        stored: messages.find((m) => m.role === 'assistant')?.content,
        options: (fanOutObservable.mock.calls as unknown[][])[0]![1] as { picked?: boolean },
      };
    }

    const token: FusionStreamChunk = { type: 'token', text: 'Five.' };

    it.each(['en', 'nl'] as const)('is named under the answer and in the thread: %s', async (l) => {
      const { done, text, stored } = await ask([token, { type: 'done', citations: [] }], {
        language: l,
      });
      expect(text).toBe(`Five.${NOTES[l]}`);
      expect(stored).toBe(text);
      expect(done.missingSources).toEqual(['jira']);
    });

    it('is named under an answer that declines', async () => {
      const { stored } = await ask([token, { type: 'done', citations: [], declined: true }]);
      expect(stored).toBe(`Five.${NOTES.en}`);
    });

    it.each(['en', 'nl'] as const)('is named when nothing was found: %s', async (l) => {
      const { done, text, stored } = await ask([], { found: [], language: l });
      expect(text).toBe(answerText('no_results', l) + NOTES[l]);
      expect(stored).toBe(text);
      expect(done.answerCode).toBe('no_results');
      expect(done.missingSources).toEqual(['jira']);
    });

    it('adds nothing to an interrupted answer, which already says it is incomplete', async () => {
      const { done, stored } = await ask([token, { type: 'error', message: 'stalled' }]);
      expect(done.interrupted).toBe(true);
      expect(stored).toBe('Five.');
    });

    it('waits for the sources the user chose, and only for those', async () => {
      const chunks: FusionStreamChunk[] = [token, { type: 'done', citations: [] }];
      expect((await ask(chunks)).options.picked).toBeUndefined();
      expect((await ask(chunks, { request: { picks: ['jira'] } })).options.picked).toBe(true);
      expect((await ask(chunks, { request: { sources: ['jira'] } })).options.picked).toBe(true);
    });
  });

  describe('identity questions', () => {
    function build(language: 'en' | 'nl') {
      const threads = buildThreadsSvc(ds);
      const gateway = { fanOutObservable: jest.fn() } as unknown as GatewayService;
      const fusion = { synthesizeStream: jest.fn() } as unknown as FusionService;
      const rerank = { rerank: jest.fn() } as unknown as RerankService;
      const relevance = {
        filter: jest.fn(),
      } as unknown as import('../threads/thread-relevance.service').ThreadRelevanceService;
      const svc = new ChatStreamService(gateway, fusion, rerank, threads, relevance, language, {
        name: 'Fien',
        gender: 'neutral',
      });
      return { svc, threads, gateway, fusion, rerank };
    }

    function collect(stream$: ReturnType<ChatStreamService['stream']>): Promise<StreamEvent[]> {
      const events: StreamEvent[] = [];
      return new Promise((resolve, reject) => {
        stream$.subscribe({
          next: (e) => events.push(e),
          complete: () => resolve(events),
          error: reject,
        });
      });
    }

    it.each([
      [
        'en',
        'What is your name?',
        'My name is Fien. I answer questions from your documents and cite the source.',
      ],
      ['nl', 'wie ben je', 'Ik heet Fien. Ik beantwoord vragen uit je documenten en noem de bron.'],
    ] as const)(
      '%s: streams the name as the answer with answerCode identity and persists it',
      async (language, question, text) => {
        const { svc, threads, gateway, fusion, rerank } = build(language);

        const events = await collect(svc.stream({ question }, 'req-id', { userId: 'user-a' }));

        expect(events.map((e) => e.type)).toEqual(['phase', 'token', 'done']);
        expect(events[1]).toEqual({ type: 'token', text });
        const done = events[2] as Extract<StreamEvent, { type: 'done' }>;
        expect(done.answerCode).toBe('identity');
        expect(done.citations).toEqual([]);
        expect(done.snippets).toEqual([]);
        expect(done.uncited).toBeUndefined();
        expect(done.meta.fusionLatencyMs).toBe(0);
        expect(done.thread?.messageId).toBeDefined();
        expect(gateway.fanOutObservable).not.toHaveBeenCalled();
        expect(rerank.rerank).not.toHaveBeenCalled();
        expect(fusion.synthesizeStream).not.toHaveBeenCalled();

        const detail = await threads.detail('user-a', done.thread!.threadId);
        expect(detail.messages.map((m) => [m.role, m.content])).toEqual([
          ['user', question],
          ['assistant', text],
        ]);
        const assistant = detail.messages.find((m) => m.role === 'assistant');
        expect(assistant?.id).toBe(done.thread!.messageId);
        expect(assistant?.citations ?? []).toEqual([]);
        expect(assistant?.uncited).toBeUndefined();
      },
    );

    it('answers without a thread too (no userId)', async () => {
      const { svc } = build('en');

      const events = await collect(svc.stream({ question: 'who are you?' }, 'req-anon'));

      const done = events.find(
        (e): e is Extract<StreamEvent, { type: 'done' }> => e.type === 'done',
      );
      expect(done?.answerCode).toBe('identity');
      expect(done?.thread).toBeUndefined();
    });

    it('reads the name and the language per request (runtime settings)', async () => {
      let language: 'en' | 'nl' = 'en';
      let name = 'Fien';
      const svc = new ChatStreamService(
        { fanOutObservable: jest.fn() } as unknown as GatewayService,
        { synthesizeStream: jest.fn() } as unknown as FusionService,
        { rerank: jest.fn() } as unknown as RerankService,
        buildThreadsSvc(ds),
        {
          filter: jest.fn(),
        } as unknown as import('../threads/thread-relevance.service').ThreadRelevanceService,
        () => language,
        () => ({ name, gender: 'neutral' }),
      );
      const token = async (): Promise<string | undefined> => {
        const events = await collect(svc.stream({ question: 'what is your name' }, 'req'));
        return events.find((e): e is Extract<StreamEvent, { type: 'token' }> => e.type === 'token')
          ?.text;
      };
      expect(await token()).toMatch(/^My name is Fien\./);
      language = 'nl';
      name = 'Bram';
      expect(await token()).toMatch(/^Ik heet Bram\./);
    });
  });
});
