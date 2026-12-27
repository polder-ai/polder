/**
 * Calculations over a project's documents (#319, ADR 0023) on POST /api/chat/stream, in a real
 * Nest application: the real ChatStreamController, CalculationStreamService, ProjectsService and
 * ThreadsService on an in-memory database, the real AccessPolicyService (flag on), and a fake
 * agent client whose `startCalculation` resolves to NDJSON events. ChatStreamService is a stub
 * that fails the test when a calculation reaches it. A middleware stands in for the AuthGuard.
 *
 * Pins down: every refusal (400 calculation_requires_project, 400 for an unknown mode, 404
 * projects_disabled, 403 documents, 404 project_not_found, 409 calculation_unavailable while the
 * agent does not calculate, 429 calculation_busy from the agent) is plain JSON before any SSE
 * header, with nothing stored and never an ordinary answer; the calculation.* phases with the
 * reading progress; the documents sent in period order with `ordered` and the answer
 * language (the saved one, else the page's, else the platform's); the Markdown answer, its snippets and citations in the done event and the thread,
 * with the summary on the done event only; time limit and an unavailable model end the stream
 * with their codes and the thread, and store no answer; Stop aborts the agent's request; a
 * document deleted while calculating leaves no snippet in the thread; and parseAskRequest's
 * mode rules.
 */

import { INestApplication, Logger } from '@nestjs/common';
import { Test } from '@nestjs/testing';
import type { NextFunction, Request, Response } from 'express';
import request from 'supertest';
import { DataSource } from 'typeorm';
import type { StreamEvent } from '@polder-ai/shared-types';

import { AccessPolicyService } from '../access/access-policy.service';
import { ACTOR, accessHarness, customRole, testSettings } from '../access/access.test-utils';
import { AskRequestValidationError, parseAskRequest } from '../ask/ask.dto';
import {
  type FakeProjectsAgent,
  fakeProjectsAgent,
  projectsOn,
  threadsOn,
} from '../ask/project-retrieval.test-utils';
import { CALCULATION_TEXTS, type Language } from '../common/answer-texts';
import { openStream, until } from '../common/stream-client.test-utils';
import { DEFAULT_GUARDS, PII_KINDS } from '../guards/guards.config';
import { GuardsService } from '../guards/guards.service';
import { MessageEntity } from '../persistence/entities/message.entity';
import { ThreadEntity } from '../persistence/entities/thread.entity';
import { UserEntity } from '../persistence/entities/user.entity';
import { createInMemoryDataSource } from '../persistence/test-utils';
import {
  type AgentCalculationBody,
  type AgentCalculationEvent,
  type AgentCalculationRow,
  type ProjectsAgentClient,
  type ProjectsCallOptions,
  ProjectsAgentHttpError,
  ProjectsAgentUnavailableError,
  ProjectsCalculationBusyError,
  ProjectsCalculationTimeoutError,
} from '../projects/projects.client';
import { ProjectsService } from '../projects/projects.service';
import { syntheticFile } from '../projects/projects.test-utils';
import type { ThreadsService } from '../threads/threads.service';

import { CalculationStreamService } from './calculation-stream.service';
import { ChatStreamController } from './chat-stream.controller';
import { ChatStreamService } from './chat-stream.service';

const USER_A = 'user-a';
const USER_B = 'user-b';
const PROJECTS_GROUP = 'Team_Projects';
const CHAT_ONLY_GROUP = 'Team_Finance';
const QUESTION = 'What is the average price of Example grain A?';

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

function parseSse(text: string): StreamEvent[] {
  return text
    .split('\n\n')
    .map((frame) => frame.split('\n').find((line) => line.startsWith('data: ')))
    .filter((line): line is string => line !== undefined)
    .map((line) => JSON.parse(line.slice('data: '.length)) as StreamEvent);
}

type CalculateFn = (
  projectId: string,
  body: AgentCalculationBody,
  options: ProjectsCallOptions,
) => AsyncGenerator<AgentCalculationEvent>;

/** The `result` line for `body`: every document used with value 0.2<n>, except those in `missing`. */
function resultFor(body: AgentCalculationBody, missing: string[] = []): AgentCalculationEvent {
  const rows: AgentCalculationRow[] = body.documentIds.map((documentId, i) =>
    missing.includes(documentId)
      ? { documentId, status: 'not_found', value: null, unit: null, currency: null, excerpt: null }
      : {
          documentId,
          status: 'used',
          value: `0.2${i}`,
          unit: 'kg',
          currency: 'EUR',
          excerpt: `Example grain A 0,2${i}`,
        },
  );
  return {
    type: 'result',
    result: {
      request: { item: 'Example grain A', measure: 'price', operations: ['average'] },
      rows,
      results: [{ operation: 'average', value: '0.205', display: '0.205' }],
      notes: [],
      currency: 'EUR',
      unit: 'kg',
      documentsUsed: rows.filter((r) => r.status === 'used').length,
      documentsTotal: rows.length,
      explanation: null,
      refusal: null,
    },
  };
}

describe('calculations on POST /api/chat/stream (#319)', () => {
  let ds: DataSource;
  let app: INestApplication | undefined;
  let agent: FakeProjectsAgent;
  let threads: ThreadsService;
  let projects: ProjectsService;
  let policy: AccessPolicyService;
  let calculate: jest.Mock<ReturnType<CalculateFn>, Parameters<CalculateFn>>;
  let startCalculation: jest.Mock;
  let chatStream: jest.Mock;
  let calculations: CalculationStreamService;
  let guards: GuardsService;

  beforeEach(async () => {
    jest.spyOn(Logger.prototype, 'log').mockImplementation(() => undefined);
    jest.spyOn(Logger.prototype, 'warn').mockImplementation(() => undefined);
    guards = new GuardsService();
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
    agent.features.mockResolvedValue({ available: true, calculate: true });
    threads = threadsOn(ds);
    projects = projectsOn(ds, agent, threads);
    calculate = jest.fn(async function* (_pid: string, body: AgentCalculationBody) {
      const total = body.documentIds.length;
      for (let done = 1; done <= total; done += 1) yield { type: 'progress', done, total };
      yield resultFor(body);
    } as CalculateFn);
    startCalculation = jest.fn(
      async (pid: string, body: AgentCalculationBody, options: ProjectsCallOptions) =>
        calculate(pid, body, options),
    );
  });

  afterEach(async () => {
    await app?.close();
    app = undefined;
    jest.restoreAllMocks();
    if (ds?.isInitialized) await ds.destroy();
  });

  /** `language`: the platform language; `saved`: the answer language an admin saved. */
  async function boot(enabled = true, language: Language = 'en', saved?: Language): Promise<void> {
    const served = projectsOn(ds, agent, threads, { enabled });
    calculations = new CalculationStreamService(
      served,
      { startCalculation } as unknown as ProjectsAgentClient,
      threads,
      () => language,
      () => saved,
      guards,
    );
    chatStream = jest.fn(() => {
      throw new Error('a calculation reached ChatStreamService');
    });
    const moduleRef = await Test.createTestingModule({
      controllers: [ChatStreamController],
      providers: [
        { provide: ChatStreamService, useValue: { stream: chatStream } },
        { provide: CalculationStreamService, useValue: calculations },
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

  /** A project of USER_A holding `names` (synthetic files), uploaded in this order. */
  async function seed(names: string[]): Promise<{ projectId: string; ids: Map<string, string> }> {
    const project = await projects.create(USER_A, 'Price lists');
    const ids = new Map<string, string>();
    for (const [i, name] of names.entries()) {
      const ext = name.endsWith('.txt') ? 'txt' : 'xlsx';
      const added = await projects.upload(USER_A, project.id, {
        originalName: name,
        buffer: syntheticFile(ext, i),
      });
      ids.set(name, added.document.id);
    }
    return { projectId: project.id, ids };
  }

  async function stored(): Promise<{ threads: number; messages: number }> {
    return {
      threads: await ds.getRepository(ThreadEntity).count(),
      messages: await ds.getRepository(MessageEntity).count(),
    };
  }

  async function expectRefused(
    res: request.Response,
    status: number,
    body: Record<string, unknown>,
  ): Promise<void> {
    expect(res.status).toBe(status);
    expect(res.headers['content-type']).toMatch(/^application\/json/);
    expect(res.text).not.toContain('event:');
    expect(res.body).toMatchObject(body);
    expect(calculate).not.toHaveBeenCalled();
    expect(chatStream).not.toHaveBeenCalled();
    expect(chatStream).not.toHaveBeenCalled();
    expect(await stored()).toEqual({ threads: 0, messages: 0 });
  }

  function phases(events: StreamEvent[]): string[] {
    return events.flatMap((e) => (e.type === 'phase' ? [e.phase] : []));
  }

  function lastEvent(events: StreamEvent[]): StreamEvent {
    return events[events.length - 1];
  }

  describe('refusals before any SSE header', () => {
    it('400 calculation_requires_project without a projectId', async () => {
      await boot();
      const res = await post({ question: QUESTION, mode: 'calculate' });
      await expectRefused(res, 400, { code: 'calculation_requires_project', field: 'mode' });
    });

    it('400 invalid_request for an unknown mode', async () => {
      await boot();
      const { projectId } = await seed(['a.xlsx']);
      const res = await post({ question: QUESTION, projectId, mode: 'compute' });
      expect(res.status).toBe(400);
      expect(res.body).toMatchObject({ code: 'invalid_request', field: 'mode' });
      expect(calculate).not.toHaveBeenCalled();
    });

    it('404 projects_disabled while projects are off', async () => {
      await boot(false);
      const res = await post({
        question: QUESTION,
        projectId: 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa',
        mode: 'calculate',
      });
      await expectRefused(res, 404, { code: 'projects_disabled' });
    });

    it('403 without the documents feature', async () => {
      await boot();
      const { projectId } = await seed(['a.xlsx']);
      const res = await post(
        { question: QUESTION, projectId, mode: 'calculate' },
        { groups: [CHAT_ONLY_GROUP] },
      );
      await expectRefused(res, 403, { code: 'feature_not_granted' });
    });

    it('404 project_not_found for a project of another user', async () => {
      await boot();
      const { projectId } = await seed(['a.xlsx']);
      const res = await post(
        { question: QUESTION, projectId, mode: 'calculate' },
        { user: USER_B },
      );
      await expectRefused(res, 404, { code: 'project_not_found' });
    });

    it('409 calculation_unavailable while the agent does not calculate, never an ordinary answer', async () => {
      agent.features.mockResolvedValue({ available: true, calculate: false });
      await boot();
      const { projectId } = await seed(['a.xlsx']);
      const res = await post({ question: QUESTION, projectId, mode: 'calculate' });
      await expectRefused(res, 409, { code: 'calculation_unavailable' });
      expect(startCalculation).not.toHaveBeenCalled();
    });

    it.each([
      [
        'another calculation runs on the agent',
        new ProjectsCalculationBusyError(10),
        429,
        'calculation_busy',
        '10',
      ],
      [
        'it is busy and does not say for how long',
        new ProjectsCalculationBusyError(),
        429,
        'calculation_busy',
        undefined,
      ],
      [
        'the agent has calculations off',
        new ProjectsAgentHttpError(409, 'calculation_unavailable'),
        409,
        'calculation_unavailable',
        undefined,
      ],
      [
        'the agent cannot be reached',
        new ProjectsAgentUnavailableError('unreachable'),
        409,
        'calculation_unavailable',
        undefined,
      ],
    ])('refuses before the stream when %s', async (_what, err, status, code, retryAfter) => {
      await boot();
      const { projectId } = await seed(['a.xlsx']);
      startCalculation.mockRejectedValue(err);
      const res = await post({ question: QUESTION, projectId, mode: 'calculate' });
      await expectRefused(res, status, { code, statusCode: status });
      expect(res.headers['retry-after']).toBe(retryAfter);
      expect(startCalculation).toHaveBeenCalledTimes(1);
    });
  });

  it('streams the reading progress and a cited table, stores the answer, and sends the summary', async () => {
    await boot();
    const names = ['period-10.xlsx', 'period-2.xlsx', 'period-1.xlsx'];
    const { projectId, ids } = await seed(names);
    const ordered = ['period-1.xlsx', 'period-2.xlsx', 'period-10.xlsx'].map((n) => ids.get(n)!);

    const res = await post({ question: QUESTION, projectId, mode: 'calculate' });

    expect(res.status).toBe(201);
    expect(res.headers['content-type']).toMatch(/^text\/event-stream/);
    expect(chatStream).not.toHaveBeenCalled();
    expect(calculate).toHaveBeenCalledTimes(1);
    const [pid, body, options] = calculate.mock.calls[0];
    expect(pid).toBe(projectId);
    expect(body).toEqual({
      question: QUESTION,
      language: 'en',
      documentIds: ordered,
      ordered: true,
      // Each document's period key from its name, never the name (#353).
      periods: [1, 2, 10].map((n) => ({ kind: 'period:none', parts: [0, n] })),
    });
    expect(options.signal).toBeInstanceOf(AbortSignal);

    const events = parseSse(res.text);
    expect(phases(events)).toEqual([
      'calculation.start',
      'calculation.reading',
      'calculation.reading',
      'calculation.reading',
      'calculation.explaining',
    ]);
    const reading = events.filter((e) => e.type === 'phase' && e.phase === 'calculation.reading');
    expect(reading.map((e) => (e as Extract<StreamEvent, { type: 'phase' }>).meta)).toEqual([
      { done: 1, total: 3 },
      { done: 2, total: 3 },
      { done: 3, total: 3 },
    ]);
    const text = events.flatMap((e) => (e.type === 'token' ? [e.text] : [])).join('');
    expect(text).toContain('| period-1.xlsx | € 0.20 / kg | [prj-0-0] |');
    expect(text).toContain('| period-10.xlsx | € 0.22 / kg | [prj-2-0] |');
    expect(text).toContain(`Used 3 of 3 documents.\n\n*${CALCULATION_TEXTS.en.firstVersion}*`);
    expect(text.endsWith(`*${CALCULATION_TEXTS.en.firstVersion}*`)).toBe(true);

    const done = lastEvent(events) as Extract<StreamEvent, { type: 'done' }>;
    expect(done.type).toBe('done');
    expect(done.snippets.map((s) => s.metadata['documentId'])).toEqual(ordered);
    expect(done.citations[0]).toEqual({
      snippetId: 'prj-0-0',
      positions: [text.indexOf('[prj-0-0]')],
    });
    expect(done.calculation).toMatchObject({
      item: 'Example grain A',
      documentsUsed: 3,
      documentsTotal: 3,
      results: [{ operation: 'average', value: '0.205', display: '0.205' }],
      notes: [],
    });
    expect(Object.keys(done.meta.agentLatencies)).toEqual(['project']);
    expect(done.thread).toBeDefined();

    const assistant = await ds.getRepository(MessageEntity).findOneByOrFail({ role: 'assistant' });
    expect(assistant.id).toBe(done.thread?.messageId);
    expect(assistant.content).toBe(text);
    expect(JSON.parse(assistant.snippets)).toEqual(done.snippets);
    expect(JSON.parse(assistant.citations)).toEqual(done.citations);
    expect(assistant.content).not.toContain('calculation');
    const user = await ds.getRepository(MessageEntity).findOneByOrFail({ role: 'user' });
    expect(user.content).toBe(QUESTION);
  });

  it('says which document gave no value, in the platform language (nl)', async () => {
    await boot(true, 'nl');
    const { projectId, ids } = await seed(['b.xlsx', 'a.xlsx']);
    calculate.mockImplementation(async function* (_pid, body) {
      yield resultFor(body, [ids.get('b.xlsx')!]);
    });

    const res = await post({ question: QUESTION, projectId, mode: 'calculate' });

    expect(calculate.mock.calls[0][1].language).toBe('nl');
    // No period in the names: natural order, and `change` is not allowed.
    expect(calculate.mock.calls[0][1].documentIds).toEqual([ids.get('a.xlsx'), ids.get('b.xlsx')]);
    expect(calculate.mock.calls[0][1].ordered).toBe(false);
    const events = parseSse(res.text);
    const text = events.flatMap((e) => (e.type === 'token' ? [e.text] : [])).join('');
    expect(text).toContain('| Document | Waarde | Bron |');
    expect(
      text.endsWith(
        '1 van 2 documenten gebruikt. Niet gebruikt: b.xlsx (geen waarde gevonden).' +
          `\n\n*${CALCULATION_TEXTS.nl.firstVersion}*`,
      ),
    ).toBe(true);
    const done = lastEvent(events) as Extract<StreamEvent, { type: 'done' }>;
    expect(done.calculation?.rows).toEqual([
      { documentId: ids.get('a.xlsx'), status: 'used', value: '0.20', snippetId: 'prj-0-0' },
      { documentId: ids.get('b.xlsx'), status: 'not_found' },
    ]);
  });

  describe('the answer language (#319: a Dutch page on a fresh installation)', () => {
    async function answerIn(body: Record<string, unknown>): Promise<string> {
      const { projectId } = await seed(['period-1.xlsx', 'period-2.xlsx']);
      const res = await post({ question: QUESTION, projectId, mode: 'calculate', ...body });
      const events = parseSse(res.text);
      return events.flatMap((e) => (e.type === 'token' ? [e.text] : [])).join('');
    }

    it("follows the page's language while no answer language is saved, numbers included", async () => {
      await boot(true, 'en');
      const text = await answerIn({ language: 'nl' });
      expect(calculate.mock.calls[0][1].language).toBe('nl');
      expect(text).toContain('| Document | Waarde | Bron |');
      expect(text).toContain('| period-1.xlsx | € 0,20 / kg | [prj-0-0] |');
      expect(text).toContain('2 van 2 documenten gebruikt.');
      expect(text.endsWith(`*${CALCULATION_TEXTS.nl.firstVersion}*`)).toBe(true);
    });

    it('keeps the answer language an admin saved, whatever the page', async () => {
      await boot(true, 'nl', 'en');
      const text = await answerIn({ language: 'nl' });
      expect(calculate.mock.calls[0][1].language).toBe('en');
      expect(text).toContain('| period-1.xlsx | € 0.20 / kg | [prj-0-0] |');
      expect(text.endsWith(`*${CALCULATION_TEXTS.en.firstVersion}*`)).toBe(true);
    });

    it('uses the platform language when the page sends none', async () => {
      await boot(true, 'nl');
      const text = await answerIn({});
      expect(calculate.mock.calls[0][1].language).toBe('nl');
      expect(text).toContain('| period-1.xlsx | € 0,20 / kg | [prj-0-0] |');
    });

    it('refuses a language it has no texts for, before any SSE header', async () => {
      await boot();
      const { projectId } = await seed(['a.xlsx']);
      const res = await post({ question: QUESTION, projectId, mode: 'calculate', language: 'de' });
      await expectRefused(res, 400, { code: 'invalid_request', field: 'language' });
    });
  });

  it.each([
    ['the time limit', 'calculation_time_limit'],
    ["the gateway's time limit", 'calculation_time_limit'],
    ['an unavailable model', 'calculation_unavailable'],
    ['an unknown agent error', 'stream_failed'],
  ])(
    'ends with %s as a fatal error naming the thread, and stores the failure, no answer',
    async (what, code) => {
      await boot();
      const { projectId } = await seed(['a.xlsx']);
      calculate.mockImplementation(async function* () {
        yield { type: 'progress', done: 0, total: 1 };
        if (what === "the gateway's time limit") throw new ProjectsCalculationTimeoutError();
        const agentCode =
          code === 'calculation_time_limit'
            ? 'time_limit'
            : code === 'calculation_unavailable'
              ? 'model_unavailable'
              : 'something_new';
        yield { type: 'error', code: agentCode };
      });

      const events = parseSse(
        (await post({ question: QUESTION, projectId, mode: 'calculate' })).text,
      );

      const thread = await ds.getRepository(ThreadEntity).findOneByOrFail({});
      expect(lastEvent(events)).toEqual({
        type: 'error',
        source: 'fatal',
        code,
        message: expect.any(String),
        threadId: thread.id,
      });
      expect(events.some((e) => e.type === 'token' || e.type === 'done')).toBe(false);
      // The question is stored, the answer is not: the failure is, with its code only (#389).
      expect(await stored()).toEqual({ threads: 1, messages: 2 });
      const rows = await ds.getRepository(MessageEntity).find({ order: { createdAt: 'ASC' } });
      expect(rows.map((m) => [m.role, m.content])).toEqual([
        ['user', QUESTION],
        ['error', code],
      ]);
      // A reload knows it was a calculation, so a retry calculates again (#458).
      const { messages } = await threads.detail(USER_A, thread.id);
      expect(messages.map((m) => m.ask)).toEqual([{ mode: 'calculate', projectId }, undefined]);
    },
  );

  it('never logs the question, a name or a value', async () => {
    await boot();
    const log = jest.spyOn(Logger.prototype, 'log');
    const warn = jest.spyOn(Logger.prototype, 'warn');
    const { projectId } = await seed(['Secret supplier.xlsx']);
    await post({ question: QUESTION, projectId, mode: 'calculate' });
    calculate.mockImplementation(async function* () {
      yield { type: 'error', code: 'time_limit' };
    });
    await post({ question: QUESTION, projectId, mode: 'calculate' });
    const logged = JSON.stringify([...log.mock.calls, ...warn.mock.calls]);
    expect(logged).toContain('calculation');
    for (const secret of ['Example grain', 'Secret supplier', '0.205', '0,20']) {
      expect(logged).not.toContain(secret);
    }
  });

  it("aborts the agent's request when the client stops", async () => {
    await boot();
    const { projectId } = await seed(['a.xlsx', 'b.xlsx']);
    let seen: AbortSignal | undefined;
    let resume: () => void = () => undefined;
    calculate.mockImplementation(async function* (_pid, _body, options) {
      seen = options.signal;
      yield { type: 'progress', done: 1, total: 2 };
      await new Promise<void>((resolve) => {
        resume = resolve;
        options.signal?.addEventListener('abort', () => resolve());
      });
    });
    const events: StreamEvent[] = [];
    const stream = await calculations.start(
      { question: QUESTION, projectId, mode: 'calculate' },
      'req-1',
      { userId: USER_A },
    );
    const sub = stream.subscribe((evt) => {
      events.push(evt);
      if (evt.type === 'phase' && evt.phase === 'calculation.reading') sub.unsubscribe();
    });
    await new Promise((r) => setTimeout(r, 50));
    expect(seen?.aborted).toBe(true);
    resume();
    await new Promise((r) => setTimeout(r, 20));
    expect(phases(events)).toEqual(['calculation.start', 'calculation.reading']);
    expect(await ds.getRepository(MessageEntity).countBy({ role: 'assistant' })).toBe(0);
    // A stop is no failure (#389).
    expect(await ds.getRepository(MessageEntity).countBy({ role: 'error' })).toBe(0);
  });

  it("aborts the agent's request when the client leaves the connection (#513)", async () => {
    await boot();
    await app!.listen(0, '127.0.0.1');
    const { projectId } = await seed(['a.xlsx', 'b.xlsx']);
    let seen: AbortSignal | undefined;
    let ended = false;
    calculate.mockImplementation(async function* (_pid, _body, options) {
      seen = options.signal;
      yield { type: 'progress', done: 1, total: 2 };
      await new Promise<void>((resolve) => {
        options.signal?.addEventListener('abort', () => resolve());
      });
      ended = true;
    });
    const client = openStream(
      app!,
      '/api/chat/stream',
      { question: QUESTION, projectId, mode: 'calculate' },
      { 'x-test-user': USER_A, 'x-test-groups': PROJECTS_GROUP },
    );
    await until('the reading progress', () => client.text().includes('calculation.reading'));
    expect(seen?.aborted).toBe(false);

    client.leave();

    await until('the calculation to be aborted', () => seen?.aborted === true && ended);
    await new Promise((resolve) => setImmediate(resolve));
    expect(await ds.getRepository(MessageEntity).countBy({ role: 'assistant' })).toBe(0);
    expect(await ds.getRepository(MessageEntity).countBy({ role: 'error' })).toBe(0);
  });

  it('stores no snippet of a document deleted while the calculation ran', async () => {
    await boot();
    const { projectId, ids } = await seed(['a.xlsx', 'b.xlsx']);
    calculate.mockImplementation(async function* (_pid, body) {
      await projects.removeDocument(USER_A, projectId, ids.get('b.xlsx')!);
      yield resultFor(body);
    });

    const events = parseSse(
      (await post({ question: QUESTION, projectId, mode: 'calculate' })).text,
    );

    const done = lastEvent(events) as Extract<StreamEvent, { type: 'done' }>;
    expect(done.snippets).toHaveLength(2);
    const assistant = await ds.getRepository(MessageEntity).findOneByOrFail({ role: 'assistant' });
    expect(
      (JSON.parse(assistant.snippets) as { metadata: Record<string, string> }[]).map(
        (s) => s.metadata['documentId'],
      ),
    ).toEqual([ids.get('a.xlsx')]);
  });

  describe('redaction of personal data (#284, ADR 0028)', () => {
    /** One document whose figure and whose neighbor in the excerpt both look like a phone number. */
    async function calculateRedacted(): Promise<StreamEvent[]> {
      calculate.mockImplementation(async function* (_pid: string, body: AgentCalculationBody) {
        const line = resultFor(body) as Extract<AgentCalculationEvent, { type: 'result' }>;
        line.result.rows[0] = {
          ...line.result.rows[0],
          value: '612345678',
          excerpt: 'Example grain A | 0612345678 | tel 06-87654321 | jan@example.com',
        };
        line.result.results = [
          { operation: 'average', value: '612345678', display: '612,345,678' },
        ];
        yield line;
      });
      await boot();
      const { projectId } = await seed(['jan@example.com.xlsx']);
      return parseSse((await post({ question: QUESTION, projectId, mode: 'calculate' })).text);
    }

    it('keeps the figures, and redacts the names and excerpts around them', async () => {
      guards = new GuardsService({ ...DEFAULT_GUARDS, pii: { redact: [...PII_KINDS] } });
      const events = await calculateRedacted();

      const text = events.flatMap((e) => (e.type === 'token' ? [e.text] : [])).join('');
      expect(text).toContain('**€ 612,345,678 / kg**');
      expect(text).toContain('| EMAIL-REMOVED.xlsx | € 612,345,678 / kg | [prj-0-0] |');
      const done = lastEvent(events) as Extract<StreamEvent, { type: 'done' }>;
      expect(done.snippets[0]).toMatchObject({
        title: 'EMAIL-REMOVED.xlsx',
        text: 'Example grain A | 0612345678 | tel PHONE-REMOVED | EMAIL-REMOVED',
      });
      expect(done.calculation?.results[0].value).toBe('612345678');
      const [answer] = await ds.getRepository(MessageEntity).findBy({ role: 'assistant' });
      expect(answer.content + answer.snippets).toContain('EMAIL-REMOVED');
      expect(answer.content + answer.snippets).not.toMatch(/jan@example|87654321/);
    });

    it('ends without an answer when the redaction fails', async () => {
      guards = new GuardsService(DEFAULT_GUARDS, [
        {
          name: 'broken',
          onError: 'reject',
          apply: () => {
            throw new Error('broken');
          },
        },
      ]);
      const events = await calculateRedacted();
      expect(lastEvent(events)).toMatchObject({ type: 'error', code: 'stream_failed' });
      expect(await ds.getRepository(MessageEntity).countBy({ role: 'assistant' })).toBe(0);
    });
  });

  it('answers an empty project without asking the agent', async () => {
    await boot();
    const project = await projects.create(USER_A, 'Empty');
    const events = parseSse(
      (await post({ question: QUESTION, projectId: project.id, mode: 'calculate' })).text,
    );
    expect(calculate).not.toHaveBeenCalled();
    const done = lastEvent(events) as Extract<StreamEvent, { type: 'done' }>;
    expect(done.calculation?.refusal).toBe('no_values');
  });
});

describe('parseAskRequest: mode', () => {
  const projectId = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa';

  function refusal(body: unknown, calculate?: boolean): AskRequestValidationError {
    try {
      parseAskRequest(body, { calculate });
    } catch (err) {
      if (err instanceof AskRequestValidationError) return err;
      throw err;
    }
    throw new Error('expected a refusal');
  }

  it('accepts calculate with a project on a route that offers it; answer is the default', () => {
    expect(
      parseAskRequest({ question: 'q', projectId, mode: 'calculate' }, { calculate: true }),
    ).toEqual({ question: 'q', projectId, mode: 'calculate' });
    expect(parseAskRequest({ question: 'q', mode: 'answer' })).toEqual({ question: 'q' });
  });

  it("keeps the page's language when it is one with texts, and refuses any other", () => {
    expect(
      parseAskRequest(
        { question: 'q', projectId, mode: 'calculate', language: 'nl' },
        { calculate: true },
      ),
    ).toEqual({ question: 'q', projectId, mode: 'calculate', language: 'nl' });
    for (const language of ['de', 'NL', '', 1, null]) {
      expect(refusal({ question: 'q', language })).toMatchObject({
        code: 'invalid_request',
        field: 'language',
      });
    }
  });

  it('refuses calculate on a route without it, without a project, and an unknown mode', () => {
    expect(refusal({ question: 'q', projectId, mode: 'calculate' })).toMatchObject({
      code: 'invalid_request',
      field: 'mode',
    });
    expect(refusal({ question: 'q', mode: 'calculate' }, true)).toMatchObject({
      code: 'calculation_requires_project',
      field: 'mode',
    });
    expect(refusal({ question: 'q', projectId, mode: 'sum' }, true)).toMatchObject({
      code: 'invalid_request',
      field: 'mode',
    });
  });
});
