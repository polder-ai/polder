/**
 * GET /api/commands over HTTP, with the real access policy and the services' fetch mocked: every
 * command with the first reason that applies, per role, per switched-off feature and per service
 * that is down; no probe for what a role does not grant; and nothing cacheable.
 */

import { Logger, type INestApplication } from '@nestjs/common';
import { Test } from '@nestjs/testing';
import type { CommandInfo } from '@polder-ai/shared-types';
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
import { AdminSessionService } from '../admin/admin-session.service';
import type { AgentConfig, PolderConfig } from '../config/configuration';
import { IncognitoService } from '../incognito/incognito.service';
import { ProjectsService } from '../projects/projects.service';

import { COMMANDS_FUSION, CommandHealthService } from './command-health.service';
import { CommandsController } from './commands.controller';
import { COMMANDS_AGENTS, CommandsService } from './commands.service';

const PORTS: Record<string, number> = { confluence: 7001, jira: 7002, filesystem: 7003 };

function agent(id: string): AgentConfig {
  return {
    id,
    displayName: id,
    contract: '1.0',
    capabilities: id === 'filesystem' ? ['search', 'projects'] : ['search'],
    authTokenEnv: null,
    endpoint: `http://127.0.0.1:${PORTS[id] ?? 7009}`,
    timeoutMs: 1_000,
    topK: 8,
  };
}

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

describe('GET /api/commands', () => {
  let app: INestApplication;
  let h: AccessHarness;
  let fetchMock: jest.SpyInstance;
  let warnings: string[];
  /** Ports that refuse the connection. */
  let down: Set<string>;
  let modelLoaded: boolean;
  let capability: { available: boolean; calculate?: boolean } | undefined;
  let incognitoEnabled: boolean;
  let admin: { mode: 'oidc' | 'single-user'; isAdmin: boolean };

  beforeEach(() => {
    warnings = [];
    down = new Set();
    modelLoaded = true;
    capability = { available: true, calculate: true };
    incognitoEnabled = true;
    admin = { mode: 'single-user', isAdmin: true };
    jest.spyOn(Logger.prototype, 'log').mockImplementation(() => undefined);
    jest.spyOn(Logger.prototype, 'warn').mockImplementation((message: unknown) => {
      warnings.push(String(message));
    });
    fetchMock = jest.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const { port } = new URL(String(input));
      if (down.has(port)) throw new TypeError('fetch failed');
      if (port === '8001') return Response.json({ modelLoaded });
      const id = Object.keys(PORTS).find((name) => String(PORTS[name]) === port) ?? 'files';
      return Response.json({ status: 'ok', agent: id, version: '1.0.0', contract: '1.0' });
    });
  });

  afterEach(async () => {
    jest.restoreAllMocks();
    await app?.close();
    if (h?.ds.isInitialized) await h.ds.destroy();
  });

  async function start(options: { access?: boolean; agents?: string[] } = {}): Promise<void> {
    const ids = options.agents ?? ['confluence', 'jira', 'filesystem'];
    h = await accessHarness(
      testSettings({ access: { enabled: options.access ?? false }, agents: ids }),
    );
    const projects = {
      capability: async (granted: boolean) =>
        capability && (granted ? capability : { available: false }),
      calculationAvailable: async () => capability?.calculate === true,
    };
    const moduleRef = await Test.createTestingModule({
      controllers: [CommandsController],
      providers: [
        CommandsService,
        CommandHealthService,
        {
          provide: COMMANDS_AGENTS,
          useValue: Object.fromEntries(ids.map((id) => [id, agent(id)])) as PolderConfig['agents'],
        },
        { provide: COMMANDS_FUSION, useValue: { endpoint: 'http://127.0.0.1:8001' } },
        { provide: AccessPolicyService, useValue: h.policy },
        { provide: ProjectsService, useValue: projects },
        { provide: IncognitoService, useValue: { enabled: incognitoEnabled } },
        {
          provide: AdminSessionService,
          useValue: { mode: admin.mode, isAdmin: () => admin.isAdmin },
        },
      ],
    }).compile();
    app = moduleRef.createNestApplication({ logger: false });
    app.use(fakeSession);
    await app.init();
  }

  const get = (...groups: string[]): request.Test =>
    request(app.getHttpServer() as Parameters<typeof request>[0])
      .get('/api/commands')
      .set('x-test-groups', groups.join(','));

  /** Per command id: `ok`, or the reason. */
  async function states(...groups: string[]): Promise<Record<string, string>> {
    const res = await get(...groups);
    expect(res.status).toBe(200);
    const { commands } = res.body as { commands: CommandInfo[] };
    for (const c of commands) expect(c.available).toBe(c.reason === undefined);
    return Object.fromEntries(commands.map((c) => [c.id, c.reason ?? 'ok']));
  }

  const ALL_OK = {
    confluence: 'ok',
    jira: 'ok',
    filesystem: 'ok',
    conversation: 'ok',
    calculate: 'ok',
    incognito: 'ok',
    'retry-failed': 'ok',
    help: 'ok',
  };

  it('lists every command as available, sources first, and is not cacheable', async () => {
    await start();
    const res = await get();
    expect(res.headers['cache-control']).toBe('no-store');
    expect((res.body as { commands: CommandInfo[] }).commands.map((c) => c.id)).toEqual(
      Object.keys(ALL_OK),
    );
    expect(await states()).toEqual(ALL_OK);
  });

  it('says what a role does not grant, and asks no service about it', async () => {
    admin.isAdmin = false;
    await start({ access: true });
    // Files only, without the documents feature.
    await h.policy.createRole(customRole(), ACTOR);
    expect(await states('Team_Finance')).toEqual({
      ...ALL_OK,
      confluence: 'role',
      jira: 'role',
      conversation: 'role',
      calculate: 'role',
      incognito: 'role',
      'retry-failed': 'role',
    });
    expect(fetchMock.mock.calls.map((c) => new URL(String(c[0])).port).sort()).toEqual([
      '7003',
      '8001',
    ]);
    // Another user, from the same cache of the services.
    expect((await states(REQUIRED_GROUP))['jira']).toBe('ok');
  });

  it('without local questions only the help is left, and no service is asked', async () => {
    admin.isAdmin = false;
    await start({ access: true });
    await h.policy.createRole(
      customRole({ features: { localChat: false, documents: true } }),
      ACTOR,
    );
    const { help, ...rest } = await states('Team_Finance');
    expect(help).toBe('ok');
    expect(new Set(Object.values(rest))).toEqual(new Set(['role']));
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('no access role: the 403 of the question routes, not cacheable either', async () => {
    await start({ access: true });
    const res = await get('Some_Other_Group');
    expect(res.status).toBe(403);
    expect(res.body).toMatchObject({ code: 'no_access_role' });
    expect(res.headers['cache-control']).toBe('no-store');
  });

  it('warns about an agent that is down, the filesystem agent for the files too', async () => {
    down.add('7002').add('7003');
    capability = { available: false };
    await start();
    expect(await states()).toEqual({
      ...ALL_OK,
      jira: 'agent_unavailable',
      filesystem: 'agent_unavailable',
      conversation: 'agent_unavailable',
      calculate: 'agent_unavailable',
      incognito: 'agent_unavailable',
    });
  });

  it('warns about the answer model, but not for what does not use it', async () => {
    modelLoaded = false;
    down.add('7002');
    await start();
    expect(await states()).toEqual({
      ...ALL_OK,
      confluence: 'model_unavailable',
      jira: 'agent_unavailable',
      filesystem: 'model_unavailable',
      conversation: 'model_unavailable',
      incognito: 'model_unavailable',
    });
  });

  it('names what is switched off', async () => {
    capability = undefined;
    incognitoEnabled = false;
    await start();
    expect(await states()).toEqual({
      ...ALL_OK,
      conversation: 'projects_off',
      calculate: 'projects_off',
      incognito: 'incognito_off',
    });
  });

  it('an agent that answers but serves no projects is not "down"', async () => {
    capability = { available: false };
    await start();
    expect(await states()).toEqual({
      ...ALL_OK,
      conversation: 'projects_off',
      calculate: 'projects_off',
      incognito: 'incognito_off',
    });
  });

  it('calculations off block only /calculate', async () => {
    capability = { available: true };
    await start();
    expect(await states()).toEqual({ ...ALL_OK, calculate: 'calculation_off' });
  });

  it.each([true, false])(
    'with sign-in, /retry-failed is single_user_only (admin: %s)',
    async (a) => {
      admin = { mode: 'oidc', isAdmin: a };
      await start();
      expect((await states())['retry-failed']).toBe('single_user_only');
    },
  );

  it('warns once at startup about an agent that gives way to a built-in name', async () => {
    await start({ agents: ['files'] });
    expect(warnings.filter((w) => w.startsWith('commands:'))).toEqual([
      'commands: the id of the agent files is a name of a built-in source, so users type ' +
        '@agent-files to pick it',
    ]);
    expect((await states())['files']).toBe('ok');
  });
});
