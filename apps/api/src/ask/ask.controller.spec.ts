/**
 * POST /api/ask under roles and permissions, flag on and off, plus the
 * AskRequest source validation.
 *
 * The controller is called directly, over the real AskService and
 * ThreadsService on an in-memory database and the real AccessPolicyService
 * on that same database; the gateway is mocked and returns no snippets, so
 * an allowed question ends with the no-results answer without fusion.
 */

import {
  BadGatewayException,
  BadRequestException,
  HttpException,
  Logger,
  ServiceUnavailableException,
} from '@nestjs/common';
import { ConfigService } from '@nestjs/config';
import type { Request } from 'express';
import { DataSource } from 'typeorm';
import type { AgentSource, Snippet } from '@polder-ai/shared-types';

import { AccessDeniedException } from '../access/access.errors';
import {
  ACTOR,
  REQUIRED_GROUP,
  accessHarness,
  customRole,
  requestAs,
  testSettings,
} from '../access/access.test-utils';
import {
  FusionBusyError,
  FusionFailedError,
  FusionUnavailableError,
} from '../fusion/fusion.client';
import type { FusionService } from '../fusion/fusion.service';
import type { FanOutResult, GatewayService } from '../gateway/gateway.service';
import type { ProjectsService } from '../projects/projects.service';
import { createInMemoryDataSource } from '../persistence/test-utils';
import { MessageEntity } from '../persistence/entities/message.entity';
import { ThreadEntity } from '../persistence/entities/thread.entity';
import { UserEntity } from '../persistence/entities/user.entity';
import type { RerankService } from '../rerank/rerank.service';
import { ThreadsService } from '../threads/threads.service';

import { AskController } from './ask.controller';
import { AskRequestValidationError, invalidRequestBody, parseAskRequest } from './ask.dto';
import { AskService } from './ask.service';

const USER_ID = 'user-a';
const FINANCE = 'Team_Finance';
const DOCS_ONLY = 'Team_Docs';
const ALL_SOURCES: AgentSource[] = ['confluence', 'jira', 'filesystem'];
const PROJECT_ID = '0b6f3c1e-2a4d-4f5b-9c8d-7e6f5a4b3c2d';

/** These suites ask no project question; ask.project.spec.ts covers that path. */
const noProjects = {} as unknown as ProjectsService;

const passthroughRerank = {
  rerank: jest.fn(),
} as unknown as RerankService;

function threadsService(ds: DataSource): ThreadsService {
  const cfg = {
    get: (k: string) =>
      k === 'threads'
        ? { databasePath: ':memory:', lastN: 10, followupContextTurns: 1, autoTitleMaxChars: 60 }
        : undefined,
  } as unknown as ConfigService;
  return new ThreadsService(cfg, ds.getRepository(ThreadEntity), ds.getRepository(MessageEntity));
}

describe('AskController — roles and permissions', () => {
  let ds: DataSource;
  let fanOut: jest.Mock;
  let controller: AskController;

  beforeAll(() => {
    jest.spyOn(Logger.prototype, 'log').mockImplementation(() => undefined);
    jest.spyOn(Logger.prototype, 'warn').mockImplementation(() => undefined);
  });
  afterAll(() => {
    jest.restoreAllMocks();
  });

  async function build(enabled: boolean): Promise<void> {
    ds = await createInMemoryDataSource();
    await ds.getRepository(UserEntity).insert({ id: USER_ID, createdAt: 1, lastSeenAt: 1 });
    const h = await accessHarness(testSettings({ access: { enabled } }), { ds });
    if (enabled) {
      await h.policy.createRole(customRole({ groupName: FINANCE }), ACTOR);
      await h.policy.createRole(
        customRole({
          groupName: DOCS_ONLY,
          label: 'Documents only',
          sources: ['confluence'],
          features: { localChat: false, documents: true },
        }),
        ACTOR,
      );
    }
    const empty: FanOutResult = { snippets: [], latencies: {}, errors: {} };
    fanOut = jest.fn().mockResolvedValue(empty);
    const gateway = { fanOut } as unknown as GatewayService;
    const fusion = { synthesize: jest.fn() } as unknown as FusionService;
    const ask = new AskService(gateway, fusion, passthroughRerank, threadsService(ds));
    controller = new AskController(ask, h.policy, noProjects);
  }

  afterEach(async () => {
    if (ds?.isInitialized) await ds.destroy();
  });

  function req(groups: string[]): Request {
    return Object.assign(requestAs(groups, { url: '/api/ask' }), { userId: USER_ID });
  }

  async function stored(): Promise<{ threads: number; messages: number }> {
    return {
      threads: await ds.getRepository(ThreadEntity).count(),
      messages: await ds.getRepository(MessageEntity).count(),
    };
  }

  function fanOutSources(): AgentSource[] | undefined {
    expect(fanOut).toHaveBeenCalledTimes(1);
    return (fanOut.mock.calls[0] as [string, { sources?: AgentSource[] }])[1].sources;
  }

  async function denial(p: Promise<unknown>): Promise<AccessDeniedException> {
    const err = await p.then(
      () => undefined,
      (e: unknown) => e,
    );
    expect(err).toBeInstanceOf(AccessDeniedException);
    const denied = err as AccessDeniedException;
    expect(denied.getStatus()).toBe(403);
    // What Nest's exception filter serialises: the AccessDeniedBody itself.
    expect(denied.getResponse()).toEqual(denied.body);
    return denied;
  }

  describe('flag on', () => {
    beforeEach(() => build(true));

    it('manipulation: Finance asking for jira gets 403 source_not_granted, and nothing is stored', async () => {
      const denied = await denial(
        controller.post({ question: 'q', sources: ['jira'] }, req([FINANCE])),
      );

      expect(denied.body).toEqual({
        statusCode: 403,
        code: 'source_not_granted',
        message: 'Your role does not grant access to the source Jira.',
        source: 'jira',
      });
      expect(fanOut).not.toHaveBeenCalled();
      expect(await stored()).toEqual({ threads: 0, messages: 0 });
    });

    it('Finance without sources fans out to filesystem only', async () => {
      const res = await controller.post({ question: 'Which law applies?' }, req([FINANCE]));

      expect(res.answer).toBe('No information found in the sources.');
      expect(fanOutSources()).toEqual(['filesystem']);
      expect(await stored()).toEqual({ threads: 1, messages: 2 });
    });

    it('a role without localChat gets 403 feature_not_granted, nothing stored', async () => {
      const denied = await denial(controller.post({ question: 'q' }, req([DOCS_ONLY])));

      expect(denied.body).toMatchObject({ code: 'feature_not_granted', feature: 'localChat' });
      expect(fanOut).not.toHaveBeenCalled();
      expect(await stored()).toEqual({ threads: 0, messages: 0 });
    });

    it('a user without any access gets 403 no_access_role, nothing stored', async () => {
      const denied = await denial(controller.post({ question: 'q' }, req(['Some_Other_Group'])));

      expect(denied.body.code).toBe('no_access_role');
      expect(await stored()).toEqual({ threads: 0, messages: 0 });
    });

    it('tells the fan-out when the caller chose the sources, not when the role did (#537)', async () => {
      const picked = () => (fanOut.mock.calls.at(-1) as [string, { picked?: boolean }])[1].picked;
      await controller.post({ question: 'q' }, req([REQUIRED_GROUP]));
      expect(picked()).toBeUndefined();
      await controller.post({ question: 'q', sources: ['jira'] }, req([REQUIRED_GROUP]));
      expect(picked()).toBe(true);
      await controller.post({ question: 'q', picks: ['jira'] }, req([REQUIRED_GROUP]));
      expect(picked()).toBe(true);
    });

    it('the Standard role fans out to every configured agent', async () => {
      await controller.post({ question: 'q' }, req([REQUIRED_GROUP]));
      expect(fanOutSources()).toEqual(ALL_SOURCES);
    });

    it('filesystem is a valid source name', async () => {
      await controller.post({ question: 'q', sources: ['filesystem'] }, req([REQUIRED_GROUP]));
      expect(fanOutSources()).toEqual(['filesystem']);
    });
  });

  describe('flag off (legacy full access)', () => {
    beforeEach(() => build(false));

    it('any group may name any source', async () => {
      await controller.post({ question: 'q', sources: ['jira'] }, req([FINANCE]));
      expect(fanOutSources()).toEqual(['jira']);
    });

    it('omitted sources fan out to every configured agent, as before', async () => {
      await controller.post({ question: 'q' }, req(['Some_Other_Group']));
      expect(fanOutSources()).toEqual(ALL_SOURCES);
    });

    it('an unknown source name is a 400', async () => {
      await expect(
        controller.post({ question: 'q', sources: ['sharepoint'] }, req([FINANCE])),
      ).rejects.toBeInstanceOf(BadRequestException);
      expect(fanOut).not.toHaveBeenCalled();
    });
  });
});

describe('AskController — fusion cannot answer yet', () => {
  let ds: DataSource;
  let warn: jest.SpyInstance;

  beforeEach(() => {
    jest.spyOn(Logger.prototype, 'log').mockImplementation(() => undefined);
    warn = jest.spyOn(Logger.prototype, 'warn').mockImplementation(() => undefined);
  });
  afterEach(async () => {
    jest.restoreAllMocks();
    if (ds?.isInitialized) await ds.destroy();
  });

  /** One snippet found, so the question reaches fusion's `synthesize`. */
  async function controllerWith(synthesize: jest.Mock): Promise<AskController> {
    ds = await createInMemoryDataSource();
    await ds.getRepository(UserEntity).insert({ id: USER_ID, createdAt: 1, lastSeenAt: 1 });
    const h = await accessHarness(testSettings({ access: { enabled: false } }), { ds });
    const hit: Snippet = {
      id: 'fs-1',
      source: 'filesystem',
      title: 'Handbook',
      url: 'http://example.com/handbook',
      score: 1,
      text: 'synthetic text',
      metadata: {},
    };
    const found: FanOutResult = { snippets: [hit], latencies: {}, errors: {} };
    const gateway = { fanOut: jest.fn().mockResolvedValue(found) } as unknown as GatewayService;
    const rerank = {
      rerank: jest.fn().mockImplementation(async (_q: string, snippets: Snippet[]) => ({
        snippets,
        applied: false,
        latencyMs: null,
        fallbackReason: 'disabled',
      })),
    } as unknown as RerankService;
    const fusion = { synthesize } as unknown as FusionService;
    const ask = new AskService(gateway, fusion, rerank, threadsService(ds));
    return new AskController(ask, h.policy, noProjects);
  }

  function req(): Request {
    return Object.assign(requestAs([REQUIRED_GROUP], { url: '/api/ask' }), { userId: USER_ID });
  }

  it('answers 503 fusion_unavailable with fixed text, never the upstream error', async () => {
    const refused = new FusionUnavailableError(
      'fusion /synthesize is not reachable at http://127.0.0.1:8001',
      new TypeError('fetch failed'),
    );
    const synthesize = jest.fn().mockRejectedValue(refused);
    const controller = await controllerWith(synthesize);

    const err = await controller.post({ question: 'q' }, req()).catch((e: unknown) => e);

    expect(synthesize).toHaveBeenCalledTimes(1);
    expect(err).toBeInstanceOf(ServiceUnavailableException);
    const unavailable = err as ServiceUnavailableException;
    expect(unavailable.getStatus()).toBe(503);
    expect(unavailable.getResponse()).toEqual({
      statusCode: 503,
      code: 'fusion_unavailable',
      message:
        'Polder is still starting, or the answer model is not running. Try again in a moment.',
    });
    const body = JSON.stringify(unavailable.getResponse());
    for (const leak of ['fetch failed', '127.0.0.1', '8001']) {
      expect(body).not.toContain(leak);
    }
    expect(warn).toHaveBeenCalledWith(expect.stringContaining('is not reachable'));
  });

  it.each([
    [
      'context_overflow' as const,
      'fusion_context_overflow',
      'This question needs more text than the answer model can read at once. An administrator can give the model a larger context.',
    ],
    [
      'inference_failed' as const,
      'fusion_failed',
      'The answer model could not answer this question. Try again.',
    ],
  ])(
    'answers 502 for a model that gave no answer (%s), never an empty answer',
    async (reason, code, message) => {
      const failed = new FusionFailedError(
        `fusion /synthesize returned HTTP 502 (${reason})`,
        reason,
      );
      const controller = await controllerWith(jest.fn().mockRejectedValue(failed));

      const err = await controller.post({ question: 'q' }, req()).catch((e: unknown) => e);

      expect(err).toBeInstanceOf(BadGatewayException);
      const bad = err as BadGatewayException;
      expect(bad.getStatus()).toBe(502);
      expect(bad.getResponse()).toEqual({ statusCode: 502, code, message });
      expect(warn).toHaveBeenCalledWith(expect.stringContaining('HTTP 502'));
    },
  );

  it.each([
    [45, [['Retry-After', '45']]],
    [undefined, []],
  ])(
    'answers 429 fusion_busy with the Retry-After of fusion (%s), and stores it (#300)',
    async (seconds, headers) => {
      const controller = await controllerWith(
        jest.fn().mockRejectedValue(new FusionBusyError(seconds)),
      );
      const setHeader = jest.fn();
      const asked = Object.assign(req(), { res: { setHeader } });

      const err = await controller.post({ question: 'q' }, asked).catch((e: unknown) => e);

      expect(err).toBeInstanceOf(HttpException);
      expect((err as HttpException).getStatus()).toBe(429);
      expect((err as HttpException).getResponse()).toEqual({
        statusCode: 429,
        code: 'fusion_busy',
        message: 'The answer model is busy with other questions. Try again in a moment.',
      });
      expect(setHeader.mock.calls).toEqual(headers);
      const rows = await ds.getRepository(MessageEntity).find({ order: { createdAt: 'ASC' } });
      expect(rows.map((m) => m.content)).toContain('fusion_busy');
    },
  );

  it('passes any other fusion failure on as it was', async () => {
    const broken = new Error('fusion /synthesize returned HTTP 502');
    const controller = await controllerWith(jest.fn().mockRejectedValue(broken));

    const err = await controller.post({ question: 'q' }, req()).catch((e: unknown) => e);

    expect(err).toBe(broken);
    expect(err).not.toBeInstanceOf(HttpException);
  });
});

describe('parseAskRequest — sources', () => {
  it('accepts every enabled agent, filesystem included', () => {
    const knownSources = ALL_SOURCES;
    expect(
      parseAskRequest({ question: 'q', sources: ALL_SOURCES }, { knownSources }).sources,
    ).toEqual(ALL_SOURCES);
  });

  it('accepts an agent of the registry that is not built in (ADR 0025 step 4b)', () => {
    const knownSources = [...ALL_SOURCES, 'wiki'];
    expect(parseAskRequest({ question: 'q', sources: ['wiki'] }, { knownSources }).sources).toEqual(
      ['wiki'],
    );
  });

  it('rejects an unknown source name, and a built-in agent that is not enabled', () => {
    const knownSources = ['confluence', 'filesystem'];
    for (const source of ['sharepoint', 'jira']) {
      expect(() => parseAskRequest({ question: 'q', sources: [source] }, { knownSources })).toThrow(
        AskRequestValidationError,
      );
    }
  });

  it('knows no source when the route passes none (fail closed)', () => {
    expect(() => parseAskRequest({ question: 'q', sources: ['confluence'] })).toThrow(
      AskRequestValidationError,
    );
  });
});

describe('parseAskRequest — projectId', () => {
  function failure(body: unknown): AskRequestValidationError {
    let caught: unknown;
    try {
      parseAskRequest(body, { knownSources: ALL_SOURCES });
    } catch (err) {
      caught = err;
    }
    expect(caught).toBeInstanceOf(AskRequestValidationError);
    return caught as AskRequestValidationError;
  }

  it('accepts a project id (lowercase UUIDv4)', () => {
    expect(parseAskRequest({ question: 'q', projectId: PROJECT_ID })).toEqual({
      question: 'q',
      projectId: PROJECT_ID,
    });
  });

  it.each([
    ['uppercase', PROJECT_ID.toUpperCase()],
    ['not a v4', '0b6f3c1e-2a4d-1f5b-9c8d-7e6f5a4b3c2d'],
    ['a path', '../etc/passwd'],
    ['empty', ''],
    ['a number', 42],
    ['null', null],
  ])('rejects a malformed projectId (%s) as invalid_request', (_label, projectId) => {
    const err = failure({ question: 'q', projectId });
    expect(invalidRequestBody(err)).toEqual({
      statusCode: 400,
      code: 'invalid_request',
      field: 'projectId',
      message: 'projectId must be a project id (UUIDv4)',
    });
  });

  it('projectId together with sources is a 400 project_sources_conflict', () => {
    const err = failure({ question: 'q', projectId: PROJECT_ID, sources: ['filesystem'] });
    expect(invalidRequestBody(err)).toEqual({
      statusCode: 400,
      code: 'project_sources_conflict',
      field: 'projectId',
      message: 'projectId and sources cannot be combined: a project question queries no agent',
    });
  });

  it('other validation errors keep the invalid_request code', () => {
    expect(invalidRequestBody(failure({ question: '' })).code).toBe('invalid_request');
  });
});
