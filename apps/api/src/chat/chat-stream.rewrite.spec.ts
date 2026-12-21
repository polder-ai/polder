/**
 * ChatStreamService follow-up rewriting (#433): a follow-up in a thread is searched and reranked
 * as the standalone query FollowupRewriteService returns, while fusion and the stored message
 * keep the user's own question. Uses the real ThreadsService on an in-memory database, so the
 * earlier turns come from ThreadsService.followupTurns.
 */

import { Subject } from 'rxjs';
import { ConfigService } from '@nestjs/config';
import { DataSource } from 'typeorm';
import type { FusionStreamChunk, Snippet } from '@polder-ai/shared-types';

import { ChatStreamService } from './chat-stream.service';
import { ThreadsService } from '../threads/threads.service';
import type { FanOutEvent, GatewayService } from '../gateway/gateway.service';
import type { FollowupRewriteService } from '../fusion/followup-rewrite.service';
import type { FusionService } from '../fusion/fusion.service';
import type { RerankService } from '../rerank/rerank.service';
import type { ThreadRelevanceService } from '../threads/thread-relevance.service';
import { createInMemoryDataSource } from '../persistence/test-utils';
import { UserEntity } from '../persistence/entities/user.entity';
import { ThreadEntity } from '../persistence/entities/thread.entity';
import { MessageEntity } from '../persistence/entities/message.entity';

const QUESTION = 'and who signed it?';
const STANDALONE = 'who signed the support contract';

const passthroughRelevance = {
  filter: jest.fn().mockImplementation(async (_q: string, summary?: string) => summary),
} as unknown as ThreadRelevanceService;

function snippet(id: string): Snippet {
  return { id, source: 'confluence', title: id, url: 'http://x', score: 1, text: id, metadata: {} };
}

function threadsSvc(ds: DataSource): ThreadsService {
  const cfg = {
    get: (k: string) =>
      k === 'threads'
        ? { databasePath: ':memory:', lastN: 10, followupContextTurns: 1, autoTitleMaxChars: 60 }
        : undefined,
  } as unknown as ConfigService;
  return new ThreadsService(cfg, ds.getRepository(ThreadEntity), ds.getRepository(MessageEntity));
}

describe('ChatStreamService follow-up rewriting (#433)', () => {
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

  async function run(enabled: boolean, seedTurn = true) {
    const threads = threadsSvc(ds);
    const t = await threads.create('user-a', 't');
    if (seedTurn) {
      await threads.persistMessage({ threadId: t.id, role: 'user', content: 'Who is ACME?' });
      await threads.persistMessage({ threadId: t.id, role: 'error', content: 'fusion_error' });
      await threads.persistMessage({ threadId: t.id, role: 'user', content: 'The contract?' });
      await threads.persistMessage({ threadId: t.id, role: 'assistant', content: 'It covers.' });
    }
    const fanOut$ = new Subject<FanOutEvent>();
    const fusion$ = new Subject<FusionStreamChunk>();
    const gateway = {
      fanOutObservable: jest.fn().mockReturnValue(fanOut$.asObservable()),
    } as unknown as GatewayService;
    const fusion = {
      synthesizeStream: jest.fn().mockReturnValue(fusion$.asObservable()),
    } as unknown as FusionService;
    const rerank = {
      rerank: jest.fn().mockImplementation(async (_q: string, snippets: Snippet[]) => ({
        snippets,
        applied: false,
        latencyMs: null,
      })),
    } as unknown as RerankService;
    const rewrite = {
      enabled,
      searchQuery: jest.fn().mockResolvedValue(STANDALONE),
    } as unknown as FollowupRewriteService & { searchQuery: jest.Mock };
    const svc = new ChatStreamService(
      gateway,
      fusion,
      rerank,
      threads,
      passthroughRelevance,
      undefined,
      undefined,
      undefined,
      rewrite,
    );

    const completed = new Promise<void>((resolve, reject) => {
      svc
        .stream({ question: QUESTION, threadId: t.id }, 'req-1', { userId: 'user-a' })
        .subscribe({ complete: resolve, error: reject });
    });
    await new Promise((r) => setTimeout(r, 30));
    fanOut$.next({
      source: 'confluence',
      phase: 'agent.confluence.done',
      latencyMs: 1,
      snippets: [snippet('conf-1')],
    });
    fanOut$.complete();
    await new Promise((r) => setTimeout(r, 5));
    fusion$.next({ type: 'token', text: 'Signed.' });
    fusion$.next({ type: 'done', citations: [] });
    fusion$.complete();
    await completed;
    const stored = await ds.getRepository(MessageEntity).find({ order: { createdAt: 'ASC' } });
    return { gateway, fusion, rerank, rewrite, stored };
  }

  it('searches and reranks with the standalone query; fusion and the thread keep the question', async () => {
    const { gateway, fusion, rerank, rewrite, stored } = await run(true);

    // Both earlier turns, oldest first; the error row is no turn and the new question is not one.
    expect(rewrite.searchQuery).toHaveBeenCalledWith(
      QUESTION,
      [
        { question: 'Who is ACME?', answer: '' },
        { question: 'The contract?', answer: 'It covers.' },
      ],
      expect.objectContaining({ requestId: 'req-1' }),
    );
    expect((gateway.fanOutObservable as jest.Mock).mock.calls[0][0]).toBe(STANDALONE);
    expect((rerank.rerank as jest.Mock).mock.calls[0][0]).toBe(STANDALONE);
    expect((fusion.synthesizeStream as jest.Mock).mock.calls[0][0]).toBe(QUESTION);
    expect(stored.filter((m) => m.role === 'user').map((m) => m.content)).toEqual([
      'Who is ACME?',
      'The contract?',
      QUESTION,
    ]);
    expect(stored.map((m) => m.content)).not.toContain(STANDALONE);
  });

  it('searches as typed when the switch is off', async () => {
    const { gateway, rewrite } = await run(false);
    expect(rewrite.searchQuery).not.toHaveBeenCalled();
    expect((gateway.fanOutObservable as jest.Mock).mock.calls[0][0]).toBe(QUESTION);
  });

  it('searches as typed in a thread without earlier turns', async () => {
    const { gateway, rewrite } = await run(true, false);
    expect(rewrite.searchQuery).not.toHaveBeenCalled();
    expect((gateway.fanOutObservable as jest.Mock).mock.calls[0][0]).toBe(QUESTION);
  });
});
