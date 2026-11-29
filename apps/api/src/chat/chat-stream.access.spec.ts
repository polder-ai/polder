/**
 * POST /api/chat/stream under roles and permissions, flag on and off.
 *
 * A real Nest application: the real ChatStreamController, ChatStreamService
 * and ThreadsService on an in-memory database, the real AccessPolicyService
 * on that same database, a mocked gateway (it records the fan-out sources
 * and completes without snippets, so the stream ends with the no-results
 * answer). A middleware stands in for the AuthGuard and IdentityMiddleware.
 *
 * What it pins down: a refusal is the AccessDeniedBody as a JSON 403 sent
 * before any SSE header, and nothing was stored — no thread, no message, no
 * fan-out.
 */

import { INestApplication, Logger } from '@nestjs/common';
import { ConfigService } from '@nestjs/config';
import { Test } from '@nestjs/testing';
import type { NextFunction, Request, Response } from 'express';
import { EMPTY } from 'rxjs';
import request from 'supertest';
import { DataSource } from 'typeorm';
import type { AgentSource, Snippet } from '@polder-ai/shared-types';

import { AccessPolicyService } from '../access/access-policy.service';
import {
  ACTOR,
  REQUIRED_GROUP,
  accessHarness,
  customRole,
  testSettings,
} from '../access/access.test-utils';
import type { FusionService } from '../fusion/fusion.service';
import type { GatewayService } from '../gateway/gateway.service';
import { createInMemoryDataSource } from '../persistence/test-utils';
import { MessageEntity } from '../persistence/entities/message.entity';
import { ThreadEntity } from '../persistence/entities/thread.entity';
import { UserEntity } from '../persistence/entities/user.entity';
import { ProjectsService } from '../projects/projects.service';
import type { RerankService } from '../rerank/rerank.service';
import type { ThreadRelevanceService } from '../threads/thread-relevance.service';
import { ThreadsService } from '../threads/threads.service';

import { ChatStreamController } from './chat-stream.controller';
import { ChatStreamService } from './chat-stream.service';

const USER_ID = 'user-a';
const FINANCE = 'Team_Finance';
const DOCS_ONLY = 'Team_Docs';
const ALL_SOURCES: AgentSource[] = ['confluence', 'jira', 'filesystem'];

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

function threadsService(ds: DataSource): ThreadsService {
  const cfg = {
    get: (k: string) =>
      k === 'threads'
        ? { databasePath: ':memory:', lastN: 10, followupContextTurns: 1, autoTitleMaxChars: 60 }
        : undefined,
  } as unknown as ConfigService;
  return new ThreadsService(cfg, ds.getRepository(ThreadEntity), ds.getRepository(MessageEntity));
}

/** Stands in for the AuthGuard (session groups from a test header) and IdentityMiddleware (userId). */
function fakeSession(req: Request, _res: Response, next: NextFunction): void {
  const header = req.header('x-test-groups');
  if (header !== undefined) {
    (req as Request & { session?: unknown }).session = {
      sub: 'sub-a',
      authorized: true,
      groups: header ? header.split(',') : [],
      iat: 0,
      exp: 0,
    };
  }
  (req as Request & { userId?: string }).userId = USER_ID;
  next();
}

describe('POST /api/chat/stream — roles and permissions', () => {
  let ds: DataSource;
  let app: INestApplication;
  let fanOut: jest.Mock;
  let policy: AccessPolicyService;

  beforeAll(() => {
    jest.spyOn(Logger.prototype, 'log').mockImplementation(() => undefined);
    jest.spyOn(Logger.prototype, 'warn').mockImplementation(() => undefined);
  });
  afterAll(() => {
    jest.restoreAllMocks();
  });

  async function boot(enabled: boolean): Promise<void> {
    ds = await createInMemoryDataSource();
    await ds.getRepository(UserEntity).insert({ id: USER_ID, createdAt: 1, lastSeenAt: 1 });
    const h = await accessHarness(testSettings({ access: { enabled } }), { ds });
    policy = h.policy;
    if (enabled) {
      await policy.createRole(customRole({ groupName: FINANCE }), ACTOR);
      await policy.createRole(
        customRole({
          groupName: DOCS_ONLY,
          label: 'Documents only',
          sources: ['confluence'],
          features: { localChat: false, documents: true },
        }),
        ACTOR,
      );
    }

    fanOut = jest.fn(() => EMPTY);
    const gateway = { fanOutObservable: fanOut } as unknown as GatewayService;
    const fusion = { synthesizeStream: jest.fn() } as unknown as FusionService;
    const chat = new ChatStreamService(
      gateway,
      fusion,
      passthroughRerank,
      threadsService(ds),
      passthroughRelevance,
    );

    const moduleRef = await Test.createTestingModule({
      controllers: [ChatStreamController],
      providers: [
        { provide: ChatStreamService, useValue: chat },
        { provide: AccessPolicyService, useValue: policy },
        // No project questions here; chat-stream.project.spec.ts covers them.
        { provide: ProjectsService, useValue: {} },
      ],
    }).compile();
    app = moduleRef.createNestApplication({ logger: false });
    app.use(fakeSession);
    await app.init();
  }

  afterEach(async () => {
    await app?.close();
    if (ds?.isInitialized) await ds.destroy();
  });

  function post(groups: string[], body: Record<string, unknown>): request.Test {
    return request(app.getHttpServer())
      .post('/api/chat/stream')
      .set('x-test-groups', groups.join(','))
      .send(body);
  }

  async function stored(): Promise<{ threads: number; messages: number }> {
    return {
      threads: await ds.getRepository(ThreadEntity).count(),
      messages: await ds.getRepository(MessageEntity).count(),
    };
  }

  /** The sources the (single) fan-out was asked for. */
  function fanOutSources(): AgentSource[] | undefined {
    expect(fanOut).toHaveBeenCalledTimes(1);
    const options = (fanOut.mock.calls[0] as unknown[])[1] as { sources?: AgentSource[] };
    return options.sources;
  }

  function expectSse(res: request.Response): void {
    expect(res.status).toBe(201);
    expect(res.headers['content-type']).toMatch(/^text\/event-stream/);
    expect(res.text).toContain('event: done');
  }

  /** A policy 403: exactly the AccessDeniedBody, as JSON, never an SSE response. */
  function expectDenied(res: request.Response, body: Record<string, unknown>): void {
    expect(res.status).toBe(403);
    expect(res.headers['content-type']).toMatch(/^application\/json/);
    expect(res.body).toEqual(body);
    expect(fanOut).not.toHaveBeenCalled();
  }

  describe('flag on', () => {
    beforeEach(() => boot(true));

    it('manipulation: Finance asking for jira gets 403 source_not_granted before any SSE header, and nothing is stored', async () => {
      const res = await post([FINANCE], { question: 'What is in PROJ-1?', sources: ['jira'] });

      expectDenied(res, {
        statusCode: 403,
        code: 'source_not_granted',
        message: 'Your role does not grant access to the source Jira.',
        source: 'jira',
      });
      expect(await stored()).toEqual({ threads: 0, messages: 0 });
    });

    it('a refused follow-up adds no message to the existing thread', async () => {
      expectSse(await post([FINANCE], { question: 'first question' }));
      const before = await stored();
      const threadId = (await ds.getRepository(ThreadEntity).find())[0].id;
      fanOut.mockClear();

      const res = await post([FINANCE], {
        question: 'follow-up',
        threadId,
        sources: ['filesystem', 'jira'],
      });

      expect(res.status).toBe(403);
      expect(res.body.code).toBe('source_not_granted');
      expect(fanOut).not.toHaveBeenCalled();
      expect(await stored()).toEqual(before);
    });

    it('Finance without sources fans out to filesystem only', async () => {
      const res = await post([FINANCE], { question: 'Which law applies?' });

      expectSse(res);
      expect(fanOutSources()).toEqual(['filesystem']);
      // The allowed path does store: the 403 cases above are meaningful.
      expect(await stored()).toEqual({ threads: 1, messages: 2 });
    });

    it('Finance naming its own source explicitly is allowed, deduplicated', async () => {
      const res = await post([FINANCE], { question: 'q', sources: ['filesystem', 'filesystem'] });

      expectSse(res);
      expect(fanOutSources()).toEqual(['filesystem']);
    });

    it('a role without localChat gets 403 feature_not_granted, nothing stored', async () => {
      const res = await post([DOCS_ONLY], { question: 'q' });

      expectDenied(res, {
        statusCode: 403,
        code: 'feature_not_granted',
        message: 'Your role does not grant access to local questions.',
        feature: 'localChat',
      });
      expect(await stored()).toEqual({ threads: 0, messages: 0 });
    });

    it('a user without any access gets 403 no_access_role, nothing stored', async () => {
      const res = await post(['Some_Other_Group'], { question: 'q' });

      expect(res.status).toBe(403);
      expect(res.headers['content-type']).toMatch(/^application\/json/);
      expect(res.body.code).toBe('no_access_role');
      expect(fanOut).not.toHaveBeenCalled();
      expect(await stored()).toEqual({ threads: 0, messages: 0 });
    });

    it('the Standard role (requiredGroup) fans out to every configured agent', async () => {
      expectSse(await post([REQUIRED_GROUP], { question: 'q' }));
      expect(fanOutSources()).toEqual(ALL_SOURCES);
    });

    it('filesystem is a valid source name', async () => {
      expectSse(await post([REQUIRED_GROUP], { question: 'q', sources: ['filesystem'] }));
      expect(fanOutSources()).toEqual(['filesystem']);
    });

    it('an unknown source name stays the DTO 400, not a policy 403', async () => {
      const res = await post([FINANCE], { question: 'q', sources: ['sharepoint'] });

      expect(res.status).toBe(400);
      expect(res.body.code).toBe('invalid_request');
      expect(res.body.field).toBe('sources');
      expect(await stored()).toEqual({ threads: 0, messages: 0 });
    });
  });

  describe('flag off (legacy full access)', () => {
    beforeEach(() => boot(false));

    it('any group may name any source', async () => {
      expectSse(await post([FINANCE], { question: 'q', sources: ['jira'] }));
      expect(fanOutSources()).toEqual(['jira']);
    });

    it('omitted sources fan out to every configured agent, as before', async () => {
      expectSse(await post(['Some_Other_Group'], { question: 'q' }));
      expect(fanOutSources()).toEqual(ALL_SOURCES);
      expect(await stored()).toEqual({ threads: 1, messages: 2 });
    });
  });
});
