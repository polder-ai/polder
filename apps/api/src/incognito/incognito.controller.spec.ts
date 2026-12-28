/**
 * /api/incognito over HTTP (ADR 0020, #252): the real controller, guards, middleware,
 * FileInterceptor and IncognitoService with a fake agent client. Pins `Cache-Control: no-store`
 * on every answer (errors included), `incognito_disabled`, the Host/Origin check, user binding
 * before an upload is buffered, the beacon's quiet 204, the question body's allowed fields, and
 * that a client that leaves ends its answer (#513).
 */

import { type ExecutionContext, INestApplication, Logger, Module } from '@nestjs/common';
import { ConfigModule, type ConfigService } from '@nestjs/config';
import { Test } from '@nestjs/testing';
import type { NextFunction, Request, Response } from 'express';
import { EMPTY } from 'rxjs';
import request from 'supertest';
import type { StreamEvent } from '@polder-ai/shared-types';

import { AccessPolicyService } from '../access/access-policy.service';
import { openStream, recorded, until } from '../common/stream-client.test-utils';
import type { IncognitoConfig, ProjectsConfig } from '../config/configuration';
import type { ProjectsAgentClient } from '../projects/projects.client';
import { syntheticFile } from '../projects/projects.test-utils';
import { UploadMemoryBudget, UploadMemoryInterceptor } from '../projects/upload-budget';
import { testConfig } from '../settings/settings.test-utils';

import { IncognitoChatService } from './incognito-chat.service';
import {
  IncognitoController,
  IncognitoEnabledGuard,
  IncognitoSessionGuard,
  IncognitoTrustedRequestGuard,
  IncognitoUploadLimitInterceptor,
  NoStoreMiddleware,
  parseIncognitoAsk,
} from './incognito.controller';
import { IncognitoService } from './incognito.service';

const HOST = '127.0.0.1:3000';
const PROJECTS: ProjectsConfig = {
  enabled: true,
  maxFileSizeMb: 1,
  allowedExtensions: ['pdf', 'txt'],
  maxDocumentsPerProject: 10,
  maxProjectsPerUser: 10,
  maxBytesPerUser: 10_000_000,
  timeoutMs: 1000,
  topK: 8,
  maxSources: 16,
  scoreFloor: null,
};
const INCOGNITO: IncognitoConfig = {
  enabled: true,
  idleMinutes: 30,
  maxBytes: 10_000,
  maxSessions: 5,
  heartbeatSeconds: 30,
  heartbeatGraceSeconds: 180,
};

function fakeSession(req: Request, _res: Response, next: NextFunction): void {
  (req as Request & { userId?: string }).userId = req.header('x-test-user') ?? 'user-a';
  next();
}

describe('/api/incognito over HTTP', () => {
  let app: INestApplication | undefined;
  let agent: Record<string, jest.Mock | boolean>;
  let chat: { stream: jest.Mock };
  let forRequest: jest.Mock;
  let logged: string[];

  beforeEach(() => {
    logged = [];
    for (const level of ['log', 'warn', 'error', 'debug'] as const) {
      jest
        .spyOn(Logger.prototype, level)
        .mockImplementation((message: unknown, ..._rest: unknown[]) => {
          logged.push(JSON.stringify(message));
        });
    }
    agent = {
      configured: true,
      deleteAllSessions: jest.fn().mockResolvedValue(0),
      createSession: jest.fn().mockResolvedValue(undefined),
      putSessionDocument: jest.fn(async (_s: string, id: string, _e: string, b: Buffer) => ({
        id,
        status: 'queued',
        sha256: '0'.repeat(64),
        sizeBytes: b.length,
      })),
      listSessionDocuments: jest.fn().mockResolvedValue([]),
      deleteSessionDocument: jest.fn().mockResolvedValue(true),
      searchSession: jest.fn().mockResolvedValue([]),
      deleteSession: jest.fn().mockResolvedValue(undefined),
    };
    chat = { stream: jest.fn(() => EMPTY) };
    forRequest = jest.fn().mockResolvedValue({});
  });

  afterEach(async () => {
    jest.restoreAllMocks();
    await app?.close();
    app = undefined;
  });

  async function start(incognito: Partial<IncognitoConfig> = {}): Promise<void> {
    const config = testConfig({});
    const service = new IncognitoService(
      { ...INCOGNITO, ...incognito },
      PROJECTS,
      () => 1,
      1,
      () => Date.now(),
      agent as unknown as ProjectsAgentClient,
    );
    const policy = {
      forRequest,
      assertFeature: jest.fn(),
      resolveSources: jest.fn().mockReturnValue(['filesystem']),
    };

    @Module({
      imports: [
        ConfigModule.forRoot({ isGlobal: true, ignoreEnvFile: true, load: [() => config] }),
      ],
      controllers: [IncognitoController],
      providers: [
        { provide: IncognitoService, useValue: service },
        { provide: IncognitoChatService, useValue: chat },
        { provide: AccessPolicyService, useValue: policy },
        IncognitoEnabledGuard,
        IncognitoSessionGuard,
        IncognitoUploadLimitInterceptor,
        { provide: UploadMemoryBudget, useValue: new UploadMemoryBudget({}) },
        UploadMemoryInterceptor,
        IncognitoTrustedRequestGuard,
      ],
    })
    class TestIncognitoModule {
      configure(consumer: import('@nestjs/common').MiddlewareConsumer): void {
        consumer.apply(NoStoreMiddleware).forRoutes(IncognitoController);
      }
    }

    const moduleRef = await Test.createTestingModule({ imports: [TestIncognitoModule] }).compile();
    app = moduleRef.createNestApplication({ logger: false });
    app.use(fakeSession);
    await app.init();
  }

  const server = (): Parameters<typeof request>[0] =>
    (app as INestApplication).getHttpServer() as Parameters<typeof request>[0];

  function call(method: 'post' | 'get' | 'delete', path: string, user = 'user-a'): request.Test {
    return request(server())
      [method](path)
      .set('Host', HOST)
      .set('Origin', `http://${HOST}`)
      .set('x-test-user', user);
  }

  async function newSession(user = 'user-a'): Promise<string> {
    const res = await call('post', '/api/incognito/sessions', user);
    expect(res.status).toBe(201);
    return res.body.session.id as string;
  }

  it('answers no-store on success and on every kind of error', async () => {
    await start();
    const created = await call('post', '/api/incognito/sessions');
    expect(created.status).toBe(201);
    expect(created.headers['cache-control']).toBe('no-store');
    const missing = await call(
      'get',
      '/api/incognito/sessions/0b6f3f5e-1c2d-4e5f-8a9b-0c1d2e3f4a5b',
    );
    expect(missing.status).toBe(404);
    expect(missing.body.code).toBe('incognito_session_not_found');
    expect(missing.headers['cache-control']).toBe('no-store');
    const untrusted = await request(server())
      .post('/api/incognito/sessions')
      .set('Host', HOST)
      .set('Origin', 'https://evil.example.test');
    expect(untrusted.status).toBe(403);
    expect(untrusted.headers['cache-control']).toBe('no-store');
  });

  it('refuses one user a second session start while the first is on its way', async () => {
    let release: () => void = () => undefined;
    agent['createSession'] = jest.fn(() => new Promise<void>((resolve) => (release = resolve)));
    await start();
    const first = call('post', '/api/incognito/sessions').then((r) => r);
    await new Promise((resolve) => setTimeout(resolve, 50));
    const second = await call('post', '/api/incognito/sessions');
    release();
    expect((await first).status).toBe(201);
    expect(second.status).toBe(409);
    expect(second.body.code).toBe('incognito_session_starting');
    expect(agent['createSession']).toHaveBeenCalledTimes(1);
  });

  it('answers 404 incognito_disabled with no-store while incognito is off', async () => {
    await start({ enabled: false });
    const res = await call('post', '/api/incognito/sessions');
    expect(res.status).toBe(404);
    expect(res.body.code).toBe('incognito_disabled');
    expect(res.headers['cache-control']).toBe('no-store');
    expect(agent['createSession']).not.toHaveBeenCalled();
  });

  it('stores a file of the caller only, and never logs its name', async () => {
    await start();
    const sid = await newSession();
    const pdf = syntheticFile('pdf');
    const other = await call('post', `/api/incognito/sessions/${sid}/uploads`, 'user-b').attach(
      'file',
      pdf,
      'Jansen salary.pdf',
    );
    expect(other.status).toBe(404);
    expect(other.body.code).toBe('incognito_session_not_found');
    expect(agent['putSessionDocument']).not.toHaveBeenCalled();

    const own = await call('post', `/api/incognito/sessions/${sid}/uploads`).attach(
      'file',
      pdf,
      'Jansen salary.pdf',
    );
    expect(own.status).toBe(202);
    expect(own.body.upload).toMatchObject({ target: 'incognito', name: 'Jansen salary.pdf' });
    const session = await call('get', `/api/incognito/sessions/${sid}`);
    expect(session.body.session.totalBytes).toBe(pdf.length);
    expect(logged.join('\n')).not.toContain('Jansen');
  });

  it('ends a session with the beacon (204, quietly for anyone else) and with DELETE', async () => {
    await start();
    const sid = await newSession();
    const forged = await call('post', `/api/incognito/sessions/${sid}/end`, 'user-b').send('x');
    expect(forged.status).toBe(204);
    expect(agent['deleteSession']).not.toHaveBeenCalled();
    const beacon = await call('post', `/api/incognito/sessions/${sid}/end`)
      .set('content-type', 'text/plain')
      .send('anything');
    expect(beacon.status).toBe(204);
    expect(agent['deleteSession']).toHaveBeenCalledWith(sid);
    const again = await call('delete', `/api/incognito/sessions/${sid}`);
    expect(again.status).toBe(404);

    const second = await newSession();
    expect((await call('delete', `/api/incognito/sessions/${second}`)).status).toBe(204);
    expect(agent['deleteSession']).toHaveBeenCalledWith(second);
  });

  it('refuses a question with any field but question and topK, before the stream', async () => {
    await start();
    const sid = await newSession();
    for (const extra of [{ threadId: sid }, { projectId: sid }, { sources: ['jira'] }]) {
      const res = await call('post', `/api/incognito/sessions/${sid}/chat/stream`).send({
        question: 'Q?',
        ...extra,
      });
      expect(res.status).toBe(400);
      expect(res.body.code).toBe('invalid_request');
      expect(res.headers['cache-control']).toBe('no-store');
    }
    expect(chat.stream).not.toHaveBeenCalled();
    const ok = await call('post', `/api/incognito/sessions/${sid}/chat/stream`).send({
      question: 'Q?',
      topK: 3,
    });
    expect(ok.status).toBe(200);
    expect(ok.headers['content-type']).toContain('text/event-stream');
    expect(ok.headers['cache-control']).toContain('no-store');
    expect(chat.stream).toHaveBeenCalledWith({ question: 'Q?', topK: 3 }, expect.any(String), {
      sessionId: sid,
      userId: 'user-a',
      sources: ['filesystem'],
    });
  });

  describe('picked sources (#480)', () => {
    const ask = (sid: string, picks: unknown, user?: string): request.Test =>
      call('post', `/api/incognito/sessions/${sid}/chat/stream`, user).send({
        question: 'Q?',
        picks,
      });

    async function sessionWithFile(): Promise<string> {
      const sid = await newSession();
      const added = await call('post', `/api/incognito/sessions/${sid}/uploads`).attach(
        'file',
        syntheticFile('pdf'),
        'Synthetic report.pdf',
      );
      expect(added.status).toBe(202);
      return sid;
    }

    it('takes the session’s files as the only pick', async () => {
      await start();
      const sid = await sessionWithFile();
      expect((await ask(sid, ['conversation'])).status).toBe(200);
      expect(chat.stream).toHaveBeenCalledWith(
        { question: 'Q?', picks: ['conversation'] },
        expect.any(String),
        expect.objectContaining({ sessionId: sid }),
      );
    });

    it('refuses a shared source, an unknown one and an empty list, before the stream', async () => {
      await start();
      const sid = await sessionWithFile();
      for (const picks of [['filesystem'], ['conversation', 'filesystem'], ['incognito'], []]) {
        const res = await ask(sid, picks);
        expect(res.status).toBe(400);
        expect(res.body).toMatchObject({ code: 'invalid_request', field: 'picks' });
      }
      expect(chat.stream).not.toHaveBeenCalled();
    });

    it('answers 409 without files, and 404 for the session of another user', async () => {
      await start();
      const empty = await ask(await newSession(), ['conversation']);
      expect(empty.status).toBe(409);
      expect(empty.body).toMatchObject({ code: 'source_pick_unavailable', field: 'picks' });
      expect(empty.headers['cache-control']).toBe('no-store');
      const foreign = await ask(await sessionWithFile(), ['conversation'], 'user-b');
      expect(foreign.status).toBe(404);
      expect(foreign.body.code).toBe('incognito_session_not_found');
      expect(chat.stream).not.toHaveBeenCalled();
    });
  });

  describe('a client that leaves (#513)', () => {
    const headers = { Host: HOST, Origin: `http://${HOST}`, 'x-test-user': 'user-a' };
    const token: StreamEvent = { type: 'token', text: 'The policy ' };
    let log: string[];

    beforeEach(async () => {
      log = [];
      chat.stream.mockImplementation(() =>
        recorded<StreamEvent>(log, (subscriber) => subscriber.next(token)),
      );
      await start();
      await app!.listen(0, '127.0.0.1');
    });

    it('ends the answer when it leaves mid-answer', async () => {
      const path = `/api/incognito/sessions/${await newSession()}/chat/stream`;
      const client = openStream(app!, path, { question: 'Q?' }, headers);
      await until('the first token', () => client.text().includes('event: token'));
      expect(log).toEqual(['subscribed']);

      client.leave();

      await until('the answer to be ended', () => log.includes('teardown'));
    });

    it('ends the answer when it left before the stream started', async () => {
      const path = `/api/incognito/sessions/${await newSession()}/chat/stream`;
      let release: () => void = () => undefined;
      let response: Response | undefined;
      forRequest.mockImplementationOnce((req: Request) => {
        response = req.res;
        return new Promise((resolve) => (release = () => resolve({})));
      });
      const client = openStream(app!, path, { question: 'Q?' }, headers);
      await until('the policy check', () => response !== undefined);

      client.leave();
      await until('the server to notice', () => response?.destroyed === true);
      expect(log).toEqual([]);
      release();

      await until('the answer to be ended', () => log.includes('teardown'));
    });
  });

  it('parses a question body strictly', () => {
    expect(parseIncognitoAsk({ question: 'Q?' })).toEqual({ question: 'Q?' });
    expect(() => parseIncognitoAsk([])).toThrow();
    expect(() => parseIncognitoAsk({ question: '' })).toThrow();
  });
});

describe('IncognitoTrustedRequestGuard', () => {
  function guard(oidc: boolean, host: string): IncognitoTrustedRequestGuard {
    const values: Record<string, unknown> = {
      api: { port: 3000, host, corsOrigins: [], webRoot: undefined },
      identity: { keycloak: { enabled: oidc } },
    };
    const cfg = {
      get: (key: string) => values[key],
      getOrThrow: (key: string) => values[key],
    } as unknown as ConfigService;
    return new IncognitoTrustedRequestGuard(cfg);
  }

  function context(method: string, headers: Record<string, string>): ExecutionContext {
    const req = { method, path: '/api/incognito/sessions', headers, secure: true };
    return {
      switchToHttp: () => ({ getRequest: () => req }),
    } as unknown as ExecutionContext;
  }

  beforeEach(() => {
    jest.spyOn(Logger.prototype, 'warn').mockImplementation(() => undefined);
  });

  afterEach(() => jest.restoreAllMocks());

  it('lets any Host through with OIDC on a network address, as the chat routes do', () => {
    const g = guard(true, '0.0.0.0');
    const headers = { host: 'polder.example.test', origin: 'https://polder.example.test' };
    expect(g.canActivate(context('POST', headers))).toBe(true);
  });

  it('still refuses a foreign Origin there, on GET too', () => {
    const g = guard(true, '0.0.0.0');
    for (const method of ['POST', 'GET', 'DELETE']) {
      const headers = { host: 'polder.example.test', origin: 'https://evil.example.test' };
      expect(() => g.canActivate(context(method, headers))).toThrow();
    }
  });

  it('keeps the loopback Host rule without OIDC', () => {
    const g = guard(false, '127.0.0.1');
    expect(() => g.canActivate(context('POST', { host: 'polder.example.test' }))).toThrow();
    expect(g.canActivate(context('POST', { host: '127.0.0.1:3000' }))).toBe(true);
  });
});
