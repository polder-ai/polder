/**
 * GET /api/index/status over HTTP (issue #225), with the index-status agent's fetch mocked: the
 * single-user admin cookie, OIDC where only the admin group counts (an OIDC admin gets the
 * status too), the Host/Origin check, `Cache-Control: no-store`, a 200 with `unavailable` or
 * `error` when the agent fails, and the polling rate limit.
 */

import type { INestApplication } from '@nestjs/common';
import { ConfigModule } from '@nestjs/config';
import { APP_GUARD } from '@nestjs/core';
import { Test } from '@nestjs/testing';
import { ThrottlerModule } from '@nestjs/throttler';
import cookieParser from 'cookie-parser';
import type { NextFunction, Request, Response } from 'express';
import request from 'supertest';
import type { DataSource } from 'typeorm';

import { ADMIN_COOKIE, ADMIN_TOKEN, AdminSessionService } from '../admin/admin-session.service';
import type { AdminToken } from '../admin/admin-token';
import { UserThrottlerGuard } from '../common/user-throttler.guard';
import type { PolderConfig } from '../config/configuration';
import { PersistenceModule } from '../persistence/persistence.module';
import { createInMemoryDataSource } from '../persistence/test-utils';
import { SettingsModule } from '../settings/settings.module';
import { testConfig } from '../settings/settings.test-utils';

import { IndexStatusModule } from './index-status.module';

const TOKEN: AdminToken = { value: 'k'.repeat(43), source: 'file', path: null };
const HOST = '127.0.0.1:3000';
const WEB = 'http://127.0.0.1:4200';
const ROUTE = '/api/index/status';
const OIDC = {
  identity: {
    keycloak: {
      enabled: true,
      issuer: 'https://sso.example.test/realms/polder',
      clientId: 'polder',
      requiredGroup: 'Polder_Users',
      adminGroup: 'Polder_Admins',
      redirectUri: 'http://127.0.0.1:3000/api/auth/callback',
      postLoginRedirect: 'http://127.0.0.1:4200/',
    },
  },
};

const AGENT_STATUS = {
  last_run: { id: 41 },
  pipeline_running: true,
  index: {
    roots: [{ key: 'docs', path: '/srv/docs' }],
    run: {
      id: 42,
      state: 'running',
      phase: 'scan',
      files_done: 10,
      files_total: null,
      files_failed: 0,
      started_at: '2026-12-07T10:00:00+00:00',
      ended_at: null,
      error: null,
    },
  },
};

const STATUS = {
  phase: 'scan',
  filesDone: 10,
  filesTotal: null,
  failed: 0,
  roots: [{ key: 'docs', path: '/srv/docs' }],
  lastRun: {
    id: '42',
    state: 'running',
    startedAt: '2026-12-07T10:00:00+00:00',
    endedAt: null,
    error: null,
    filesFailed: 0,
  },
};

/** Stands in for the AuthGuard of OIDC mode: the session groups come from a test header. */
function fakeSession(req: Request, _res: Response, next: NextFunction): void {
  const header = req.header('x-test-groups');
  if (header !== undefined) {
    (req as Request & { session?: unknown }).session = {
      sub: 'u1',
      authorized: true,
      groups: header.split(','),
      iat: 0,
      exp: 0,
    };
  }
  next();
}

describe('index status HTTP API', () => {
  let app: INestApplication | undefined;
  let ds: DataSource | undefined;
  let fetchMock: jest.SpyInstance;

  beforeEach(() => {
    fetchMock = jest.spyOn(globalThis, 'fetch').mockImplementation(() =>
      Promise.resolve(
        new Response(JSON.stringify(AGENT_STATUS), {
          status: 200,
          headers: { 'content-type': 'application/json' },
        }),
      ),
    );
  });

  afterEach(async () => {
    fetchMock.mockRestore();
    await app?.close();
    if (ds?.isInitialized) await ds.destroy();
    app = undefined;
    ds = undefined;
  });

  async function start(
    raw: Record<string, unknown> = {},
    opts: { throttle?: boolean; adjust?: (config: PolderConfig) => void } = {},
  ): Promise<void> {
    const config = testConfig({ api: { corsOrigins: [WEB] }, ...raw });
    opts.adjust?.(config);
    ds = await createInMemoryDataSource();
    const moduleRef = await Test.createTestingModule({
      imports: [
        ConfigModule.forRoot({ isGlobal: true, ignoreEnvFile: true, load: [() => config] }),
        PersistenceModule.forTesting(ds),
        SettingsModule,
        IndexStatusModule,
        // As AppModule: the global per-user limit (rateLimit defaults: 30 a minute).
        ...(opts.throttle ? [ThrottlerModule.forRoot([{ ttl: 60_000, limit: 30 }])] : []),
      ],
      providers: opts.throttle ? [{ provide: APP_GUARD, useClass: UserThrottlerGuard }] : [],
    })
      .overrideProvider(ADMIN_TOKEN)
      .useValue(config.identity.keycloak?.enabled ? null : TOKEN)
      .compile();
    app = moduleRef.createNestApplication({ logger: false });
    app.use(cookieParser());
    app.use(fakeSession);
    await app.init();
  }

  const server = (): Parameters<typeof request>[0] =>
    (app as INestApplication).getHttpServer() as Parameters<typeof request>[0];

  const adminCookie = (): string =>
    `${ADMIN_COOKIE}=${(app as INestApplication).get(AdminSessionService).issue()}`;

  const asAdmin = (): request.Test =>
    request(server())
      .get(ROUTE)
      .set('Host', HOST)
      .set('Origin', `http://${HOST}`)
      .set('Cookie', adminCookie());

  describe('single-user mode', () => {
    it('gives the admin the index status, no-store, without the other keys of /status', async () => {
      await start();
      const res = await asAdmin();
      expect(res.status).toBe(200);
      expect(res.headers['cache-control']).toBe('no-store');
      expect(res.body).toStrictEqual({ agent: 'ok', status: STATUS });
      expect(fetchMock).toHaveBeenCalledTimes(1);
      expect(fetchMock.mock.calls[0]![0]).toBe('http://127.0.0.1:7777/v1/status');
    });

    it('refuses a browser without the admin cookie (403 admin_required)', async () => {
      await start();
      const res = await request(server()).get(ROUTE).set('Host', HOST);
      expect(res.status).toBe(403);
      expect(res.body.code).toBe('admin_required');
      expect(fetchMock).not.toHaveBeenCalled();
    });

    it('refuses a forged admin cookie (403 admin_required)', async () => {
      await start();
      const res = await request(server())
        .get(ROUTE)
        .set('Host', HOST)
        .set('Cookie', `${ADMIN_COOKIE}=v1.forged`);
      expect(res.status).toBe(403);
      expect(res.body.code).toBe('admin_required');
      expect(fetchMock).not.toHaveBeenCalled();
    });

    it('refuses a foreign Host, even with the admin cookie (DNS rebinding)', async () => {
      await start();
      const res = await request(server())
        .get(ROUTE)
        .set('Host', 'evil.example.test:3000')
        .set('Cookie', adminCookie());
      expect(res.status).toBe(403);
      expect(res.body.code).toBe('untrusted_request');
      expect(fetchMock).not.toHaveBeenCalled();
    });

    it('refuses a foreign Origin, even with the admin cookie', async () => {
      await start();
      const res = await request(server())
        .get(ROUTE)
        .set('Host', HOST)
        .set('Origin', 'https://evil.example.test')
        .set('Cookie', adminCookie());
      expect(res.status).toBe(403);
      expect(res.body.code).toBe('untrusted_request');
      expect(fetchMock).not.toHaveBeenCalled();
    });
  });

  describe('OIDC mode', () => {
    it('gives an admin of the admin group the index status', async () => {
      await start(OIDC);
      const res = await request(server())
        .get(ROUTE)
        .set('Host', HOST)
        .set('x-test-groups', 'Polder_Users,Polder_Admins');
      expect(res.status).toBe(200);
      expect(res.headers['cache-control']).toBe('no-store');
      expect(res.body).toStrictEqual({ agent: 'ok', status: STATUS });
    });

    it('refuses a signed-in user outside the admin group (403 group_required)', async () => {
      await start(OIDC);
      const res = await request(server())
        .get(ROUTE)
        .set('Host', HOST)
        .set('x-test-groups', 'Polder_Users');
      expect(res.status).toBe(403);
      expect(res.body.code).toBe('group_required');
      expect(fetchMock).not.toHaveBeenCalled();
    });

    it('ignores the single-user admin cookie', async () => {
      await start(OIDC);
      const res = await request(server())
        .get(ROUTE)
        .set('Host', HOST)
        .set('x-test-groups', 'Polder_Users')
        .set('Cookie', `${ADMIN_COOKIE}=v1.anything`);
      expect(res.status).toBe(403);
      expect(res.body.code).toBe('group_required');
    });
  });

  describe('the agent failing', () => {
    it('answers 200 unavailable when the agent cannot be reached', async () => {
      fetchMock.mockImplementation(() => Promise.reject(new TypeError('fetch failed')));
      await start();
      const res = await asAdmin();
      expect(res.status).toBe(200);
      expect(res.headers['cache-control']).toBe('no-store');
      expect(res.body).toStrictEqual({ agent: 'unavailable', status: null });
    });

    it('answers 200 error when the agent answers something else', async () => {
      fetchMock.mockImplementation(() =>
        Promise.resolve(
          new Response(JSON.stringify({ index: { roots: [], run: { state: 'paused' } } }), {
            status: 200,
            headers: { 'content-type': 'application/json' },
          }),
        ),
      );
      await start();
      const res = await asAdmin();
      expect(res.status).toBe(200);
      expect(res.headers['cache-control']).toBe('no-store');
      expect(res.body).toStrictEqual({ agent: 'error', status: null });
    });
  });

  describe('the agent, by the index-status capability (ADR 0025)', () => {
    /** Moves the index-status capability from the filesystem agent to `to`, or drops it. */
    const moveCapability =
      (to: 'jira' | null) =>
      (config: PolderConfig): void => {
        const { filesystem, jira } = config.agents;
        if (!filesystem || !jira) throw new Error('the shipped manifests enable both agents');
        filesystem.capabilities = filesystem.capabilities.filter((c) => c !== 'index-status');
        if (to === 'jira') jira.capabilities = [...jira.capabilities, 'index-status'];
      };

    it('asks the agent that declares the capability, whatever its id', async () => {
      await start({}, { adjust: moveCapability('jira') });
      const res = await asAdmin();
      expect(res.status).toBe(200);
      expect(res.body).toStrictEqual({ agent: 'ok', status: STATUS });
      expect(fetchMock.mock.calls[0]![0]).toBe('http://127.0.0.1:9999/v1/status');
    });

    it('answers unavailable without a call when no enabled agent declares it', async () => {
      await start({}, { adjust: moveCapability(null) });
      const res = await asAdmin();
      expect(res.status).toBe(200);
      expect(res.body).toStrictEqual({ agent: 'unavailable', status: null });
      expect(fetchMock).not.toHaveBeenCalled();
    });

    it('answers unavailable without a call when several agents declare it', async () => {
      await start(
        {},
        {
          adjust: (config) => {
            const { jira } = config.agents;
            if (!jira) throw new Error('the shipped manifests enable jira');
            jira.capabilities = [...jira.capabilities, 'index-status'];
          },
        },
      );
      const res = await asAdmin();
      expect(res.status).toBe(200);
      expect(res.body).toStrictEqual({ agent: 'unavailable', status: null });
      expect(fetchMock).not.toHaveBeenCalled();
    });
  });

  describe('rate limit', () => {
    it('lets the web app poll more often than the global limit', async () => {
      await start({}, { throttle: true });
      for (let i = 0; i < 40; i++) {
        expect((await asAdmin()).status).toBe(200);
      }
    });
  });
});
