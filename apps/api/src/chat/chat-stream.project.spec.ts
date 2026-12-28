/**
 * POST /api/chat/stream with a projectId (ADR 0017), in a real Nest application: the real
 * ChatStreamController and ChatStreamService over the real GatewayService (agent clients that
 * fail the test when queried), the real ProjectsService and ThreadsService on an in-memory
 * database with a fake agent client, and the real AccessPolicyService (flag on). Fusion is
 * mocked. A middleware stands in for the AuthGuard and IdentityMiddleware.
 *
 * Pins down: every refusal (400 conflict, 404 projects_disabled, 403 documents, 404
 * project_not_found) is plain JSON before any SSE header, with nothing stored or searched; the
 * stream carries `agent.project.*` phases instead of the agent phases; the project's snippets
 * reach fusion, the done event and the thread; meta has only the `project` key; a failing
 * agent is a skipped project step followed by `no_sources_reached` and the no-results answer;
 * a document deleted while the answer is made leaves no snippet in the stored message, for a
 * finished and for a cancelled stream.
 */

import { INestApplication, Logger } from '@nestjs/common';
import { Test } from '@nestjs/testing';
import type { NextFunction, Request, Response } from 'express';
import { from, mergeMap, Observable, of, Subject } from 'rxjs';
import request from 'supertest';
import { DataSource } from 'typeorm';
import type { FusionStreamChunk, Snippet, StreamEvent } from '@polder-ai/shared-types';

import { AccessPolicyService } from '../access/access-policy.service';
import { ACTOR, accessHarness, customRole, testSettings } from '../access/access.test-utils';
import {
  type AgentSpies,
  type FakeProjectsAgent,
  fakeProjectsAgent,
  gatewayWithoutAgents,
  passthroughRerank,
  projectsOn,
  seedProject,
  threadsOn,
} from '../ask/project-retrieval.test-utils';
import type { Language } from '../common/answer-texts';
import type { FusionService } from '../fusion/fusion.service';
import { MessageEntity } from '../persistence/entities/message.entity';
import { ThreadEntity } from '../persistence/entities/thread.entity';
import { UserEntity } from '../persistence/entities/user.entity';
import { createInMemoryDataSource } from '../persistence/test-utils';
import { ProjectsAgentUnavailableError } from '../projects/projects.client';
import { ProjectsService } from '../projects/projects.service';
import { syntheticFile } from '../projects/projects.test-utils';
import type { ThreadRelevanceService } from '../threads/thread-relevance.service';
import type { ThreadsService } from '../threads/threads.service';

import { ChatStreamController } from './chat-stream.controller';
import { ChatStreamService } from './chat-stream.service';

const USER_A = 'user-a';
const USER_B = 'user-b';
/** Chat and documents, but of the agents only Confluence: the project must not depend on it. */
const PROJECTS_GROUP = 'Team_Projects';
/** Chat without the `documents` feature. */
const CHAT_ONLY_GROUP = 'Team_Finance';
const SYNTHETIC_TEXT = 'Synthetic chunk about a fictional budget.';

const passthroughRelevance = {
  filter: async (_q: string, summary?: string) => summary,
} as unknown as ThreadRelevanceService;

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

describe('POST /api/chat/stream — project questions', () => {
  let ds: DataSource;
  let app: INestApplication | undefined;
  let agent: FakeProjectsAgent;
  let agents: AgentSpies;
  let threads: ThreadsService;
  let projects: ProjectsService;
  let policy: AccessPolicyService;
  let synthesizeStream: jest.Mock;
  let warn: jest.SpyInstance;

  beforeEach(async () => {
    jest.spyOn(Logger.prototype, 'log').mockImplementation(() => undefined);
    warn = jest.spyOn(Logger.prototype, 'warn').mockImplementation(() => undefined);
    ds = await createInMemoryDataSource();
    for (const id of [USER_A, USER_B]) {
      await ds.getRepository(UserEntity).insert({ id, createdAt: 1, lastSeenAt: 1 });
    }
    const h = await accessHarness(testSettings({ access: { enabled: true } }), { ds });
    policy = h.policy;
    await policy.createRole(
      customRole({
        groupName: PROJECTS_GROUP,
        label: 'Projects',
        sources: ['confluence'],
        features: { localChat: true, documents: true },
      }),
      ACTOR,
    );
    await policy.createRole(customRole({ groupName: CHAT_ONLY_GROUP }), ACTOR);
    agent = fakeProjectsAgent();
    threads = threadsOn(ds);
    projects = projectsOn(ds, agent, threads);
  });

  afterEach(async () => {
    await app?.close();
    app = undefined;
    jest.restoreAllMocks();
    if (ds?.isInitialized) await ds.destroy();
  });

  /** The fusion stream of the answer, after `before` (if any) ran. */
  function answerStream(
    before?: () => Promise<unknown>,
  ): (q: string, snippets: Snippet[]) => Observable<FusionStreamChunk> {
    return (_q, snippets) => {
      const chunks: FusionStreamChunk[] = [
        { type: 'token', text: `The budget is fictional [${snippets[0].id}].` },
        { type: 'done', citations: [{ snippetId: snippets[0].id, positions: [24] }] },
      ];
      return before ? from(before()).pipe(mergeMap(() => of(...chunks))) : of(...chunks);
    };
  }

  /** The ChatStreamService and the controller around it; `chat` for the service-level tests. */
  let chat: ChatStreamService;

  async function boot(
    enabled = true,
    stream: (q: string, snippets: Snippet[]) => Observable<FusionStreamChunk> = answerStream(),
    language?: Language,
  ): Promise<void> {
    const served = projectsOn(ds, agent, threads, { enabled });
    const g = gatewayWithoutAgents();
    agents = g.agents;
    synthesizeStream = jest.fn(stream);
    const fusion = { synthesizeStream } as unknown as FusionService;
    chat = new ChatStreamService(
      g.gateway,
      fusion,
      passthroughRerank,
      threads,
      passthroughRelevance,
      language,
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

  function post(
    body: Record<string, unknown>,
    over: { user?: string; groups?: string[] } = {},
  ): request.Test {
    if (!app) throw new Error('boot() first');
    return request(app.getHttpServer())
      .post('/api/chat/stream')
      .set('x-test-user', over.user ?? USER_A)
      .set('x-test-groups', (over.groups ?? [PROJECTS_GROUP]).join(','))
      .send(body);
  }

  async function stored(): Promise<{ threads: number; messages: number }> {
    return {
      threads: await ds.getRepository(ThreadEntity).count(),
      messages: await ds.getRepository(MessageEntity).count(),
    };
  }

  /** A refusal: plain JSON with this body, no SSE header, nothing stored or searched. */
  async function expectRefused(
    res: request.Response,
    status: number,
    body: Record<string, unknown>,
  ): Promise<void> {
    expect(res.status).toBe(status);
    expect(res.headers['content-type']).toMatch(/^application\/json/);
    expect(res.headers['x-accel-buffering']).toBeUndefined();
    expect(res.text).not.toContain('event:');
    expect(res.body).toMatchObject(body);
    expect(agent.search).not.toHaveBeenCalled();
    expect(await stored()).toEqual({ threads: 0, messages: 0 });
  }

  function expectNoAgentQueried(): void {
    expect(agents.confluence).not.toHaveBeenCalled();
    expect(agents.jira).not.toHaveBeenCalled();
    expect(agents.filesystem).not.toHaveBeenCalled();
  }

  function phases(events: StreamEvent[]): string[] {
    return events.flatMap((e) => (e.type === 'phase' ? [e.phase] : []));
  }

  function done(events: StreamEvent[]): Extract<StreamEvent, { type: 'done' }> {
    const last = events[events.length - 1];
    expect(last.type).toBe('done');
    return last as Extract<StreamEvent, { type: 'done' }>;
  }

  it("streams an answer from the user's project only, with agent.project.* phases", async () => {
    await boot();
    const { projectId, documentId } = await seedProject(projects, USER_A);
    agent.search.mockResolvedValue([{ documentId, chunkId: 3, text: SYNTHETIC_TEXT, score: 0.8 }]);

    const res = await post({ question: 'What is the budget?', projectId });

    expect(res.status).toBe(201);
    expect(res.headers['content-type']).toMatch(/^text\/event-stream/);
    const events = parseSse(res.text);
    expect(phases(events)).toEqual([
      'gateway.start',
      'agent.project.fetching',
      'agent.project.done',
      'fusion.start',
      'fusion.streaming',
    ]);
    const projectDone = events.find(
      (e) => e.type === 'phase' && e.phase === 'agent.project.done',
    ) as Extract<StreamEvent, { type: 'phase' }>;
    expect(projectDone.meta).toMatchObject({ snippetCount: 1, latencyMs: expect.any(Number) });
    expect(events.some((e) => e.type === 'error')).toBe(false);
    expectNoAgentQueried();
    expect(agent.search).toHaveBeenCalledWith(
      projectId,
      'What is the budget?',
      8,
      expect.objectContaining({ signal: expect.any(AbortSignal) }),
    );

    const expected: Snippet = {
      id: 'prj-0-3',
      source: 'project',
      title: 'Synthetic notes.txt',
      url: '',
      score: 0.8,
      text: SYNTHETIC_TEXT,
      metadata: { projectId, documentId },
    };
    expect(synthesizeStream.mock.calls[0][1]).toEqual([expected]);
    // Whose question it is, for the bound per user (#300).
    expect(synthesizeStream.mock.calls[0][6]).toBe(USER_A);
    const final = done(events);
    expect(final.snippets).toEqual([expected]);
    expect(final.citations).toEqual([{ snippetId: 'prj-0-3', positions: [24] }]);
    expect(Object.keys(final.meta.agentLatencies)).toEqual(['project']);
    expect(final.meta.agentErrors).toBeUndefined();
    expect(final.answerCode).toBeUndefined();

    // The thread stores the project snippets like agent snippets, and deleting the project
    // purges them again (ThreadsService.purgeProjectSnippets).
    const assistant = await ds.getRepository(MessageEntity).findOneByOrFail({ role: 'assistant' });
    expect(JSON.parse(assistant.snippets)).toEqual([expected]);
    await projects.remove(USER_A, projectId);
    const purged = await ds.getRepository(MessageEntity).findOneByOrFail({ id: assistant.id });
    expect(purged.snippets).toBe('');
  });

  describe('an overview question asks fusion to skip its relevance gate (#455)', () => {
    const OVERVIEW = 'Geef een lijst van alle documenten met één zin per document';
    /** The `inventory` argument of the one fusion call. */
    const inventoryArg = (): unknown => synthesizeStream.mock.calls[0][5];

    it('sends inventory for a project overview question', async () => {
      await boot();
      const { projectId, documentId } = await seedProject(projects, USER_A);
      agent.search.mockResolvedValue([
        { documentId, chunkId: 3, text: SYNTHETIC_TEXT, score: 0.8 },
      ]);

      await post({ question: OVERVIEW, projectId });

      expect(synthesizeStream).toHaveBeenCalledTimes(1);
      expect(inventoryArg()).toBe(true);
    });

    it('does not send it for a project content question', async () => {
      await boot();
      const { projectId, documentId } = await seedProject(projects, USER_A);
      agent.search.mockResolvedValue([
        { documentId, chunkId: 3, text: SYNTHETIC_TEXT, score: 0.8 },
      ]);

      await post({ question: 'Wat staat er in het contract over opzegtermijnen?', projectId });

      expect(synthesizeStream).toHaveBeenCalledTimes(1);
      expect(inventoryArg()).toBe(false);
    });

    it('does not send it for the same question under All sources', async () => {
      await boot();
      agents.confluence.mockResolvedValue({
        snippets: [
          {
            id: 'conf-1',
            source: 'confluence',
            title: 'Synthetic page',
            url: 'https://wiki.example.test/synthetic',
            score: 0.8,
            text: SYNTHETIC_TEXT,
            metadata: {},
          },
        ],
      });

      await post({ question: OVERVIEW });

      expect(agents.confluence).toHaveBeenCalled();
      expect(synthesizeStream).toHaveBeenCalledTimes(1);
      expect(inventoryArg()).toBe(false);
    });
  });

  it('keeps every project hit through rerank and says when the answer used fewer documents (#318)', async () => {
    await boot();
    const { projectId, documentId } = await seedProject(projects, USER_A);
    await projects.upload(USER_A, projectId, {
      originalName: 'Synthetic second.txt',
      buffer: syntheticFile('txt', 'second'),
    });
    agent.search.mockResolvedValue([
      { documentId, chunkId: 3, text: SYNTHETIC_TEXT, score: 0.8 },
      { documentId, chunkId: 4, text: SYNTHETIC_TEXT, score: 0.7 },
    ]);
    const rerank = jest.spyOn(passthroughRerank, 'rerank');

    const res = await post({ question: 'What is the budget?', projectId });

    expect(rerank).toHaveBeenCalledWith(
      'What is the budget?',
      expect.any(Array),
      expect.objectContaining({ topK: 2 }),
    );
    const events = parseSse(res.text);
    const text = events.flatMap((e) => (e.type === 'token' ? [e.text] : [])).join('');
    const note = '\n\nThis answer uses 1 of the 2 documents in this project.';
    expect(text).toBe(`The budget is fictional [prj-0-3].${note}`);
    expect(done(events).citations).toEqual([{ snippetId: 'prj-0-3', positions: [24] }]);
    const assistant = await ds.getRepository(MessageEntity).findOneByOrFail({ role: 'assistant' });
    expect(assistant.content).toBe(text);
  });

  it('counts only the documents the model read when fusion left snippets out (#381)', async () => {
    const dropping = (_q: string, snippets: Snippet[]): Observable<FusionStreamChunk> => {
      const chunks: FusionStreamChunk[] = [
        { type: 'token', text: `The budget is fictional [${snippets[0].id}].` },
        {
          type: 'done',
          citations: [{ snippetId: snippets[0].id, positions: [24] }],
          droppedSnippetIds: [snippets[1].id],
        },
      ];
      return of(...chunks);
    };
    await boot(true, dropping);
    const { projectId, documentId } = await seedProject(projects, USER_A);
    const second = await projects.upload(USER_A, projectId, {
      originalName: 'Synthetic second.txt',
      buffer: syntheticFile('txt', 'second'),
    });
    agent.search.mockResolvedValue([
      { documentId, chunkId: 3, text: SYNTHETIC_TEXT, score: 0.8 },
      { documentId: second.document.id, chunkId: 5, text: SYNTHETIC_TEXT, score: 0.7 },
    ]);

    const res = await post({ question: 'What is the budget?', projectId });

    expect(synthesizeStream.mock.calls[0][1]).toHaveLength(2);
    const events = parseSse(res.text);
    const text = events.flatMap((e) => (e.type === 'token' ? [e.text] : [])).join('');
    expect(text).toBe(
      'The budget is fictional [prj-0-3].\n\nThis answer uses 1 of the 2 documents in this project.',
    );
    // The source list and the thread hold what the model read, not the snippet it never saw.
    expect(done(events).snippets.map((s) => s.id)).toEqual(['prj-0-3']);
    const assistant = await ds.getRepository(MessageEntity).findOneByOrFail({ role: 'assistant' });
    expect(assistant.content).toBe(text);
    expect((JSON.parse(assistant.snippets) as Snippet[]).map((s) => s.id)).toEqual(['prj-0-3']);
  });

  it('an older fusion without droppedSnippetIds counts every document it was sent (#381)', async () => {
    await boot();
    const { projectId, documentId } = await seedProject(projects, USER_A);
    const second = await projects.upload(USER_A, projectId, {
      originalName: 'Synthetic second.txt',
      buffer: syntheticFile('txt', 'second'),
    });
    agent.search.mockResolvedValue([
      { documentId, chunkId: 3, text: SYNTHETIC_TEXT, score: 0.8 },
      { documentId: second.document.id, chunkId: 5, text: SYNTHETIC_TEXT, score: 0.7 },
    ]);

    const res = await post({ question: 'What is the budget?', projectId });

    const events = parseSse(res.text);
    const text = events.flatMap((e) => (e.type === 'token' ? [e.text] : [])).join('');
    expect(text).toBe('The budget is fictional [prj-0-3].');
    expect(done(events).snippets).toHaveLength(2);
  });

  it.each([
    [
      'en' as const,
      '\n\nThe answer was cut off at the length limit; ask about fewer documents or use Calculate in a project.',
      '\n\nThis answer uses 1 of the 2 documents in this project.',
    ],
    [
      'nl' as const,
      '\n\nHet antwoord is afgebroken bij de lengtegrens; vraag naar minder documenten of gebruik ' +
        'Berekenen in een project.',
      '\n\nDit antwoord gebruikt 1 van de 2 documenten in dit project.',
    ],
  ])(
    'says under an answer fusion cut off at the length limit that it was cut off (%s, #447)',
    async (language, cutOff, coverage) => {
      for (const reason of ['length', 'stop', undefined] as const) {
        const stream = (_q: string, snippets: Snippet[]): Observable<FusionStreamChunk> =>
          of<FusionStreamChunk[]>(
            { type: 'token', text: `The first report [${snippets[0].id}], the sec` },
            {
              type: 'done',
              citations: [{ snippetId: snippets[0].id, positions: [17] }],
              ...(reason ? { finishReason: reason } : {}),
            },
          );
        await app?.close();
        await boot(true, stream, language);
        const { projectId, documentId } = await seedProject(projects, USER_A);
        await projects.upload(USER_A, projectId, {
          originalName: 'Synthetic second.txt',
          buffer: syntheticFile('txt', 'second'),
        });
        agent.search.mockResolvedValue([
          { documentId, chunkId: 3, text: SYNTHETIC_TEXT, score: 0.8 },
        ]);

        const res = await post({ question: 'List the reports.', projectId });

        const events = parseSse(res.text);
        const text = events.flatMap((e) => (e.type === 'token' ? [e.text] : [])).join('');
        // Only `length` adds the note: first, next to the broken line, then the coverage note.
        const note = reason === 'length' ? cutOff : '';
        expect(text).toBe(`The first report [prj-0-3], the sec${note}${coverage}`);
        // Stored with the answer, as the web app shows it after a reload.
        const assistant = await ds
          .getRepository(MessageEntity)
          .findOneByOrFail({ role: 'assistant', content: text });
        expect(assistant.content).toBe(text);
      }
    },
  );

  it('adds no coverage note to an answer that failed or found nothing (#318)', async () => {
    const abstain = 'No information found in the sources.';
    const failing: StreamEvent[] = [];
    const chunks: FusionStreamChunk[][] = [
      [
        { type: 'error', message: 'model failed' },
        { type: 'done', citations: [] },
      ],
      [
        { type: 'token', text: abstain },
        { type: 'done', citations: [] },
      ],
    ];
    for (const list of chunks) {
      const stream = (): Observable<FusionStreamChunk> => of(...list);
      await app?.close();
      await boot(true, stream);
      const { projectId, documentId } = await seedProject(projects, USER_A);
      await projects.upload(USER_A, projectId, {
        originalName: 'Synthetic second.txt',
        buffer: syntheticFile('txt', 'second'),
      });
      agent.search.mockResolvedValue([
        { documentId, chunkId: 3, text: SYNTHETIC_TEXT, score: 0.8 },
      ]);
      const res = await post({ question: 'What is the budget?', projectId });
      failing.push(...parseSse(res.text));
    }
    const text = failing.flatMap((e) => (e.type === 'token' ? [e.text] : [])).join('');
    expect(text).toBe(abstain);
    expect(text).not.toContain('documents in this project');
  });

  it.each([
    ['declined', true, ''],
    ['no flag (older fusion)', false, '\n\nThis answer uses 1 of the 2 documents in this project.'],
  ])(
    'adds a coverage note to a decline in other words only without the flag: %s (#519)',
    async (_label, declined, note) => {
      const answer = 'The sources contain no information about the budget.';
      const stream = (): Observable<FusionStreamChunk> =>
        of<FusionStreamChunk[]>(
          { type: 'token', text: answer },
          { type: 'done', citations: [], uncited: false, ...(declined ? { declined } : {}) },
        );
      await boot(true, stream);
      const { projectId, documentId } = await seedProject(projects, USER_A);
      await projects.upload(USER_A, projectId, {
        originalName: 'Synthetic second.txt',
        buffer: syntheticFile('txt', 'second'),
      });
      agent.search.mockResolvedValue([
        { documentId, chunkId: 3, text: SYNTHETIC_TEXT, score: 0.8 },
      ]);

      const res = await post({ question: 'What is the budget?', projectId });

      const events = parseSse(res.text);
      const text = events.flatMap((e) => (e.type === 'token' ? [e.text] : [])).join('');
      expect(text).toBe(`${answer}${note}`);
      expect(done(events).uncited).toBeUndefined();
    },
  );

  it('a document deleted while the answer is made leaves no snippet in the thread', async () => {
    const seeded: { projectId?: string; documentId?: string } = {};
    await boot(
      true,
      answerStream(() =>
        projects.removeDocument(USER_A, seeded.projectId ?? '', seeded.documentId ?? ''),
      ),
    );
    const { projectId, documentId } = await seedProject(projects, USER_A);
    Object.assign(seeded, { projectId, documentId });
    agent.search.mockResolvedValue([{ documentId, chunkId: 3, text: SYNTHETIC_TEXT, score: 0.8 }]);

    const res = await post({ question: 'What is the budget?', projectId });

    const final = done(parseSse(res.text));
    expect(final.snippets.map((s) => s.id)).toEqual(['prj-0-3']);
    expect(final.thread).toBeDefined();
    const assistant = await ds
      .getRepository(MessageEntity)
      .findOneByOrFail({ id: final.thread?.messageId });
    expect(assistant.snippets).toBe('');
    expect(assistant.content).toBe('The budget is fictional [prj-0-3].');
    // The citation stays, like after a purge: the web shows it without its snippet.
    expect(JSON.parse(assistant.citations)).toEqual([{ snippetId: 'prj-0-3', positions: [24] }]);
    expect(JSON.stringify(await ds.getRepository(MessageEntity).find())).not.toContain(
      SYNTHETIC_TEXT,
    );
  });

  it('a cancelled stream stores its partial answer without the deleted document', async () => {
    const fusion$ = new Subject<FusionStreamChunk>();
    await boot(true, () => fusion$.asObservable());
    const { projectId, documentId } = await seedProject(projects, USER_A);
    agent.search.mockResolvedValue([{ documentId, chunkId: 3, text: SYNTHETIC_TEXT, score: 0.8 }]);

    const sub = chat
      .stream({ question: 'What is the budget?', projectId }, 'req-cancel', { userId: USER_A })
      .subscribe({ next: () => undefined });
    for (let i = 0; i < 100 && synthesizeStream.mock.calls.length === 0; i += 1) {
      await new Promise((r) => setTimeout(r, 5));
    }
    expect(synthesizeStream).toHaveBeenCalled();
    fusion$.next({ type: 'token', text: 'The budget is' });
    await projects.removeDocument(USER_A, projectId, documentId);
    sub.unsubscribe();

    let assistant: MessageEntity | null = null;
    for (let i = 0; i < 100 && !assistant; i += 1) {
      await new Promise((r) => setTimeout(r, 5));
      assistant = await ds.getRepository(MessageEntity).findOneBy({ role: 'assistant' });
    }
    expect(assistant).toMatchObject({ content: 'The budget is', interrupted: 1, snippets: '' });
  });

  it('a failing agent is a skipped project step, then no_sources_reached and no-results', async () => {
    await boot();
    const { projectId } = await seedProject(projects, USER_A);
    agent.search.mockRejectedValue(
      new ProjectsAgentUnavailableError('connect ECONNREFUSED 127.0.0.1:8003'),
    );

    const res = await post({ question: 'q', projectId });

    expect(res.status).toBe(201);
    expect(res.text).not.toContain('127.0.0.1');
    const events = parseSse(res.text);
    expect(phases(events)).toEqual([
      'gateway.start',
      'agent.project.fetching',
      'agent.project.skipped',
      'fusion.start',
    ]);
    const skipped = events.find(
      (e) => e.type === 'phase' && e.phase === 'agent.project.skipped',
    ) as Extract<StreamEvent, { type: 'phase' }>;
    expect(skipped.meta).toMatchObject({ reason: 'project_agent_unavailable' });
    expect(events).toContainEqual({
      type: 'error',
      source: 'gateway',
      code: 'no_sources_reached',
      message: 'No sources reached: the project search failed or returned nothing.',
    });
    const final = done(events);
    expect(final.answerCode).toBe('no_results');
    expect(final.meta.agentLatencies).toEqual({ project: null });
    expect(final.meta.agentErrors).toEqual({ project: 'project_agent_unavailable' });
    expect(synthesizeStream).not.toHaveBeenCalled();
    expectNoAgentQueried();
    expect(warn).toHaveBeenCalledWith('agent project failed: Error: project_agent_unavailable');
    expect(await stored()).toEqual({ threads: 1, messages: 2 });
  });

  it("another user's project is a JSON 404 project_not_found before any SSE header", async () => {
    await boot();
    const { projectId } = await seedProject(projects, USER_A);

    const res = await post({ question: 'q', projectId }, { user: USER_B });

    await expectRefused(res, 404, {
      statusCode: 404,
      code: 'project_not_found',
      message: 'Project not found.',
    });
  });

  it('projects turned off is a JSON 404 projects_disabled before any SSE header', async () => {
    const { projectId } = await seedProject(projects, USER_A);
    await boot(false);

    const res = await post({ question: 'q', projectId });

    await expectRefused(res, 404, { statusCode: 404, code: 'projects_disabled' });
  });

  it('a role without `documents` gets a JSON 403 before any SSE header', async () => {
    await boot();
    const { projectId } = await seedProject(projects, USER_A);

    const res = await post({ question: 'q', projectId }, { groups: [CHAT_ONLY_GROUP] });

    await expectRefused(res, 403, { code: 'feature_not_granted', feature: 'documents' });
  });

  it('projectId with sources is a JSON 400 project_sources_conflict', async () => {
    await boot();
    const { projectId } = await seedProject(projects, USER_A);

    const res = await post({ question: 'q', projectId, sources: ['confluence'] });

    await expectRefused(res, 400, {
      statusCode: 400,
      code: 'project_sources_conflict',
      field: 'projectId',
    });
  });

  it('a malformed projectId is a JSON 400 invalid_request', async () => {
    await boot();

    const res = await post({ question: 'q', projectId: '../../etc' });

    await expectRefused(res, 400, { code: 'invalid_request', field: 'projectId' });
  });
});
