/**
 * Picked sources (#480, ADR 0030) on POST /api/chat/stream and POST /api/ask, in a real Nest
 * application: the real controllers, question services, GatewayService, ProjectsService and
 * ThreadsService on an in-memory database, and the real AccessPolicyService (flag on). The agents,
 * fusion and rerank are mocked.
 *
 * Pins down: exactly the picked sources are searched, the chat's files only when picked; every
 * refusal is JSON before any SSE header, searches nothing and stores nothing.
 */

import { type INestApplication, Logger } from '@nestjs/common';
import { Test } from '@nestjs/testing';
import type { FusionStreamChunk, Snippet } from '@polder-ai/shared-types';
import type { NextFunction, Request, Response } from 'express';
import { of } from 'rxjs';
import request from 'supertest';
import type { DataSource } from 'typeorm';

import { AccessPolicyService } from '../access/access-policy.service';
import { ACTOR, accessHarness, customRole, testSettings } from '../access/access.test-utils';
import { AskController } from '../ask/ask.controller';
import { AskRequestValidationError, parseAskRequest } from '../ask/ask.dto';
import { AskService } from '../ask/ask.service';
import {
  agentClients,
  type FakeProjectsAgent,
  fakeProjectsAgent,
  passthroughRerank,
  projectsOn,
  seedProject,
  threadsOn,
} from '../ask/project-retrieval.test-utils';
import { ChatStreamController } from '../chat/chat-stream.controller';
import { ChatStreamService } from '../chat/chat-stream.service';
import type { FusionService } from '../fusion/fusion.service';
import { GatewayService } from '../gateway/gateway.service';
import { MessageEntity } from '../persistence/entities/message.entity';
import { ThreadEntity } from '../persistence/entities/thread.entity';
import { UserEntity } from '../persistence/entities/user.entity';
import { createInMemoryDataSource } from '../persistence/test-utils';
import { ProjectsService } from '../projects/projects.service';
import { syntheticFile } from '../projects/projects.test-utils';
import type { ThreadRelevanceService } from '../threads/thread-relevance.service';
import type { ThreadsService } from '../threads/threads.service';

const USER_A = 'user-a';
const USER_B = 'user-b';
/** Confluence and Jira, with the documents feature. */
const DOCS = 'Team_Docs';
/** Confluence and Jira, without it. */
const CHAT = 'Team_Chat';
const STREAM = '/api/chat/stream';
const ASK = '/api/ask';

function fakeSession(req: Request, _res: Response, next: NextFunction): void {
  (req as Request & { session?: unknown }).session = {
    sub: 'sub-a',
    authorized: true,
    groups: [req.header('x-test-groups') ?? DOCS],
    iat: 0,
    exp: 0,
  };
  (req as Request & { userId?: string }).userId = req.header('x-test-user') ?? USER_A;
  next();
}

describe('picked sources', () => {
  let ds: DataSource;
  let app: INestApplication;
  let projectsAgent: FakeProjectsAgent;
  let threads: ThreadsService;
  let projects: ProjectsService;
  let agents: Record<'confluence' | 'jira' | 'filesystem', jest.Mock>;

  beforeEach(async () => {
    jest.spyOn(Logger.prototype, 'log').mockImplementation(() => undefined);
    jest.spyOn(Logger.prototype, 'warn').mockImplementation(() => undefined);
    ds = await createInMemoryDataSource();
    for (const id of [USER_A, USER_B]) {
      await ds.getRepository(UserEntity).insert({ id, createdAt: 1, lastSeenAt: 1 });
    }
    const { policy } = await accessHarness(testSettings(), { ds });
    for (const [groupName, documents] of [
      [DOCS, true],
      [CHAT, false],
    ] as const) {
      await policy.createRole(
        customRole({
          groupName,
          label: groupName,
          sources: ['confluence', 'jira'],
          features: { localChat: true, documents },
        }),
        ACTOR,
      );
    }
    projectsAgent = fakeProjectsAgent();
    threads = threadsOn(ds);
    projects = projectsOn(ds, projectsAgent, threads);
    const hit = (source: string): jest.Mock =>
      jest.fn().mockResolvedValue({
        snippets: [
          {
            id: `${source}-1-0`,
            source,
            title: `Synthetic ${source}`,
            url: '',
            score: 1,
            text: 'Synthetic text.',
            metadata: {},
          } satisfies Snippet,
        ],
      });
    agents = { confluence: hit('confluence'), jira: hit('jira'), filesystem: hit('filesystem') };
    const gateway = new GatewayService(agentClients(agents));
    const fusion = {
      synthesize: async () => ({
        response: { answer: 'An answer.', citations: [], invalidCitations: [] },
        fusionLatencyMs: 1,
      }),
      synthesizeStream: () =>
        of<FusionStreamChunk[]>({ type: 'token', text: 'An answer.' }, { type: 'done' }),
    } as unknown as FusionService;
    const chat = new ChatStreamService(
      gateway,
      fusion,
      passthroughRerank,
      threads,
      { filter: async (_q: string, s?: string) => s } as unknown as ThreadRelevanceService,
      undefined,
      undefined,
      projects,
    );
    const ask = new AskService(gateway, fusion, passthroughRerank, threads);
    const moduleRef = await Test.createTestingModule({
      controllers: [ChatStreamController, AskController],
      providers: [
        { provide: ChatStreamService, useValue: chat },
        { provide: AskService, useValue: ask },
        { provide: AccessPolicyService, useValue: policy },
        { provide: ProjectsService, useValue: projects },
      ],
    }).compile();
    app = moduleRef.createNestApplication({ logger: false });
    app.use(fakeSession);
    await app.init();
  });

  afterEach(async () => {
    await app?.close();
    jest.restoreAllMocks();
    if (ds?.isInitialized) await ds.destroy();
  });

  function post(path: string, body: Record<string, unknown>, group = DOCS): request.Test {
    return request(app.getHttpServer() as Parameters<typeof request>[0])
      .post(path)
      .set('x-test-groups', group)
      .send({ question: 'What does it say?', ...body });
  }

  /** What was searched, by source; the projects agent serves the files of a chat. */
  function searched(): string[] {
    const names = Object.entries(agents).flatMap(([id, m]) => (m.mock.calls.length ? [id] : []));
    return projectsAgent.search.mock.calls.length ? [...names, 'conversation'] : names;
  }

  async function stored(): Promise<{ threads: number; messages: number }> {
    return {
      threads: await ds.getRepository(ThreadEntity).count(),
      messages: await ds.getRepository(MessageEntity).count(),
    };
  }

  /** A chat of `userId` with one synthetic file that every search finds. */
  async function chatWithFile(userId = USER_A): Promise<string> {
    const threadId = (await threads.create(userId)).id;
    const { project } = await projects.conversation(userId, threadId);
    const { document } = await projects.upload(userId, project.id, {
      originalName: 'Synthetic budget.pdf',
      buffer: syntheticFile('pdf'),
    });
    projectsAgent.search.mockResolvedValue([
      { documentId: document.id, chunkId: 1, text: 'Synthetic chunk.', score: 0.5 },
    ]);
    return threadId;
  }

  async function expectRefused(
    path: string,
    body: Record<string, unknown>,
    expected: { status: number; code: string; field?: string; source?: string; feature?: string },
    group = DOCS,
  ): Promise<void> {
    const before = await stored();
    const res = await post(path, body, group);
    const { status, ...rest } = expected;
    expect({ status: res.status, body: res.body }).toEqual({
      status,
      body: { statusCode: status, message: expect.any(String), ...rest },
    });
    expect(res.headers['content-type']).toMatch(/^application\/json/);
    expect(searched()).toEqual([]);
    expect(await stored()).toEqual(before);
  }

  describe.each([STREAM, ASK])('POST %s', (path) => {
    it('searches exactly the picked agent and stores the pick with the question', async () => {
      const res = await post(path, { picks: ['jira', 'jira'] });
      expect(res.status).toBe(201);
      expect(searched()).toEqual(['jira']);
      const [question] = await ds.getRepository(MessageEntity).findBy({ role: 'user' });
      expect(JSON.parse(question.ask)).toEqual({ picks: ['jira'] });
      expect(question.content).toBe('What does it say?');
    });

    it('without picks searches every granted source, as before', async () => {
      expect((await post(path, {})).status).toBe(201);
      expect(searched()).toEqual(['confluence', 'jira']);
    });

    it('refuses a source the role does not grant, also next to a granted one', async () => {
      const denied = { status: 403, code: 'source_not_granted', source: 'filesystem' };
      await expectRefused(path, { picks: ['filesystem'] }, denied);
      await expectRefused(path, { picks: ['jira', 'filesystem'] }, denied);
    });

    it.each<[string, unknown]>([
      ['an unknown source', ['sharepoint']],
      ['an unknown source next to a known one', ['jira', 'sharepoint']],
      ['another casing', ['Jira']],
      ['a retrieval source that is no pick', ['project']],
      ['an empty list', []],
      ['no list', 'jira'],
      ['null', null],
      ['an object', [{ toString: 'jira' }]],
    ])('refuses %s', async (_name, picks) => {
      await expectRefused(
        path,
        { picks },
        { status: 400, code: 'invalid_request', field: 'picks' },
      );
    });

    it('refuses picks next to sources, and next to a project', async () => {
      await expectRefused(
        path,
        { picks: ['jira'], sources: ['jira', 'confluence'] },
        { status: 400, code: 'invalid_request', field: 'picks' },
      );
      const { projectId } = await seedProject(projects, USER_A);
      await expectRefused(
        path,
        { picks: ['jira'], projectId },
        { status: 400, code: 'project_sources_conflict', field: 'picks' },
      );
    });
  });

  it('POST /api/ask refuses the files of a chat, which it never searches', async () => {
    const threadId = await chatWithFile();
    await expectRefused(
      ASK,
      { picks: ['conversation'], threadId },
      { status: 400, code: 'invalid_request', field: 'picks' },
    );
  });

  describe('the files of a chat', () => {
    it('are searched alone when only they are picked', async () => {
      const threadId = await chatWithFile();
      expect((await post(STREAM, { picks: ['conversation'], threadId })).status).toBe(201);
      expect(searched()).toEqual(['conversation']);
    });

    it('are searched next to a picked agent when both are picked', async () => {
      const threadId = await chatWithFile();
      await post(STREAM, { picks: ['jira', 'conversation'], threadId });
      expect(searched()).toEqual(['jira', 'conversation']);
    });

    it('are left out when another source is picked, and searched without picks', async () => {
      const threadId = await chatWithFile();
      await post(STREAM, { picks: ['jira'], threadId });
      expect(searched()).toEqual(['jira']);
      await post(STREAM, { threadId });
      expect(searched()).toEqual(['confluence', 'jira', 'conversation']);
    });

    it('are refused in a new chat, a chat without files and a chat of another user', async () => {
      const unavailable = { status: 409, code: 'source_pick_unavailable', field: 'picks' };
      const empty = (await threads.create(USER_A)).id;
      const foreign = await chatWithFile(USER_B);
      for (const threadId of [undefined, empty, foreign]) {
        await expectRefused(STREAM, { picks: ['conversation'], threadId }, unavailable);
        await expectRefused(STREAM, { picks: ['jira', 'conversation'], threadId }, unavailable);
      }
    });

    it('are refused without the documents feature', async () => {
      const threadId = await chatWithFile();
      await expectRefused(
        STREAM,
        { picks: ['conversation'], threadId },
        { status: 403, code: 'feature_not_granted', feature: 'documents' },
        CHAT,
      );
    });
  });
});

describe('parseAskRequest: picks', () => {
  it('knows no pick when the route passes none (fail closed)', () => {
    for (const pick of ['jira', 'conversation']) {
      expect(() => parseAskRequest({ question: 'q', picks: [pick] })).toThrow(
        AskRequestValidationError,
      );
    }
  });

  it('never repeats the value in the message', () => {
    expect(() => parseAskRequest({ question: 'q', picks: ['secret-name'] })).toThrow(
      expect.objectContaining({ message: expect.not.stringContaining('secret-name') }),
    );
  });
});
