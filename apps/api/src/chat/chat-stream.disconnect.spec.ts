/**
 * POST /api/chat/stream when the client leaves (#513): Stop, a reload, a closed tab.
 *
 * Over a real connection, because the fault was in which `close` event the controller listened
 * to; a spec that unsubscribes by hand cannot see that. The real ChatStreamController,
 * ChatStreamService and ThreadsService on an in-memory database, one snippet from the gateway,
 * and a fusion stub that keeps writing tokens until it is unsubscribed.
 */

import { INestApplication, Logger } from '@nestjs/common';
import { Test } from '@nestjs/testing';
import type { NextFunction, Request, Response } from 'express';
import { from, Observable, of } from 'rxjs';
import { DataSource } from 'typeorm';
import type { FusionStreamChunk, Snippet, StreamEvent } from '@polder-ai/shared-types';

import { AccessPolicyService } from '../access/access-policy.service';
import { threadsOn } from '../ask/project-retrieval.test-utils';
import { openStream, recorded, until } from '../common/stream-client.test-utils';
import type { FusionService } from '../fusion/fusion.service';
import type { FanOutEvent, GatewayService } from '../gateway/gateway.service';
import { MessageEntity } from '../persistence/entities/message.entity';
import { UserEntity } from '../persistence/entities/user.entity';
import { createInMemoryDataSource } from '../persistence/test-utils';
import { ProjectsService } from '../projects/projects.service';
import type { RerankService } from '../rerank/rerank.service';
import type { ThreadRelevanceService } from '../threads/thread-relevance.service';

import { ChatStreamController } from './chat-stream.controller';
import { ChatStreamService } from './chat-stream.service';

const USER_ID = 'user-a';
const PATH = '/api/chat/stream';
const BODY = { question: 'What does the policy say?' };
const SNIPPET: Snippet = {
  id: 'wiki-1',
  source: 'confluence',
  title: 'Policy',
  url: 'https://wiki.example.test/policy',
  score: 1,
  text: 'The policy text.',
  metadata: {},
};
const ANSWER = 'The policy says so [wiki-1].';

const passthroughRerank = {
  rerank: async (_q: string, snippets: Snippet[]) => ({
    snippets,
    applied: false,
    latencyMs: null,
    fallbackReason: 'disabled',
  }),
} as unknown as RerankService;

const passthroughRelevance = {
  filter: async (_q: string, summary?: string) => summary,
} as unknown as ThreadRelevanceService;

function fakeSession(req: Request, _res: Response, next: NextFunction): void {
  (req as Request & { userId?: string }).userId = USER_ID;
  next();
}

describe('POST /api/chat/stream — the client leaves (#513)', () => {
  let ds: DataSource;
  let app: INestApplication;
  let forRequest: jest.Mock;
  let fusionStream: jest.Mock;
  /** The tokens the fusion stub wrote. */
  let produced: string[];
  let log: string[];
  let timer: NodeJS.Timeout | undefined;

  beforeEach(async () => {
    jest.spyOn(Logger.prototype, 'log').mockImplementation(() => undefined);
    jest.spyOn(Logger.prototype, 'warn').mockImplementation(() => undefined);
    ds = await createInMemoryDataSource();
    await ds.getRepository(UserEntity).insert({ id: USER_ID, createdAt: 1, lastSeenAt: 1 });
    forRequest = jest.fn().mockResolvedValue({ features: {} });
    produced = [];
    log = [];
    fusionStream = jest.fn(() =>
      recorded<FusionStreamChunk>(log, (subscriber) => {
        timer = setInterval(() => {
          produced.push(`word${produced.length} `);
          subscriber.next({ type: 'token', text: produced[produced.length - 1] });
        }, 10);
        subscriber.add(() => clearInterval(timer));
      }),
    );
  });

  afterEach(async () => {
    clearInterval(timer);
    await app?.close();
    jest.restoreAllMocks();
    if (ds?.isInitialized) await ds.destroy();
  });

  async function boot(chat?: { stream: () => Observable<StreamEvent> }): Promise<void> {
    const gateway = {
      fanOutObservable: () =>
        of<FanOutEvent>({
          phase: 'agent.confluence.done',
          source: 'confluence',
          snippets: [SNIPPET],
          latencyMs: 1,
        }),
    } as unknown as GatewayService;
    const policy = {
      forRequest,
      assertFeature: () => undefined,
      agentIds: () => ['confluence'],
      resolveSources: () => ['confluence'],
    };
    const moduleRef = await Test.createTestingModule({
      controllers: [ChatStreamController],
      providers: [
        {
          provide: ChatStreamService,
          useValue:
            chat ??
            new ChatStreamService(
              gateway,
              { synthesizeStream: fusionStream } as unknown as FusionService,
              passthroughRerank,
              threadsOn(ds),
              passthroughRelevance,
            ),
        },
        { provide: AccessPolicyService, useValue: policy },
        { provide: ProjectsService, useValue: {} },
      ],
    }).compile();
    app = moduleRef.createNestApplication({ logger: false });
    app.use(fakeSession);
    await app.listen(0, '127.0.0.1');
  }

  const messages = (role: MessageEntity['role']): Promise<MessageEntity[]> =>
    ds.getRepository(MessageEntity).findBy({ role });

  it('ends the model call and keeps the partial answer when the client leaves mid-answer', async () => {
    await boot();
    const client = openStream(app, PATH, BODY);
    await until('the first token', () => client.text().includes('event: token'));
    expect(log).toEqual(['subscribed']);

    client.leave();

    await until('the fusion stream to be ended', () => log.includes('teardown'));
    const signal = (fusionStream.mock.calls[0] as unknown[])[4] as AbortSignal;
    expect(signal.aborted).toBe(true);
    await until('the partial answer', async () => (await messages('assistant')).length > 0);
    const [row, ...others] = await messages('assistant');
    expect(others).toEqual([]);
    expect(row.interrupted).toBe(1);
    expect(row.content).toBe(produced.join(''));
    // A stop is no failure (#389).
    expect(await messages('error')).toEqual([]);
  });

  it('ends the answer of a client that left before the stream started', async () => {
    let release: () => void = () => undefined;
    let response: Response | undefined;
    forRequest.mockImplementation((req: Request) => {
      response = req.res;
      return new Promise((resolve) => (release = () => resolve({ features: {} })));
    });
    await boot({ stream: () => recorded<StreamEvent>(log, () => undefined) });
    const client = openStream(app, PATH, BODY);
    await until('the policy check', () => response !== undefined);

    client.leave();
    await until('the server to notice', () => response?.destroyed === true);
    expect(log).toEqual([]);
    release();

    await until('the answer to be ended', () => log.includes('teardown'));
    expect(log).toEqual(['subscribed', 'teardown']);
  });

  it('stores a finished answer once and not as interrupted', async () => {
    const chunks: FusionStreamChunk[] = [
      { type: 'token', text: ANSWER },
      { type: 'done', citations: [{ snippetId: SNIPPET.id, positions: [19] }] },
    ];
    fusionStream.mockReturnValue(from(chunks));
    await boot();
    const client = openStream(app, PATH, BODY);
    await until('the end of the response', () => client.ended());

    expect(client.text()).toMatch(/event: done\ndata: [^\n]+\n\n$/);
    const rows = await messages('assistant');
    expect(rows.map((r) => [r.content, r.interrupted])).toEqual([[ANSWER, 0]]);
  });

  it('leaves the stream alone until it completes while the client stays', async () => {
    let finish: () => void = () => undefined;
    await boot({
      stream: () =>
        recorded<StreamEvent>(log, (subscriber) => {
          subscriber.next({ type: 'token', text: ANSWER });
          finish = () => {
            log.push('complete');
            subscriber.complete();
          };
        }),
    });
    const client = openStream(app, PATH, BODY);
    await until('the first token', () => client.text().includes('event: token'));
    finish();
    await until('the end of the response', () => client.ended());
    expect(log).toEqual(['subscribed', 'complete', 'teardown']);
  });
});
