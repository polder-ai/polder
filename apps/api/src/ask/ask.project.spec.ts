/**
 * POST /api/ask with a projectId (ADR 0017): the controller and AskService over the real
 * GatewayService (agent clients that fail the test when queried), the real ProjectsService and
 * ThreadsService on an in-memory database with a fake agent client, and the real
 * AccessPolicyService (flag on). Fusion is mocked.
 *
 * Pins down: the refusals (projects off, `documents` not granted, another user's project, a
 * conflict with `sources`) come before anything is stored or searched; a project question
 * queries no agent, whatever sources the role grants; the project's snippets reach fusion and
 * the thread; AskMeta has only the `project` key; a failing agent is the no-results answer
 * with `agentErrors.project`, never the agent's own error text; a document deleted while the
 * answer is made leaves no snippet in the stored message.
 */

import { BadRequestException, HttpException, Logger } from '@nestjs/common';
import type { Request } from 'express';
import { DataSource } from 'typeorm';
import type { Snippet } from '@polder-ai/shared-types';

import type { AccessPolicyService } from '../access/access-policy.service';
import { AccessDeniedException } from '../access/access.errors';
import {
  ACTOR,
  accessHarness,
  customRole,
  requestAs,
  testSettings,
} from '../access/access.test-utils';
import type { Language } from '../common/answer-texts';
import type { FusionService } from '../fusion/fusion.service';
import { MessageEntity } from '../persistence/entities/message.entity';
import { ThreadEntity } from '../persistence/entities/thread.entity';
import { UserEntity } from '../persistence/entities/user.entity';
import { createInMemoryDataSource } from '../persistence/test-utils';
import { ProjectsAgentUnavailableError } from '../projects/projects.client';
import type { ProjectsService } from '../projects/projects.service';
import { syntheticFile } from '../projects/projects.test-utils';
import type { ThreadsService } from '../threads/threads.service';

import { AskController } from './ask.controller';
import { AskService } from './ask.service';
import {
  type AgentSpies,
  type FakeProjectsAgent,
  fakeProjectsAgent,
  gatewayWithoutAgents,
  passthroughRerank,
  projectsOn,
  seedProject,
  threadsOn,
} from './project-retrieval.test-utils';

const USER_A = 'user-a';
const USER_B = 'user-b';
/** Chat and documents, but of the agents only Confluence: the project must not depend on it. */
const PROJECTS_GROUP = 'Team_Projects';
/** Chat without the `documents` feature. */
const CHAT_ONLY_GROUP = 'Team_Finance';
const SYNTHETIC_TEXT = 'Synthetic chunk about a fictional budget.';

describe('AskController — project questions', () => {
  let ds: DataSource;
  let agent: FakeProjectsAgent;
  let agents: AgentSpies;
  let threads: ThreadsService;
  let projects: ProjectsService;
  let policy: AccessPolicyService;
  let synthesize: jest.Mock;
  let controller: AskController;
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
    build();
  });

  afterEach(async () => {
    jest.restoreAllMocks();
    if (ds?.isInitialized) await ds.destroy();
  });

  function build(enabled = true, language?: Language): void {
    projects = projectsOn(ds, agent, threads, { enabled });
    const g = gatewayWithoutAgents();
    agents = g.agents;
    synthesize = jest.fn(async (_q: string, snippets: Snippet[]) => ({
      response: {
        answer: `The budget is fictional [${snippets[0].id}].`,
        citations: [{ snippetId: snippets[0].id, positions: [24] }],
      },
      fusionLatencyMs: 7,
    }));
    const fusion = { synthesize } as unknown as FusionService;
    const ask = new AskService(
      g.gateway,
      fusion,
      passthroughRerank,
      threads,
      language,
      undefined,
      projects,
    );
    controller = new AskController(ask, policy, projects);
  }

  function req(userId: string, groups = [PROJECTS_GROUP]): Request {
    return Object.assign(requestAs(groups, { url: '/api/ask' }), { userId });
  }

  async function stored(): Promise<{ threads: number; messages: number }> {
    return {
      threads: await ds.getRepository(ThreadEntity).count(),
      messages: await ds.getRepository(MessageEntity).count(),
    };
  }

  async function rejection(p: Promise<unknown>): Promise<HttpException> {
    const err = await p.then(
      () => undefined,
      (e: unknown) => e,
    );
    expect(err).toBeInstanceOf(HttpException);
    return err as HttpException;
  }

  function expectNoAgentQueried(): void {
    expect(agents.confluence).not.toHaveBeenCalled();
    expect(agents.jira).not.toHaveBeenCalled();
    expect(agents.filesystem).not.toHaveBeenCalled();
  }

  it("answers from the user's project only: snippets reach fusion and the thread, meta has only `project`", async () => {
    const { projectId, documentId } = await seedProject(projects, USER_A);
    agent.search.mockResolvedValue([{ documentId, chunkId: 3, text: SYNTHETIC_TEXT, score: 0.8 }]);

    const res = await controller.post(
      { question: 'What is the budget?', projectId, topK: 4 },
      req(USER_A),
    );

    expect(agent.search).toHaveBeenCalledWith(
      projectId,
      'What is the budget?',
      4,
      expect.objectContaining({ requestId: expect.any(String) }),
    );
    expectNoAgentQueried();
    const expected: Snippet = {
      id: 'prj-0-3',
      source: 'project',
      title: 'Synthetic notes.txt',
      url: '',
      score: 0.8,
      text: SYNTHETIC_TEXT,
      metadata: { projectId, documentId },
    };
    expect(synthesize).toHaveBeenCalledWith(
      'What is the budget?',
      [expected],
      expect.any(String),
      undefined,
      false,
      expect.any(String),
    );
    expect(res.snippets).toEqual([expected]);
    expect(res.citations).toEqual([{ snippetId: 'prj-0-3', positions: [24] }]);
    expect(Object.keys(res.meta.agentLatencies)).toEqual(['project']);
    expect(typeof res.meta.agentLatencies['project']).toBe('number');
    expect(res.meta.agentErrors).toBeUndefined();
    expect(res.answerCode).toBeUndefined();

    // The thread stores the project snippets like agent snippets.
    const assistant = await ds.getRepository(MessageEntity).findOneByOrFail({ role: 'assistant' });
    expect(JSON.parse(assistant.snippets)).toEqual([expected]);
  });

  describe('an overview question asks fusion to skip its relevance gate (#455)', () => {
    const OVERVIEW = 'List all documents in this project with one sentence each';

    it('sends inventory for a project overview question', async () => {
      const { projectId, documentId } = await seedProject(projects, USER_A);
      agent.search.mockResolvedValue([
        { documentId, chunkId: 3, text: SYNTHETIC_TEXT, score: 0.8 },
      ]);

      await controller.post({ question: OVERVIEW, projectId }, req(USER_A));

      expect(synthesize).toHaveBeenCalledTimes(1);
      expect(synthesize.mock.calls[0][4]).toBe(true);
    });

    it('does not send it for a project content question', async () => {
      const { projectId, documentId } = await seedProject(projects, USER_A);
      agent.search.mockResolvedValue([
        { documentId, chunkId: 3, text: SYNTHETIC_TEXT, score: 0.8 },
      ]);

      await controller.post({ question: 'What is the budget?', projectId }, req(USER_A));

      expect(synthesize).toHaveBeenCalledTimes(1);
      expect(synthesize.mock.calls[0][4]).toBe(false);
    });

    it('does not send it for the same question under All sources', async () => {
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

      await controller.post({ question: OVERVIEW }, req(USER_A));

      expect(agents.confluence).toHaveBeenCalled();
      expect(synthesize).toHaveBeenCalledTimes(1);
      expect(synthesize.mock.calls[0][4]).toBe(false);
    });
  });

  it('keeps every project hit through rerank and says when the answer used fewer documents (#318)', async () => {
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

    const res = await controller.post({ question: 'What is the budget?', projectId }, req(USER_A));

    expect(agent.search.mock.calls[0][2]).toBe(8);
    expect(rerank).toHaveBeenCalledWith(
      'What is the budget?',
      expect.any(Array),
      expect.objectContaining({ topK: 2 }),
    );
    expect(res.answer).toBe(
      'The budget is fictional [prj-0-3].\n\nThis answer uses 1 of the 2 documents in this project.',
    );
    expect(res.citations).toEqual([{ snippetId: 'prj-0-3', positions: [24] }]);
  });

  it('counts only the documents the model read when fusion left snippets out (#381)', async () => {
    const { projectId, documentId } = await seedProject(projects, USER_A);
    const second = await projects.upload(USER_A, projectId, {
      originalName: 'Synthetic second.txt',
      buffer: syntheticFile('txt', 'second'),
    });
    agent.search.mockResolvedValue([
      { documentId, chunkId: 3, text: SYNTHETIC_TEXT, score: 0.8 },
      { documentId: second.document.id, chunkId: 5, text: SYNTHETIC_TEXT, score: 0.7 },
    ]);
    // An older fusion without the field: both documents count as used, no note.
    const old = await controller.post({ question: 'What is the budget?', projectId }, req(USER_A));
    expect(old.answer).toBe('The budget is fictional [prj-0-3].');
    expect(old.snippets).toHaveLength(2);

    synthesize.mockImplementationOnce(async (_q: string, snippets: Snippet[]) => ({
      response: {
        answer: `The budget is fictional [${snippets[0].id}].`,
        citations: [{ snippetId: snippets[0].id, positions: [24] }],
        droppedSnippetIds: [snippets[1].id],
      },
      fusionLatencyMs: 7,
    }));
    const res = await controller.post({ question: 'What is the budget?', projectId }, req(USER_A));

    expect(synthesize.mock.calls[1][1]).toHaveLength(2);
    expect(res.answer).toBe(
      'The budget is fictional [prj-0-3].\n\nThis answer uses 1 of the 2 documents in this project.',
    );
    // The source list and the thread hold what the model read, not the snippet it never saw.
    expect(res.snippets.map((s) => s.id)).toEqual(['prj-0-3']);
    const message = await ds
      .getRepository(MessageEntity)
      .findOneByOrFail({ role: 'assistant', content: res.answer });
    expect((JSON.parse(message.snippets) as Snippet[]).map((s) => s.id)).toEqual(['prj-0-3']);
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
      build(true, language);
      const { projectId, documentId } = await seedProject(projects, USER_A);
      await projects.upload(USER_A, projectId, {
        originalName: 'Synthetic second.txt',
        buffer: syntheticFile('txt', 'second'),
      });
      agent.search.mockResolvedValue([
        { documentId, chunkId: 3, text: SYNTHETIC_TEXT, score: 0.8 },
      ]);
      const answer = (finishReason: 'stop' | 'length' | null) =>
        synthesize.mockImplementationOnce(async (_q: string, snippets: Snippet[]) => ({
          response: {
            answer: `The first report [${snippets[0].id}], the sec`,
            citations: [{ snippetId: snippets[0].id, positions: [17] }],
            finishReason,
          },
          fusionLatencyMs: 7,
        }));

      answer('length');
      const res = await controller.post({ question: 'List the reports.', projectId }, req(USER_A));
      // The cut-off note first, next to the broken line, then the coverage note.
      expect(res.answer).toBe(`The first report [prj-0-3], the sec${cutOff}${coverage}`);
      await ds
        .getRepository(MessageEntity)
        .findOneByOrFail({ role: 'assistant', content: res.answer });

      for (const reason of ['stop', null] as const) {
        answer(reason);
        const ended = await controller.post(
          { question: 'List the reports.', projectId },
          req(USER_A),
        );
        expect(ended.answer).toBe(`The first report [prj-0-3], the sec${coverage}`);
      }
    },
  );

  it('a document deleted while the answer is made leaves no snippet in the thread', async () => {
    const { projectId, documentId } = await seedProject(projects, USER_A);
    agent.search.mockResolvedValue([{ documentId, chunkId: 3, text: SYNTHETIC_TEXT, score: 0.8 }]);
    const answer = synthesize.getMockImplementation();
    synthesize.mockImplementationOnce(async (...args: unknown[]) => {
      await projects.removeDocument(USER_A, projectId, documentId);
      return answer?.(...args);
    });

    const res = await controller.post({ question: 'What is the budget?', projectId }, req(USER_A));

    expect(res.snippets.map((s) => s.id)).toEqual(['prj-0-3']);
    const assistant = await ds.getRepository(MessageEntity).findOneByOrFail({ role: 'assistant' });
    expect(assistant.snippets).toBe('');
    expect(assistant.content).toBe('The budget is fictional [prj-0-3].');
    // The citation stays, like after a purge: the web shows it without its snippet.
    expect(JSON.parse(assistant.citations)).toEqual([{ snippetId: 'prj-0-3', positions: [24] }]);
  });

  it('a failing agent is the no-results answer with agentErrors.project, never its error text', async () => {
    const { projectId } = await seedProject(projects, USER_A);
    agent.search.mockRejectedValue(
      new ProjectsAgentUnavailableError('connect ECONNREFUSED 127.0.0.1:8003'),
    );

    const res = await controller.post({ question: 'q', projectId }, req(USER_A));

    expect(res.answerCode).toBe('no_results');
    expect(res.snippets).toEqual([]);
    expect(res.meta.agentLatencies).toEqual({ project: null });
    expect(res.meta.agentErrors).toEqual({ project: 'project_agent_unavailable' });
    expect(JSON.stringify(res)).not.toContain('127.0.0.1');
    expect(synthesize).not.toHaveBeenCalled();
    expectNoAgentQueried();
    expect(warn).toHaveBeenCalledWith('agent project failed: Error: project_agent_unavailable');
    // Question and fixed answer are stored as for agents.
    expect(await stored()).toEqual({ threads: 1, messages: 2 });
  });

  it("another user's project is a 404 project_not_found before anything is stored or searched", async () => {
    const { projectId } = await seedProject(projects, USER_A);

    const err = await rejection(controller.post({ question: 'q', projectId }, req(USER_B)));

    expect(err.getStatus()).toBe(404);
    expect(err.getResponse()).toEqual({
      statusCode: 404,
      code: 'project_not_found',
      message: 'Project not found.',
    });
    expect(agent.search).not.toHaveBeenCalled();
    expect(await stored()).toEqual({ threads: 0, messages: 0 });
  });

  it('an unknown project is the same 404', async () => {
    const err = await rejection(
      controller.post(
        { question: 'q', projectId: 'dddddddd-dddd-4ddd-8ddd-dddddddddddd' },
        req(USER_A),
      ),
    );
    expect(err.getResponse()).toMatchObject({ code: 'project_not_found' });
  });

  it('projects turned off is a 404 projects_disabled', async () => {
    const { projectId } = await seedProject(projects, USER_A);
    build(false);

    const err = await rejection(controller.post({ question: 'q', projectId }, req(USER_A)));

    expect(err.getStatus()).toBe(404);
    expect(err.getResponse()).toMatchObject({ code: 'projects_disabled' });
    expect(agent.search).not.toHaveBeenCalled();
    expect(await stored()).toEqual({ threads: 0, messages: 0 });
  });

  it('a role without `documents` gets 403 feature_not_granted, even for its own project', async () => {
    const { projectId } = await seedProject(projects, USER_A);

    const err = await rejection(
      controller.post({ question: 'q', projectId }, req(USER_A, [CHAT_ONLY_GROUP])),
    );

    expect(err).toBeInstanceOf(AccessDeniedException);
    expect((err as AccessDeniedException).body).toMatchObject({
      code: 'feature_not_granted',
      feature: 'documents',
    });
    expect(agent.search).not.toHaveBeenCalled();
    expect(await stored()).toEqual({ threads: 0, messages: 0 });
  });

  it('projectId with sources is a 400 project_sources_conflict, nothing stored', async () => {
    const { projectId } = await seedProject(projects, USER_A);

    const err = await rejection(
      controller.post({ question: 'q', projectId, sources: ['confluence'] }, req(USER_A)),
    );

    expect(err).toBeInstanceOf(BadRequestException);
    expect(err.getResponse()).toMatchObject({
      statusCode: 400,
      code: 'project_sources_conflict',
      field: 'projectId',
    });
    expect(agent.search).not.toHaveBeenCalled();
    expect(await stored()).toEqual({ threads: 0, messages: 0 });
  });
});
