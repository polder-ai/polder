/**
 * POST /api/chat/stream in a chat that has files (#413, ADR 0024), in a real Nest application:
 * the real ChatStreamController and ChatStreamService over the real GatewayService (a Confluence
 * client that answers, the other agents fail the test), the real ProjectsService and
 * ThreadsService on an in-memory database with a fake agent client, and the real
 * AccessPolicyService (flag on). Fusion and rerank are mocked.
 *
 * Pins down: the chat's files are searched as source `conversation` with
 * `agent.conversation.*` phases next to the agents, only when the thread's project holds a
 * document and the user has the `documents` feature, and not while projects are off; next to a
 * selected project too (then `project` and `conversation`); their snippets (`cnv-` ids) reach
 * fusion, the done event and the stored message; rerank orders them but never cuts them while
 * the other sources keep `rerank.topKAfterRerank`; and a thread made before its first question
 * takes its title from that question.
 */

import { INestApplication, Logger } from '@nestjs/common';
import { Test } from '@nestjs/testing';
import type { NextFunction, Request, Response } from 'express';
import { of } from 'rxjs';
import request from 'supertest';
import { DataSource } from 'typeorm';
import type { FusionStreamChunk, Snippet, StreamEvent } from '@polder-ai/shared-types';

import { AccessPolicyService } from '../access/access-policy.service';
import { ACTOR, accessHarness, customRole, testSettings } from '../access/access.test-utils';
import {
  type FakeProjectsAgent,
  fakeProjectsAgent,
  passthroughRerank,
  projectsOn,
  seedProject,
  threadsOn,
} from '../ask/project-retrieval.test-utils';
import type { FusionService } from '../fusion/fusion.service';
import type { ConfluenceClient } from '../gateway/confluence.client';
import type { FilesystemClient } from '../gateway/filesystem.client';
import { GatewayService } from '../gateway/gateway.service';
import type { JiraClient } from '../gateway/jira.client';
import { MessageEntity } from '../persistence/entities/message.entity';
import { ThreadEntity } from '../persistence/entities/thread.entity';
import { UserEntity } from '../persistence/entities/user.entity';
import { createInMemoryDataSource } from '../persistence/test-utils';
import { ProjectsService } from '../projects/projects.service';
import { syntheticFile } from '../projects/projects.test-utils';
import type { RerankService } from '../rerank/rerank.service';
import type { ThreadRelevanceService } from '../threads/thread-relevance.service';
import type { ThreadsService } from '../threads/threads.service';

import { ChatStreamController } from './chat-stream.controller';
import { ChatStreamService } from './chat-stream.service';

const USER_A = 'user-a';
/** Chat, documents and Confluence. */
const DOCS_GROUP = 'Team_Docs';
/** Chat and Confluence, without the `documents` feature. */
const CHAT_ONLY_GROUP = 'Team_Chat';
const FILE_TEXT = 'Synthetic chunk of a file added to the chat.';
const QUESTION = 'What does the added file say about the fictional budget?';

const passthroughRelevance = {
  filter: async (_q: string, summary?: string) => summary,
} as unknown as ThreadRelevanceService;

function confluenceSnippet(n: number): Snippet {
  return {
    id: `conf-${n}`,
    source: 'confluence',
    title: `Page ${n}`,
    url: `https://wiki.example.test/${n}`,
    score: 0.9,
    text: `Synthetic page ${n}.`,
    metadata: {},
  };
}

/** Stands in for the AuthGuard (groups and user from test headers) and IdentityMiddleware. */
function fakeSession(req: Request, _res: Response, next: NextFunction): void {
  const groups = req.header('x-test-groups') ?? '';
  const userId = req.header('x-test-user') ?? USER_A;
  (req as Request & { session?: unknown }).session = {
    sub: `sub-${userId}`,
    authorized: true,
    groups: groups ? groups.split(',') : [],
    iat: 0,
    exp: 0,
  };
  (req as Request & { userId?: string }).userId = userId;
  next();
}

/** The SSE body as events, in order. */
function parseSse(text: string): StreamEvent[] {
  return text
    .split('\n\n')
    .map((frame) => frame.split('\n').find((line) => line.startsWith('data: ')))
    .filter((line): line is string => line !== undefined)
    .map((line) => JSON.parse(line.slice('data: '.length)) as StreamEvent);
}

function phases(events: StreamEvent[]): string[] {
  return events.flatMap((e) => (e.type === 'phase' ? [e.phase] : []));
}

function done(events: StreamEvent[]): Extract<StreamEvent, { type: 'done' }> {
  const last = events[events.length - 1];
  expect(last.type).toBe('done');
  return last as Extract<StreamEvent, { type: 'done' }>;
}

const CONVERSATION_PHASES = [
  'agent.conversation.fetching',
  'agent.conversation.done',
  'agent.conversation.skipped',
];

describe('POST /api/chat/stream — the files of a chat (#413)', () => {
  let ds: DataSource;
  let app: INestApplication | undefined;
  let agent: FakeProjectsAgent;
  let threads: ThreadsService;
  let projects: ProjectsService;
  let policy: AccessPolicyService;
  let confluence: jest.Mock;
  let synthesizeStream: jest.Mock;

  beforeEach(async () => {
    jest.spyOn(Logger.prototype, 'log').mockImplementation(() => undefined);
    jest.spyOn(Logger.prototype, 'warn').mockImplementation(() => undefined);
    ds = await createInMemoryDataSource();
    await ds.getRepository(UserEntity).insert({ id: USER_A, createdAt: 1, lastSeenAt: 1 });
    const h = await accessHarness(testSettings({ access: { enabled: true } }), { ds });
    policy = h.policy;
    await policy.createRole(
      customRole({
        groupName: DOCS_GROUP,
        label: 'Docs',
        sources: ['confluence'],
        features: { localChat: true, documents: true },
      }),
      ACTOR,
    );
    await policy.createRole(
      customRole({ groupName: CHAT_ONLY_GROUP, label: 'Chat', sources: ['confluence'] }),
      ACTOR,
    );
    agent = fakeProjectsAgent();
    threads = threadsOn(ds);
    projects = projectsOn(ds, agent, threads);
    confluence = jest.fn().mockResolvedValue([confluenceSnippet(1)]);
  });

  afterEach(async () => {
    await app?.close();
    app = undefined;
    jest.restoreAllMocks();
    if (ds?.isInitialized) await ds.destroy();
  });

  async function boot(
    over: {
      enabled?: boolean;
      rerank?: RerankService;
    } = {},
  ): Promise<void> {
    const served = projectsOn(ds, agent, threads, { enabled: over.enabled ?? true });
    const refuse = (): jest.Mock =>
      jest.fn().mockRejectedValue(new Error('an agent that is not granted was queried'));
    const gateway = new GatewayService(
      { search: confluence } as unknown as ConfluenceClient,
      { search: refuse() } as unknown as JiraClient,
      { search: refuse() } as unknown as FilesystemClient,
    );
    synthesizeStream = jest.fn((_q: string, snippets: Snippet[]) =>
      of<FusionStreamChunk[]>(
        { type: 'token', text: `An answer [${snippets[0].id}].` },
        { type: 'done', citations: [{ snippetId: snippets[0].id, positions: [10] }] },
      ),
    );
    const chat = new ChatStreamService(
      gateway,
      { synthesizeStream } as unknown as FusionService,
      over.rerank ?? passthroughRerank,
      threads,
      passthroughRelevance,
      undefined,
      undefined,
      served,
    );
    const moduleRef = await Test.createTestingModule({
      controllers: [ChatStreamController],
      providers: [
        { provide: ChatStreamService, useValue: chat },
        { provide: AccessPolicyService, useValue: policy },
        { provide: ProjectsService, useValue: served },
      ],
    }).compile();
    app = moduleRef.createNestApplication({ logger: false });
    app.use(fakeSession);
    await app.init();
  }

  function post(body: Record<string, unknown>, groups = [DOCS_GROUP]): request.Test {
    if (!app) throw new Error('boot() first');
    return request(app.getHttpServer())
      .post('/api/chat/stream')
      .set('x-test-user', USER_A)
      .set('x-test-groups', groups.join(','))
      .send(body);
  }

  /** A thread of USER_A whose project holds one synthetic document; the search finds it. */
  async function chatWithFile(): Promise<{
    threadId: string;
    projectId: string;
    documentId: string;
  }> {
    const threadId = (await threads.create(USER_A)).id;
    const { project } = await projects.conversation(USER_A, threadId);
    const up = await projects.upload(USER_A, project.id, {
      originalName: 'Synthetic budget.pdf',
      buffer: syntheticFile('pdf'),
    });
    return { threadId, projectId: project.id, documentId: up.document.id };
  }

  it('searches the chat’s files next to the agents, with agent.conversation.* phases', async () => {
    await boot();
    const { threadId, projectId, documentId } = await chatWithFile();
    agent.search.mockImplementation(async (pid: string) =>
      pid === projectId ? [{ documentId, chunkId: 2, text: FILE_TEXT, score: 0.6 }] : [],
    );

    const res = await post({ question: QUESTION, threadId });

    expect(res.status).toBe(201);
    const events = parseSse(res.text);
    const seen = phases(events);
    expect(seen).toEqual(
      expect.arrayContaining([
        'agent.conversation.fetching',
        'agent.conversation.done',
        'agent.confluence.fetching',
        'agent.confluence.done',
      ]),
    );
    expect(seen).not.toContain('agent.project.fetching');
    expect(seen.indexOf('agent.conversation.done')).toBeLessThan(seen.indexOf('fusion.start'));
    expect(agent.search).toHaveBeenCalledWith(
      projectId,
      QUESTION,
      expect.any(Number),
      expect.objectContaining({ signal: expect.any(AbortSignal) }),
    );
    expect(confluence).toHaveBeenCalledTimes(1);

    const fileSnippet: Snippet = {
      id: 'cnv-0-2',
      source: 'conversation',
      title: 'Synthetic budget.pdf',
      url: '',
      score: 0.6,
      text: FILE_TEXT,
      metadata: { projectId, documentId },
    };
    const toFusion = synthesizeStream.mock.calls[0][1] as Snippet[];
    expect(toFusion).toEqual(expect.arrayContaining([fileSnippet, confluenceSnippet(1)]));
    const final = done(events);
    expect(final.snippets).toEqual(expect.arrayContaining([fileSnippet]));
    expect(Object.keys(final.meta.agentLatencies).sort()).toEqual(['confluence', 'conversation']);
    const assistant = await ds.getRepository(MessageEntity).findOneByOrFail({ role: 'assistant' });
    expect(JSON.parse(assistant.snippets)).toEqual(expect.arrayContaining([fileSnippet]));

    // Removing the file purges its text from the stored answer.
    await projects.removeDocument(USER_A, projectId, documentId);
    const purged = await ds.getRepository(MessageEntity).findOneByOrFail({ id: assistant.id });
    expect((JSON.parse(purged.snippets) as Snippet[]).map((s) => s.source)).toEqual(['confluence']);
  });

  it('with a selected project: project and conversation, no agent', async () => {
    await boot();
    const { threadId, projectId: chatProject, documentId: chatDocument } = await chatWithFile();
    const { projectId, documentId } = await seedProject(projects, USER_A);
    agent.search.mockImplementation(async (pid: string) =>
      pid === chatProject
        ? [{ documentId: chatDocument, chunkId: 1, text: FILE_TEXT, score: 0.5 }]
        : [{ documentId, chunkId: 7, text: 'Synthetic project text.', score: 0.9 }],
    );

    const res = await post({ question: QUESTION, threadId, projectId });

    const events = parseSse(res.text);
    expect(phases(events)).toEqual(
      expect.arrayContaining([
        'agent.project.done',
        'agent.conversation.fetching',
        'agent.conversation.done',
      ]),
    );
    expect(confluence).not.toHaveBeenCalled();
    const final = done(events);
    expect(Object.keys(final.meta.agentLatencies).sort()).toEqual(['conversation', 'project']);
    expect(final.snippets.map((s) => s.id).sort()).toEqual(['cnv-0-1', 'prj-0-7']);
  });

  it('no conversation phases without the documents feature, without files, or while projects are off', async () => {
    const cases: Array<{ name: string; enabled: boolean; groups: string[]; file: boolean }> = [
      { name: 'no documents feature', enabled: true, groups: [CHAT_ONLY_GROUP], file: true },
      { name: 'no files', enabled: true, groups: [DOCS_GROUP], file: false },
      { name: 'projects off', enabled: false, groups: [DOCS_GROUP], file: true },
    ];
    for (const c of cases) {
      await app?.close();
      await boot({ enabled: c.enabled });
      agent.search.mockClear();
      let threadId: string;
      if (c.file) {
        threadId = (await chatWithFile()).threadId;
      } else {
        // A project without documents does not count as files either.
        threadId = (await threads.create(USER_A)).id;
        await projects.conversation(USER_A, threadId);
      }
      const res = await post({ question: QUESTION, threadId }, c.groups);
      expect({ name: c.name, status: res.status }).toEqual({ name: c.name, status: 201 });
      const events = parseSse(res.text);
      for (const phase of CONVERSATION_PHASES) expect(phases(events)).not.toContain(phase);
      expect(agent.search).not.toHaveBeenCalled();
      expect(Object.keys(done(events).meta.agentLatencies)).toEqual(['confluence']);
    }
  });

  it('refuses the chat’s own project as projectId: 404 project_not_found before any SSE header', async () => {
    await boot();
    const { threadId, projectId } = await chatWithFile();
    const before = await ds.getRepository(MessageEntity).count();
    const res = await post({ question: QUESTION, threadId, projectId });
    expect(res.status).toBe(404);
    expect(res.headers['content-type']).toMatch(/^application\/json/);
    expect(res.body).toMatchObject({ code: 'project_not_found' });
    expect(agent.search).not.toHaveBeenCalled();
    expect(await ds.getRepository(MessageEntity).count()).toBe(before);
  });

  it('a new thread (no threadId) has no files to search', async () => {
    await boot();
    await chatWithFile();
    const events = parseSse((await post({ question: QUESTION })).text);
    for (const phase of CONVERSATION_PHASES) expect(phases(events)).not.toContain(phase);
    expect(agent.search).not.toHaveBeenCalled();
  });

  it('rerank orders the chat’s hits but never cuts them; the other sources keep topKAfterRerank', async () => {
    confluence.mockResolvedValue([
      confluenceSnippet(1),
      confluenceSnippet(2),
      confluenceSnippet(3),
    ]);
    // An applied ranking that puts the chat's hits last.
    const rerank = jest.fn(async (_q: string, snippets: Snippet[]) => ({
      snippets: [...snippets].sort(
        (a, b) =>
          Number(a.source === 'conversation') - Number(b.source === 'conversation') ||
          a.id.localeCompare(b.id),
      ),
      applied: true,
      latencyMs: 1,
    }));
    // The rerank service's own cut (RerankService.topKAfterRerank) is 1.
    await boot({ rerank: { rerank, topKAfterRerank: 1 } as unknown as RerankService });
    const { threadId, documentId } = await chatWithFile();
    agent.search.mockResolvedValue([
      { documentId, chunkId: 1, text: FILE_TEXT, score: 0.2 },
      { documentId, chunkId: 2, text: FILE_TEXT, score: 0.1 },
    ]);

    const res = await post({ question: QUESTION, threadId });

    expect(rerank).toHaveBeenCalledWith(
      QUESTION,
      expect.any(Array),
      expect.objectContaining({ topK: 5 }),
    );
    expect((synthesizeStream.mock.calls[0][1] as Snippet[]).map((s) => s.id)).toEqual([
      'conf-1',
      'cnv-0-1',
      'cnv-1-2',
    ]);
    expect(done(parseSse(res.text)).snippets.map((s) => s.id)).toEqual([
      'conf-1',
      'cnv-0-1',
      'cnv-1-2',
    ]);
  });

  it('without the chat’s files the rerank cut is unchanged', async () => {
    const rerank = jest.fn(async (_q: string, snippets: Snippet[]) => ({
      snippets,
      applied: true,
      latencyMs: 1,
    }));
    // The rerank service's own cut (RerankService.topKAfterRerank) is 1.
    await boot({ rerank: { rerank, topKAfterRerank: 1 } as unknown as RerankService });
    const threadId = (await threads.create(USER_A)).id;
    await post({ question: QUESTION, threadId });
    expect(rerank).toHaveBeenCalledWith(
      QUESTION,
      expect.any(Array),
      expect.objectContaining({ topK: undefined }),
    );
  });

  it('under All sources, says when rerank left out documents that were found (#418)', async () => {
    confluence.mockResolvedValue([
      confluenceSnippet(1),
      confluenceSnippet(2),
      confluenceSnippet(3),
    ]);
    const rerank = jest.fn(async (_q: string, snippets: Snippet[]) => ({
      snippets: snippets.slice(0, 2),
      applied: true,
      latencyMs: 1,
    }));
    await boot({ rerank: { rerank, topKAfterRerank: 2 } as unknown as RerankService });
    const threadId = (await threads.create(USER_A)).id;

    const res = await post({ question: QUESTION, threadId });

    const events = parseSse(res.text);
    const text = events.flatMap((e) => (e.type === 'token' ? [e.text] : [])).join('');
    const note = '\n\nThis answer uses the 2 best-matching documents; more documents were found.';
    expect(text).toBe(`An answer [conf-1].${note}`);
    expect(done(events).citations).toEqual([{ snippetId: 'conf-1', positions: [10] }]);
    const assistant = await ds.getRepository(MessageEntity).findOneByOrFail({ role: 'assistant' });
    expect(assistant.content).toBe(text);
    // The note describes that retrieval only: the next question's history leaves it out.
    expect(await threads.buildThreadSummary(threadId)).toContain(
      'Previous answer: An answer [conf-1].',
    );
    expect(await threads.buildThreadSummary(threadId)).not.toContain('best-matching');
  });

  it('adds no All-sources note when rerank left no document out (#418)', async () => {
    confluence.mockResolvedValue([confluenceSnippet(1), confluenceSnippet(2)]);
    await boot();
    const threadId = (await threads.create(USER_A)).id;

    const res = await post({ question: QUESTION, threadId });

    const text = parseSse(res.text)
      .flatMap((e) => (e.type === 'token' ? [e.text] : []))
      .join('');
    expect(text).toBe('An answer [conf-1].');
  });

  it('a thread made before its first question takes its title from that question', async () => {
    await boot();
    const { threadId } = await chatWithFile();
    expect((await threads.getOwned(USER_A, threadId)).title).toBe('New chat');

    await post({ question: '  What does   the file say?  ', threadId });
    expect((await threads.getOwned(USER_A, threadId)).title).toBe('What does the file say?');

    // Later questions keep it.
    await post({ question: 'And the second page?', threadId });
    expect((await threads.getOwned(USER_A, threadId)).title).toBe('What does the file say?');
    expect(await ds.getRepository(ThreadEntity).count()).toBe(1);
  });
});
