/**
 * GET /api/suggestions over HTTP, with the real access policy, module wiring and cache, and the
 * agents' fetch mocked: only agents with the `topics` capability are asked, a role sees only its
 * own sources (also from a cache another user warmed), no access role is the 403 of the enforced
 * routes, no local questions is an empty list, and nothing is cacheable.
 */

import { Global, Logger, Module, type INestApplication } from '@nestjs/common';
import { ConfigModule } from '@nestjs/config';
import { Test } from '@nestjs/testing';
import type { NextFunction, Request, Response as ExpressResponse } from 'express';
import request from 'supertest';

import { AccessPolicyService } from '../access/access-policy.service';
import {
  ACTOR,
  accessHarness,
  type AccessHarness,
  customRole,
  REQUIRED_GROUP,
  testSettings,
} from '../access/access.test-utils';
import type { AgentConfig, PolderConfig } from '../config/configuration';

import { SuggestionsModule } from './suggestions.module';

const ROUTE = '/api/suggestions';

function agent(id: string, port: number, capabilities: AgentConfig['capabilities']): AgentConfig {
  return {
    id,
    displayName: id,
    contract: '1.0',
    capabilities,
    authTokenEnv: null,
    endpoint: `http://127.0.0.1:${port}`,
    timeoutMs: 1_000,
    topK: 8,
  };
}

const AGENTS: PolderConfig['agents'] = {
  confluence: agent('confluence', 7001, ['search', 'topics']),
  jira: agent('jira', 7002, ['search']),
  filesystem: agent('filesystem', 7003, ['search', 'topics']),
};

const LABELS: Record<string, string> = { 7001: 'Board minutes', 7003: 'Contracts' };

/** Stands in for the AuthGuard of OIDC mode: the session groups come from a test header. */
function fakeSession(req: Request, _res: ExpressResponse, next: NextFunction): void {
  const groups = (req.header('x-test-groups') ?? '').split(',').filter((g) => g !== '');
  (req as Request & { session?: unknown }).session = {
    sub: 'u1',
    authorized: true,
    groups,
    iat: 0,
    exp: 0,
  };
  next();
}

describe('GET /api/suggestions', () => {
  let app: INestApplication;
  let h: AccessHarness;
  let fetchMock: jest.SpyInstance;

  async function start(enabled = true): Promise<void> {
    h = await accessHarness(testSettings({ access: { enabled } }));
    @Global()
    @Module({
      providers: [{ provide: AccessPolicyService, useValue: h.policy }],
      exports: [AccessPolicyService],
    })
    class TestAccessModule {}
    const moduleRef = await Test.createTestingModule({
      imports: [
        ConfigModule.forRoot({
          isGlobal: true,
          ignoreEnvFile: true,
          load: [() => ({ agents: AGENTS })],
        }),
        TestAccessModule,
        SuggestionsModule,
      ],
    }).compile();
    app = moduleRef.createNestApplication({ logger: false });
    app.use(fakeSession);
    await app.init();
  }

  beforeEach(() => {
    jest.spyOn(Logger.prototype, 'log').mockImplementation(() => undefined);
    jest.spyOn(Logger.prototype, 'warn').mockImplementation(() => undefined);
    fetchMock = jest.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const name = LABELS[new URL(String(input)).port] ?? 'Unexpected';
      return new Response(
        JSON.stringify({ topics: [{ shard: 'S1', name, documents: 7, latest: null }] }),
      );
    });
  });

  afterEach(async () => {
    jest.restoreAllMocks();
    await app?.close();
    if (h?.ds.isInitialized) await h.ds.destroy();
  });

  const get = (...groups: string[]): request.Test =>
    request(app.getHttpServer() as Parameters<typeof request>[0])
      .get(ROUTE)
      .set('x-test-groups', groups.join(','));

  const BOTH = [
    { source: 'confluence', name: 'Board minutes' },
    { source: 'filesystem', name: 'Contracts' },
  ];

  it('access off: every agent with the topics capability, not cacheable', async () => {
    await start(false);
    const res = await get();
    expect(res.status).toBe(200);
    expect(res.headers['cache-control']).toBe('no-store');
    expect(res.body).toEqual({ topics: BOTH });
    expect(fetchMock.mock.calls.map((c) => String(c[0]))).toEqual([
      'http://127.0.0.1:7001/v1/topics',
      'http://127.0.0.1:7003/v1/topics',
    ]);
  });

  it('a role without a source does not see its topics, also from a warm cache', async () => {
    await start();
    // The role grants the filesystem only.
    await h.policy.createRole(customRole(), ACTOR);
    expect((await get(REQUIRED_GROUP)).body).toEqual({ topics: BOTH });
    const res = await get('Team_Finance');
    expect(res.status).toBe(200);
    expect(res.body).toEqual({ topics: [BOTH[1]] });
    // Both answers came from one request per agent: the filter works on the cache.
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it('a change of the role applies to the next request, whatever is cached', async () => {
    await start();
    const { role } = await h.policy.createRole(
      customRole({ sources: ['confluence', 'filesystem'] }),
      ACTOR,
    );
    expect((await get('Team_Finance')).body).toEqual({ topics: BOTH });
    await h.policy.updateRole(role.id, { ...customRole(), version: role.version }, ACTOR);
    expect((await get('Team_Finance')).body).toEqual({ topics: [BOTH[1]] });
  });

  it('no local questions: an empty list, and no agent is called', async () => {
    await start();
    await h.policy.createRole(
      customRole({ features: { localChat: false, documents: false } }),
      ACTOR,
    );
    const res = await get('Team_Finance');
    expect(res.status).toBe(200);
    expect(res.body).toEqual({ topics: [] });
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('no access role: the 403 of the enforced routes, not cacheable either', async () => {
    await start();
    const res = await get('Some_Other_Group');
    expect(res.status).toBe(403);
    expect(res.body).toMatchObject({ code: 'no_access_role' });
    expect(res.headers['cache-control']).toBe('no-store');
    expect(fetchMock).not.toHaveBeenCalled();
  });
});
