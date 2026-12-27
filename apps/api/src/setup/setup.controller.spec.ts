/**
 * The setup routes over HTTP, with a fake run-all control channel on loopback: 404 under OIDC,
 * the Host/Origin check, the admin cookie, JSON only, `confirmNetwork` required, strict input
 * validation (nothing reaches run-all on a refusal), the job routes (camelCase, reuse of the
 * hardware job, 409 passed through, cancel of a finished job), finish (reload only), index
 * (202/200/409 `not_ready`), status from the channel (and without one), the search for model
 * packs (its result checked entry by entry, an older run-all's refusal), the routes for an
 * installed LibreOffice (strict body, program name checked again, results cut down), and the
 * rate limit:
 * the polled routes get more room than the routes that start something.
 */

import { tmpdir } from 'node:os';
import { join } from 'node:path';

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
import { PersistenceModule } from '../persistence/persistence.module';
import { createInMemoryDataSource } from '../persistence/test-utils';
import { SettingsModule } from '../settings/settings.module';
import { testConfig } from '../settings/settings.test-utils';

import { ControlChannelClient } from './control-channel.client';
import { SetupModule } from './setup.module';
import { CONTROL_CHANNEL_CLIENT } from './setup.service';
import { authorized, FAKE_TOKEN, type FakeChannel, startFakeChannel } from './setup.test-utils';

const TOKEN: AdminToken = { value: 'k'.repeat(43), source: 'file', path: null };
const HOST = '127.0.0.1:3000';
const WEB = 'http://127.0.0.1:4200';
/** An absolute folder on this machine (it need not exist). */
const ABSOLUTE = join(tmpdir(), 'polder-example-folder');
/** An absolute path to a program named as LibreOffice's (it need not exist). */
const SOFFICE_DIR = join(tmpdir(), 'polder-example-office', 'program');
const SOFFICE = join(SOFFICE_DIR, 'soffice');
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

describe('setup HTTP API', () => {
  let app: INestApplication | undefined;
  let ds: DataSource | undefined;
  let channel: FakeChannel;

  beforeEach(async () => {
    channel = await startFakeChannel();
  });

  afterEach(async () => {
    await app?.close();
    if (ds?.isInitialized) await ds.destroy();
    app = undefined;
    ds = undefined;
    await channel.close();
  });

  async function start(
    raw: Record<string, unknown> = {},
    opts: { channel?: boolean; throttle?: boolean } = {},
  ): Promise<void> {
    const config = testConfig({ api: { corsOrigins: [WEB] }, ...raw });
    ds = await createInMemoryDataSource();
    const client =
      opts.channel === false
        ? null
        : new ControlChannelClient({ port: channel.port, token: FAKE_TOKEN }, { timeoutMs: 2000 });
    const moduleRef = await Test.createTestingModule({
      imports: [
        ConfigModule.forRoot({ isGlobal: true, ignoreEnvFile: true, load: [() => config] }),
        PersistenceModule.forTesting(ds),
        SettingsModule,
        SetupModule,
        // As AppModule: the global per-user limit (rateLimit defaults: 30 a minute).
        ...(opts.throttle ? [ThrottlerModule.forRoot([{ ttl: 60_000, limit: 30 }])] : []),
      ],
      providers: opts.throttle ? [{ provide: APP_GUARD, useClass: UserThrottlerGuard }] : [],
    })
      .overrideProvider(ADMIN_TOKEN)
      .useValue(config.identity.keycloak?.enabled ? null : TOKEN)
      .overrideProvider(CONTROL_CHANNEL_CLIENT)
      .useValue(client)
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

  const asAdmin = (req: request.Test): request.Test =>
    req.set('Host', HOST).set('Origin', `http://${HOST}`).set('Cookie', adminCookie());

  const download = {
    profileId: 'cpu-16gb',
    acceptLicenses: ['Apache-2.0'],
    confirmNetwork: true,
  };

  describe('access', () => {
    const routes: Array<[string, string, object | undefined]> = [
      ['get', '/api/setup/status', undefined],
      ['post', '/api/setup/hardware', undefined],
      ['post', '/api/setup/models/download', download],
      ['post', '/api/setup/models/import', { profileId: 'cpu-16gb', path: ABSOLUTE }],
      ['post', '/api/setup/models/find-packs', undefined],
      ['post', '/api/setup/folder', { path: ABSOLUTE }],
      ['post', '/api/setup/libreoffice/find', undefined],
      ['post', '/api/setup/libreoffice', { enabled: false }],
      ['post', '/api/setup/ocr', { enabled: false }],
      ['post', '/api/setup/benchmark', undefined],
      ['get', '/api/setup/jobs/j1', undefined],
      ['post', '/api/setup/jobs/j1/cancel', undefined],
      ['post', '/api/setup/finish', undefined],
      ['post', '/api/setup/index', undefined],
    ];

    const call = (method: string, path: string, body?: object): request.Test => {
      const req = method === 'get' ? request(server()).get(path) : request(server()).post(path);
      return body === undefined ? req : req.send(body);
    };

    it.each(routes)(
      '%s %s does not exist under OIDC, even for an admin',
      async (method, path, body) => {
        await start(OIDC);
        const res = await call(method, path, body)
          .set('Host', HOST)
          .set('x-test-groups', 'Polder_Users,Polder_Admins');
        expect(res.status).toBe(404);
        expect(channel.requests).toHaveLength(0);
      },
    );

    it.each(routes)('%s %s needs the admin cookie', async (method, path, body) => {
      await start();
      const res = await call(method, path, body).set('Host', HOST);
      expect(res.status).toBe(403);
      expect(res.body.code).toBe('admin_required');
      expect(channel.requests).toHaveLength(0);
    });

    it.each(routes)('%s %s refuses a foreign Host (DNS rebinding)', async (method, path, body) => {
      await start();
      const res = await call(method, path, body)
        .set('Host', 'evil.example.test:3000')
        .set('Cookie', adminCookie());
      expect(res.status).toBe(403);
      expect(res.body.code).toBe('untrusted_request');
      expect(channel.requests).toHaveLength(0);
    });

    it.each(routes)('%s %s refuses a foreign Origin', async (method, path, body) => {
      await start();
      const res = await call(method, path, body)
        .set('Host', HOST)
        .set('Origin', 'https://evil.example.test')
        .set('Cookie', adminCookie());
      expect(res.status).toBe(403);
      expect(res.body.code).toBe('untrusted_request');
      expect(channel.requests).toHaveLength(0);
    });

    it('takes a body as JSON only (415)', async () => {
      await start();
      const res = await asAdmin(request(server()).post('/api/setup/folder'))
        .set('Content-Type', 'text/plain')
        .send(JSON.stringify({ path: ABSOLUTE }));
      expect(res.status).toBe(415);
      expect(channel.requests).toHaveLength(0);
    });

    it('answers 503 without a control channel', async () => {
      await start({}, { channel: false });
      const res = await asAdmin(request(server()).post('/api/setup/hardware'));
      expect(res.status).toBe(503);
      expect(res.body.code).toBe('unavailable');
    });
  });

  describe('POST /api/setup/models/download', () => {
    it.each([
      ['without confirmNetwork', { profileId: 'cpu-16gb', acceptLicenses: [] }],
      ['with confirmNetwork false', { ...download, confirmNetwork: false }],
      ['with confirmNetwork "true"', { ...download, confirmNetwork: 'true' }],
      ['with confirmNetwork 1', { ...download, confirmNetwork: 1 }],
    ])('refuses a download %s and contacts nobody', async (_label, body) => {
      await start();
      const res = await asAdmin(request(server()).post('/api/setup/models/download')).send(body);
      expect(res.status).toBe(400);
      expect(res.body.code).toBe('network_not_confirmed');
      expect(channel.requests).toHaveLength(0);
    });

    it('starts the job with the profile and the accepted licenses (202)', async () => {
      channel.routes.set('POST /jobs', () => ({
        status: 202,
        body: { id: 'job-1', kind: 'download-models', state: 'running' },
      }));
      await start();
      const res = await asAdmin(request(server()).post('/api/setup/models/download')).send(
        download,
      );
      expect(res.status).toBe(202);
      expect(res.headers['cache-control']).toBe('no-store');
      expect(res.body).toEqual({ id: 'job-1', kind: 'download-models', state: 'running' });
      const sent = authorized(channel);
      expect(sent).toHaveLength(1);
      expect(sent[0]!.body).toEqual({
        kind: 'download-models',
        args: { profile: 'cpu-16gb', accept_licenses: ['Apache-2.0'] },
      });
    });

    it('passes a 409 of run-all through as `busy`', async () => {
      channel.routes.set('POST /jobs', () => ({
        status: 409,
        body: { error: 'a setup job is already running' },
      }));
      await start();
      const res = await asAdmin(request(server()).post('/api/setup/models/download')).send(
        download,
      );
      expect(res.status).toBe(409);
      expect(res.body).toMatchObject({ code: 'busy', message: 'a setup job is already running' });
    });

    it('maps a refusal of run-all to 400 `invalid`', async () => {
      channel.routes.set('POST /jobs', () => ({ status: 400, body: { error: 'unknown profile' } }));
      await start();
      const res = await asAdmin(request(server()).post('/api/setup/models/download')).send(
        download,
      );
      expect(res.status).toBe(400);
      expect(res.body).toMatchObject({ code: 'invalid', message: 'unknown profile' });
      expect(res.body).not.toHaveProperty('reasonCode');
      expect(res.body).not.toHaveProperty('reasonParams');
    });

    it("passes on the code and values of run-all's refusal, checked (#261)", async () => {
      channel.routes.set('POST /jobs', () => ({
        status: 400,
        body: {
          error: 'a Start menu shortcut is made only for a Polder bundle on Windows',
          code: 'start_menu_not_offered',
          params: { path: 'D:/x', 'x-y': 1, nested: { a: 1 }, big: 3 },
        },
      }));
      await start();
      const res = await asAdmin(request(server()).post('/api/setup/models/download')).send(
        download,
      );
      expect(res.status).toBe(400);
      expect(res.body).toMatchObject({
        code: 'invalid',
        message: 'a Start menu shortcut is made only for a Polder bundle on Windows',
        reasonCode: 'start_menu_not_offered',
        reasonParams: { path: 'D:/x', big: 3 },
      });
      expect(res.body.reasonParams).not.toHaveProperty('x-y');
      expect(res.body.reasonParams).not.toHaveProperty('nested');
    });

    it('drops a refusal code that breaks the rules, keeping the English text', async () => {
      channel.routes.set('POST /jobs', () => ({
        status: 400,
        body: { error: 'odd', code: '<b>Not A Code</b>', params: { a: 1 } },
      }));
      await start();
      const res = await asAdmin(request(server()).post('/api/setup/models/download')).send(
        download,
      );
      expect(res.status).toBe(400);
      expect(res.body).toMatchObject({ code: 'invalid', message: 'odd' });
      expect(res.body).not.toHaveProperty('reasonCode');
    });
  });

  describe('input validation', () => {
    const tooLong = join(tmpdir(), 'a'.repeat(1100));
    it.each([
      [
        'download',
        '/api/setup/models/download',
        { ...download, profileId: 'CPU_16GB' },
        'profileId',
      ],
      ['download', '/api/setup/models/download', { ...download, profileId: '../x' }, 'profileId'],
      [
        'download',
        '/api/setup/models/download',
        { ...download, acceptLicenses: 'MIT' },
        'acceptLicenses',
      ],
      [
        'download',
        '/api/setup/models/download',
        { ...download, acceptLicenses: ['--all'] },
        'acceptLicenses',
      ],
      ['download', '/api/setup/models/download', { ...download, extra: 1 }, 'extra'],
      [
        'import',
        '/api/setup/models/import',
        { profileId: 'cpu-16gb', path: 'relative/pack.tar' },
        'path',
      ],
      [
        'import',
        '/api/setup/models/import',
        { profileId: 'cpu-16gb', path: `${ABSOLUTE}\u0000x` },
        'path',
      ],
      ['import', '/api/setup/models/import', { profileId: 'cpu-16gb' }, 'path'],
      ['import', '/api/setup/models/import', { path: ABSOLUTE }, 'profileId'],
      ['folder', '/api/setup/folder', { path: tooLong }, 'path'],
      ['folder', '/api/setup/folder', { path: '' }, 'path'],
      ['folder', '/api/setup/folder', { path: 42 }, 'path'],
      ['folder', '/api/setup/folder', { path: `${ABSOLUTE}\n` }, 'path'],
      ['folder', '/api/setup/folder', [ABSOLUTE], 'body'],
      ['libreoffice', '/api/setup/libreoffice', {}, 'enabled'],
      ['libreoffice', '/api/setup/libreoffice', { enabled: 'yes' }, 'enabled'],
      ['libreoffice', '/api/setup/libreoffice', { enabled: true }, 'path'],
      ['libreoffice', '/api/setup/libreoffice', { enabled: true, path: 'soffice' }, 'path'],
      ['libreoffice', '/api/setup/libreoffice', { enabled: true, path: tooLong }, 'path'],
      ['libreoffice', '/api/setup/libreoffice', { enabled: true, path: SOFFICE_DIR }, 'path'],
      [
        'libreoffice',
        '/api/setup/libreoffice',
        { enabled: true, path: join(SOFFICE_DIR, 'sh') },
        'path',
      ],
      ['libreoffice', '/api/setup/libreoffice', { enabled: true, path: `${SOFFICE}\n` }, 'path'],
      ['libreoffice', '/api/setup/libreoffice', { enabled: false, path: SOFFICE }, 'path'],
      ['libreoffice', '/api/setup/libreoffice', { enabled: false, extra: 1 }, 'extra'],
      ['libreoffice', '/api/setup/libreoffice', [SOFFICE], 'body'],
      ['ocr', '/api/setup/ocr', {}, 'enabled'],
      ['ocr', '/api/setup/ocr', { enabled: 'no' }, 'enabled'],
      ['ocr', '/api/setup/ocr', { enabled: true, path: SOFFICE }, 'path'],
    ])('%s refuses a bad body (%#) with 400 naming %s', async (_kind, path, body, field) => {
      await start();
      const res = await asAdmin(request(server()).post(path)).send(body as object);
      expect(res.status).toBe(400);
      expect(res.body.code).toBe('invalid');
      expect(Object.keys(res.body.fieldErrors ?? {})).toContain(field);
      expect(channel.requests).toHaveLength(0);
    });

    it('refuses a malformed job id', async () => {
      await start();
      const res = await asAdmin(request(server()).get('/api/setup/jobs/a.b'));
      expect(res.status).toBe(400);
      expect(res.body.code).toBe('invalid');
      expect(channel.requests).toHaveLength(0);
    });
  });

  describe('jobs', () => {
    it('starts an import and a folder job with their arguments', async () => {
      channel.routes.set('POST /jobs', (req) => ({
        status: 202,
        body: { id: 'j9', kind: (req.body as { kind: string }).kind, state: 'running' },
      }));
      await start();
      const imp = await asAdmin(request(server()).post('/api/setup/models/import')).send({
        profileId: 'cpu-16gb',
        path: ABSOLUTE,
      });
      expect(imp.status).toBe(202);
      const folder = await asAdmin(request(server()).post('/api/setup/folder')).send({
        path: ABSOLUTE,
      });
      expect(folder.status).toBe(202);
      expect(authorized(channel).map((r) => r.body)).toEqual([
        { kind: 'import-pack', args: { profile: 'cpu-16gb', path: ABSOLUTE } },
        { kind: 'filesystem-root', args: { path: ABSOLUTE } },
      ]);
    });

    it('starts the Start menu shortcut job without arguments, whatever the body says', async () => {
      channel.routes.set('POST /jobs', (req) => ({
        status: 202,
        body: { id: 'sm1', kind: (req.body as { kind: string }).kind, state: 'running' },
      }));
      await start();
      const res = await asAdmin(request(server()).post('/api/setup/start-menu-shortcut')).send({
        path: ABSOLUTE,
      });
      expect(res.status).toBe(202);
      expect(res.body).toEqual({ id: 'sm1', kind: 'start-menu-shortcut', state: 'running' });
      expect(authorized(channel).map((r) => r.body)).toEqual([
        { kind: 'start-menu-shortcut', args: {} },
      ]);
    });

    it('starts the computer test without arguments, whatever the body says (#313)', async () => {
      channel.routes.set('POST /jobs', (req) => ({
        status: 202,
        body: { id: 'bm1', kind: (req.body as { kind: string }).kind, state: 'running' },
      }));
      await start();
      const res = await asAdmin(request(server()).post('/api/setup/benchmark')).send({
        profile: 'strix-halo-128gb',
        path: ABSOLUTE,
      });
      expect(res.status).toBe(202);
      expect(res.body).toEqual({ id: 'bm1', kind: 'benchmark', state: 'running' });
      expect(authorized(channel).map((r) => r.body)).toEqual([{ kind: 'benchmark', args: {} }]);
    });

    it('answers a job in camelCase with its progress', async () => {
      const progress = {
        model: 'bge-m3-f16',
        file: 'bge-m3-f16.gguf',
        phase: 'download',
        bytes: 10,
        total: 100,
        rate: 5,
        eta: 18,
      };
      channel.routes.set('GET /jobs/*', () => ({
        status: 200,
        body: {
          id: 'j1',
          kind: 'download-models',
          state: 'running',
          progress,
          result: null,
          error: null,
          started_at: '2026-11-18T10:00:00+00:00',
          ended_at: null,
        },
      }));
      await start();
      const res = await asAdmin(request(server()).get('/api/setup/jobs/j1'));
      expect(res.status).toBe(200);
      expect(res.body).toEqual({
        id: 'j1',
        kind: 'download-models',
        state: 'running',
        progress,
        result: null,
        error: null,
        startedAt: '2026-11-18T10:00:00+00:00',
        endedAt: null,
      });
    });

    it('passes on the code of a job error with its values, checked (#261)', async () => {
      channel.routes.set('GET /jobs/*', () => ({
        status: 200,
        body: {
          id: 'j2',
          kind: 'filesystem-root',
          state: 'failed',
          progress: null,
          result: null,
          error: 'filesystem-root: /x/gone does not exist',
          error_code: 'folder_missing',
          error_params: {
            path: '/x/gone\n(typed)',
            seconds: 2.5,
            ok: true,
            none: null,
            'Bad-Name': 'dropped',
            nested: { a: 1 },
            list: ['a'],
            huge: 'y'.repeat(5000),
          },
          started_at: '2026-11-18T10:00:00+00:00',
          ended_at: '2026-11-18T10:00:01+00:00',
        },
      }));
      await start();
      const res = await asAdmin(request(server()).get('/api/setup/jobs/j2'));
      expect(res.status).toBe(200);
      expect(res.body.error).toBe('filesystem-root: /x/gone does not exist');
      expect(res.body.errorCode).toBe('folder_missing');
      expect(res.body.errorParams).toEqual({
        path: '/x/gone (typed)',
        seconds: 2.5,
        ok: true,
        none: null,
        huge: 'y'.repeat(1024),
      });
      expect(res.body).not.toHaveProperty('error_code');
      expect(res.body).not.toHaveProperty('error_params');
    });

    it('leaves out an error code of another shape, or one without an error', async () => {
      let body: Record<string, unknown> = {
        id: 'j3',
        kind: 'filesystem-root',
        state: 'failed',
        error: 'filesystem-root: odd',
        error_code: '<b>Folder</b>',
        error_params: { path: '/x' },
      };
      channel.routes.set('GET /jobs/*', () => ({ status: 200, body }));
      await start();
      let res = await asAdmin(request(server()).get('/api/setup/jobs/j3'));
      expect(res.body.error).toBe('filesystem-root: odd');
      expect(res.body).not.toHaveProperty('errorCode');
      expect(res.body).not.toHaveProperty('errorParams');

      body = {
        id: 'j3',
        kind: 'filesystem-root',
        state: 'succeeded',
        error: null,
        error_code: 'x',
      };
      res = await asAdmin(request(server()).get('/api/setup/jobs/j3'));
      expect(res.body).not.toHaveProperty('errorCode');
    });

    it('maps an unknown job to 404 `job_not_found`', async () => {
      await start();
      const res = await asAdmin(request(server()).get('/api/setup/jobs/gone'));
      expect(res.status).toBe(404);
      expect(res.body.code).toBe('job_not_found');
    });

    it('cancels a job', async () => {
      channel.routes.set('POST /jobs/*/cancel', () => ({
        status: 200,
        body: { id: 'j1', kind: 'download-models', state: 'cancelled' },
      }));
      await start();
      const res = await asAdmin(request(server()).post('/api/setup/jobs/j1/cancel'));
      expect(res.status).toBe(200);
      expect(res.body).toMatchObject({ id: 'j1', state: 'cancelled' });
      expect(authorized(channel).map((r) => `${r.method} ${r.path}`)).toEqual([
        'POST /jobs/j1/cancel',
      ]);
    });

    it('answers the job as it is when it had already finished (409)', async () => {
      channel.routes.set('POST /jobs/*/cancel', () => ({
        status: 409,
        body: { error: 'the job already finished' },
      }));
      channel.routes.set('GET /jobs/*', () => ({
        status: 200,
        body: { id: 'j1', kind: 'download-models', state: 'succeeded' },
      }));
      await start();
      const res = await asAdmin(request(server()).post('/api/setup/jobs/j1/cancel'));
      expect(res.status).toBe(200);
      expect(res.body).toMatchObject({ id: 'j1', state: 'succeeded' });
      expect(authorized(channel).map((r) => `${r.method} ${r.path}`)).toEqual([
        'POST /jobs/j1/cancel',
        'GET /jobs/j1',
      ]);
    });

    it('reads the job when the cancel answers 202 while it still stops', async () => {
      channel.routes.set('POST /jobs/*/cancel', () => ({
        status: 202,
        body: { status: 'stopping' },
      }));
      channel.routes.set('GET /jobs/*', () => ({
        status: 200,
        body: { id: 'j1', kind: 'download-models', state: 'running' },
      }));
      await start();
      const res = await asAdmin(request(server()).post('/api/setup/jobs/j1/cancel'));
      expect(res.status).toBe(200);
      expect(res.body).toMatchObject({ id: 'j1', state: 'running' });
    });

    it('reports a channel answer that is not a job as 502 `channel_error`', async () => {
      channel.routes.set('GET /jobs/*', () => ({
        status: 200,
        body: { id: 'j1', kind: 'rm -rf' },
      }));
      await start();
      const res = await asAdmin(request(server()).get('/api/setup/jobs/j1'));
      expect(res.status).toBe(502);
      expect(res.body.code).toBe('channel_error');
    });

    it('reports a channel of another run as 502 without details, and never sends it the token', async () => {
      // Another run's channel on the port: its proof does not match this gateway's token.
      await channel.close();
      channel = await startFakeChannel('U'.repeat(43));
      await start();
      const res = await asAdmin(request(server()).get('/api/setup/jobs/j1'));
      expect(res.status).toBe(502);
      expect(res.body.code).toBe('channel_error');
      expect(JSON.stringify(res.body)).not.toContain(FAKE_TOKEN);
      expect(authorized(channel)).toHaveLength(0);
    });
  });

  describe('POST /api/setup/hardware', () => {
    it('starts a hardware job, then reuses it while it runs or once it succeeded', async () => {
      let state = 'running';
      channel.routes.set('POST /jobs', () => ({
        status: 202,
        body: { id: 'hw-1', kind: 'hardware', state: 'running' },
      }));
      channel.routes.set('GET /jobs/*', () => ({
        status: 200,
        body: {
          id: 'hw-1',
          kind: 'hardware',
          state,
          result: state === 'succeeded' ? { profile_id: 'cpu-16gb' } : null,
        },
      }));
      await start();
      const first = await asAdmin(request(server()).post('/api/setup/hardware'));
      expect(first.status).toBe(202);
      expect(first.body).toMatchObject({ id: 'hw-1', state: 'running' });
      state = 'succeeded';
      const second = await asAdmin(request(server()).post('/api/setup/hardware'));
      expect(second.body).toMatchObject({
        id: 'hw-1',
        state: 'succeeded',
        result: { profile_id: 'cpu-16gb' },
      });
      const starts = authorized(channel).filter((r) => r.method === 'POST');
      expect(starts).toHaveLength(1);
      expect(starts[0]!.body).toEqual({ kind: 'hardware', args: {} });
    });

    it('does not exist as a GET (a GET never starts a job)', async () => {
      await start();
      const res = await asAdmin(request(server()).get('/api/setup/hardware'));
      expect(res.status).toBe(404);
      expect(channel.requests).toHaveLength(0);
    });

    it('starts a new job once the last one failed', async () => {
      let n = 0;
      channel.routes.set('POST /jobs', () => ({
        status: 202,
        body: { id: `hw-${++n}`, kind: 'hardware', state: 'running' },
      }));
      channel.routes.set('GET /jobs/*', (req) => ({
        status: 200,
        body: {
          id: req.path.split('/')[2],
          kind: 'hardware',
          state: 'failed',
          error: 'probe failed',
        },
      }));
      await start();
      await asAdmin(request(server()).post('/api/setup/hardware'));
      const again = await asAdmin(request(server()).post('/api/setup/hardware'));
      expect(again.body.id).toBe('hw-2');
    });
  });

  describe('POST /api/setup/models/find-packs', () => {
    const PACK = join(tmpdir(), 'polder-models-cpu-16gb.zip');
    const MODIFIED = '2026-11-20T09:30:00+01:00';
    const pack = (over: Record<string, unknown> = {}): Record<string, unknown> => ({
      path: PACK,
      size: 4_200_000_000,
      modified: MODIFIED,
      profile: 'cpu-16gb',
      ...over,
    });

    /** run-all answers every job as `find-packs` in `state`, with `result`. */
    function findPacks(state: string, result: unknown): void {
      let n = 0;
      channel.routes.set('POST /jobs', () => ({
        status: 202,
        body: { id: `fp-${++n}`, kind: 'find-packs', state: 'running' },
      }));
      channel.routes.set('GET /jobs/*', (req) => ({
        status: 200,
        body: { id: req.path.split('/')[2], kind: 'find-packs', state, result },
      }));
    }

    it('starts a find-packs job without arguments and answers its packs (202)', async () => {
      findPacks('succeeded', { packs: [pack(), pack({ profile: null })] });
      await start();
      const res = await asAdmin(request(server()).post('/api/setup/models/find-packs'));
      expect(res.status).toBe(202);
      expect(res.headers['cache-control']).toBe('no-store');
      expect(res.body).toMatchObject({ id: 'fp-1', kind: 'find-packs', state: 'succeeded' });
      expect(res.body.result).toEqual({
        packs: [
          { path: PACK, size: 4_200_000_000, modified: MODIFIED, profile: 'cpu-16gb' },
          { path: PACK, size: 4_200_000_000, modified: MODIFIED, profile: null },
        ],
      });
      const starts = authorized(channel).filter((r) => r.method === 'POST');
      expect(starts.map((r) => r.body)).toEqual([{ kind: 'find-packs', args: {} }]);
    });

    it('drops malformed entries and keeps the order', async () => {
      const good = (name: string) => pack({ path: join(tmpdir(), name) });
      findPacks('succeeded', {
        packs: [
          good('polder-models-a.zip'),
          'not an entry',
          null,
          pack({ path: 'relative/polder-models-cpu-16gb.zip' }),
          pack({ path: `${PACK}\u0000x` }),
          pack({ path: join(tmpdir(), 'polder-models-\u202egpj.zip') }),
          pack({ path: 42 }),
          pack({ path: undefined }),
          pack({ size: '4200000000' }),
          pack({ size: -1 }),
          pack({ size: 1.5 }),
          pack({ size: Number.MAX_SAFE_INTEGER * 2 }),
          pack({ modified: 'yesterday' }),
          pack({ modified: 1_763_628_600 }),
          pack({ modified: undefined }),
          good('polder-models-b.zip'),
        ],
      });
      await start();
      const res = await asAdmin(request(server()).post('/api/setup/models/find-packs'));
      expect(res.status).toBe(202);
      expect(res.body.result.packs.map((p: { path: string }) => p.path)).toEqual([
        join(tmpdir(), 'polder-models-a.zip'),
        join(tmpdir(), 'polder-models-b.zip'),
      ]);
    });

    it('turns a profile that is no profile id into null and cleans the date', async () => {
      findPacks('succeeded', {
        packs: [
          pack({ profile: '../etc' }),
          pack({ profile: 'CPU_16GB' }),
          pack({ profile: 7 }),
          pack({ modified: `${MODIFIED}\u200f` }),
        ],
      });
      await start();
      const res = await asAdmin(request(server()).post('/api/setup/models/find-packs'));
      const packs = res.body.result.packs as Array<{ profile: unknown; modified: string }>;
      expect(packs.map((p) => p.profile)).toEqual([null, null, null, 'cpu-16gb']);
      expect(packs[3]!.modified).toBe(MODIFIED);
    });

    it('answers at most 20 packs', async () => {
      const many = Array.from({ length: 25 }, (_, i) =>
        pack({ path: join(tmpdir(), `polder-models-${i}.zip`) }),
      );
      findPacks('succeeded', { packs: many });
      await start();
      const res = await asAdmin(request(server()).post('/api/setup/models/find-packs'));
      expect(res.body.result.packs).toHaveLength(20);
      expect(res.body.result.packs[19].path).toBe(join(tmpdir(), 'polder-models-19.zip'));
    });

    it('answers an empty list for a result without a list of packs', async () => {
      findPacks('succeeded', { packs: 'none' });
      await start();
      const res = await asAdmin(request(server()).post('/api/setup/models/find-packs'));
      expect(res.body.result).toEqual({ packs: [] });
    });

    it('checks the packs of a find-packs job read through GET /api/setup/jobs/:id too', async () => {
      findPacks('succeeded', { packs: [pack({ path: 'relative.zip' }), pack()] });
      await start();
      const res = await asAdmin(request(server()).get('/api/setup/jobs/fp-7'));
      expect(res.status).toBe(200);
      expect(res.body.result).toEqual({
        packs: [{ path: PACK, size: 4_200_000_000, modified: MODIFIED, profile: 'cpu-16gb' }],
      });
    });

    it('reuses a search while it runs, and starts a new one once it ended', async () => {
      let state = 'running';
      let n = 0;
      channel.routes.set('POST /jobs', () => ({
        status: 202,
        body: { id: `fp-${++n}`, kind: 'find-packs', state: 'running' },
      }));
      channel.routes.set('GET /jobs/*', (req) => ({
        status: 200,
        body: { id: req.path.split('/')[2], kind: 'find-packs', state, result: null },
      }));
      await start();
      const first = await asAdmin(request(server()).post('/api/setup/models/find-packs'));
      const second = await asAdmin(request(server()).post('/api/setup/models/find-packs'));
      expect([first.body.id, second.body.id]).toEqual(['fp-1', 'fp-1']);
      state = 'succeeded';
      const again = await asAdmin(request(server()).post('/api/setup/models/find-packs'));
      expect(again.body.id).toBe('fp-2');
      expect(authorized(channel).filter((r) => r.method === 'POST')).toHaveLength(2);
    });

    it('cancels a search that still runs after a minute, then starts a new one', async () => {
      let clock = 1_000_000;
      const now = jest.spyOn(Date, 'now').mockImplementation(() => clock);
      try {
        let n = 0;
        const cancelled: string[] = [];
        channel.routes.set('POST /jobs', () => ({
          status: 202,
          body: { id: `fp-${++n}`, kind: 'find-packs', state: 'running' },
        }));
        channel.routes.set('POST /jobs/*/cancel', (req) => {
          const id = req.path.split('/')[2]!;
          cancelled.push(id);
          return { status: 200, body: { id, kind: 'find-packs', state: 'cancelled' } };
        });
        channel.routes.set('GET /jobs/*', (req) => ({
          status: 200,
          body: { id: req.path.split('/')[2], kind: 'find-packs', state: 'running' },
        }));
        await start();
        const first = await asAdmin(request(server()).post('/api/setup/models/find-packs'));
        clock += 30_000;
        const second = await asAdmin(request(server()).post('/api/setup/models/find-packs'));
        expect([first.body.id, second.body.id]).toEqual(['fp-1', 'fp-1']);
        expect(cancelled).toEqual([]);

        clock += 31_000;
        const third = await asAdmin(request(server()).post('/api/setup/models/find-packs'));
        expect(third.status).toBe(202);
        expect(third.body.id).toBe('fp-2');
        expect(cancelled).toEqual(['fp-1']);
        const calls = authorized(channel).map((r) => `${r.method} ${r.path}`);
        expect(calls.indexOf('POST /jobs/fp-1/cancel')).toBeLessThan(
          calls.lastIndexOf('POST /jobs'),
        );
      } finally {
        now.mockRestore();
      }
    });

    it("maps an older run-all's refusal of the kind to 400 `invalid`", async () => {
      channel.routes.set('POST /jobs', () => ({
        status: 400,
        body: { error: "unknown job kind 'find-packs'" },
      }));
      await start();
      const res = await asAdmin(request(server()).post('/api/setup/models/find-packs'));
      expect(res.status).toBe(400);
      expect(res.body.code).toBe('invalid');
      expect(res.body.message).toContain('unknown job kind');
    });

    it('does not exist as a GET (a GET never starts a job)', async () => {
      await start();
      const res = await asAdmin(request(server()).get('/api/setup/models/find-packs'));
      expect(res.status).toBe(404);
      expect(channel.requests).toHaveLength(0);
    });
  });

  describe('LibreOffice routes', () => {
    const VERSION = '24.8.2.1';
    const found = (over: Record<string, unknown> = {}): Record<string, unknown> => ({
      path: SOFFICE,
      version: VERSION,
      error: null,
      ...over,
    });

    /** run-all answers every job as `kind` in `state`, with `result`. */
    function answerJobs(kind: string, state: string, result: unknown): void {
      let n = 0;
      channel.routes.set('POST /jobs', () => ({
        status: 202,
        body: { id: `lo-${++n}`, kind, state: 'running' },
      }));
      channel.routes.set('GET /jobs/*', (req) => ({
        status: 200,
        body: { id: req.path.split('/')[2], kind, state, result },
      }));
    }

    it('starts a find-libreoffice job without arguments and answers what it found', async () => {
      answerJobs('find-libreoffice', 'succeeded', {
        installations: [
          found(),
          found({ path: join(tmpdir(), 'old', 'soffice.exe'), version: null, error: 'too old' }),
        ],
        current: { schema_version: 1, enabled: true, path: SOFFICE, version: VERSION },
      });
      await start();
      const res = await asAdmin(request(server()).post('/api/setup/libreoffice/find'));
      expect(res.status).toBe(202);
      expect(res.headers['cache-control']).toBe('no-store');
      expect(res.body).toMatchObject({ id: 'lo-1', kind: 'find-libreoffice', state: 'succeeded' });
      expect(res.body.result).toEqual({
        installations: [
          { path: SOFFICE, version: VERSION, error: null },
          { path: join(tmpdir(), 'old', 'soffice.exe'), version: null, error: 'too old' },
        ],
        current: { enabled: true, path: SOFFICE, version: VERSION },
      });
      const starts = authorized(channel).filter((r) => r.method === 'POST');
      expect(starts.map((r) => r.body)).toEqual([{ kind: 'find-libreoffice', args: {} }]);
    });

    it('drops installations the install route would refuse, and caps the list', async () => {
      const many = Array.from({ length: 12 }, () => found());
      answerJobs('find-libreoffice', 'succeeded', {
        installations: [
          found({ path: 'relative/soffice' }),
          found({ path: join(tmpdir(), 'sh') }),
          found({ path: `${SOFFICE}\u0007` }),
          'soffice',
          ...many,
        ],
        current: null,
        problem: 'the choice file is damaged\n(x)',
      });
      await start();
      const res = await asAdmin(request(server()).post('/api/setup/libreoffice/find'));
      expect(res.body.result.installations).toHaveLength(8);
      expect(res.body.result.installations.every((i: { path: string }) => i.path === SOFFICE)).toBe(
        true,
      );
      expect(res.body.result.current).toBeNull();
      expect(res.body.result.problem).toBe('the choice file is damaged (x)');
      expect(res.body.result).not.toHaveProperty('problem_code');
    });

    it("passes on the code of a damaged choice file's problem, checked (#261)", async () => {
      answerJobs('find-libreoffice', 'succeeded', {
        installations: [],
        current: null,
        problem: 'libreoffice.json is not a valid LibreOffice choice',
        problem_code: 'libreoffice_choice_damaged',
        problem_params: { path: '/data/libreoffice.json', 'x-y': 1 },
      });
      await start();
      const res = await asAdmin(request(server()).post('/api/setup/libreoffice/find'));
      expect(res.body.result.problem_code).toBe('libreoffice_choice_damaged');
      expect(res.body.result.problem_params).toEqual({ path: '/data/libreoffice.json' });
    });

    it('drops the code of a problem when there is no problem text, or the code is odd', async () => {
      answerJobs('find-libreoffice', 'succeeded', {
        installations: [],
        current: null,
        problem_code: 'libreoffice_choice_damaged',
      });
      await start();
      const res = await asAdmin(request(server()).post('/api/setup/libreoffice/find'));
      expect(res.body.result).not.toHaveProperty('problem_code');
    });

    it('passes on whether LibreOffice can run without network, checked field by field', async () => {
      answerJobs('find-libreoffice', 'succeeded', {
        installations: [],
        current: null,
        confinement: { enforced: true, method: 'sandbox-exec', problem: 'ignored', extra: 1 },
      });
      await start();
      const res = await asAdmin(request(server()).post('/api/setup/libreoffice/find'));
      expect(res.body.result.confinement).toEqual({ enforced: true, method: 'sandbox-exec' });
    });

    it('passes on why LibreOffice cannot run without network, as plain capped text', async () => {
      answerJobs('find-libreoffice', 'succeeded', {
        installations: [],
        current: null,
        confinement: { enforced: false, method: '<b>x</b>', problem: 'no bwrap\n(here)' },
      });
      await start();
      const res = await asAdmin(request(server()).post('/api/setup/libreoffice/find'));
      expect(res.body.result.confinement).toEqual({
        enforced: false,
        method: 'unknown',
        problem: 'no bwrap (here)',
      });
    });

    it('passes on the codes of an unusable program and of a missing block (#261)', async () => {
      answerJobs('find-libreoffice', 'succeeded', {
        installations: [
          found({
            version: null,
            error: 'Polder cannot block it',
            error_code: 'libreoffice_unconfined_not_started',
            error_params: { problem_code: 'windows', 'x-y': 1 },
          }),
          // A code next to a usable program, or of another shape, is dropped.
          found({ error_code: 'libreoffice_not_found' }),
          found({ version: null, error: 'odd', error_code: 'Not A Code' }),
        ],
        current: null,
        confinement: {
          enforced: false,
          method: 'none',
          problem: 'Windows offers no way',
          problem_code: 'windows',
        },
      });
      await start();
      const res = await asAdmin(request(server()).post('/api/setup/libreoffice/find'));
      expect(res.body.result.installations).toEqual([
        {
          path: SOFFICE,
          version: null,
          error: 'Polder cannot block it',
          error_code: 'libreoffice_unconfined_not_started',
          error_params: { problem_code: 'windows' },
        },
        { path: SOFFICE, version: VERSION, error: null },
        { path: SOFFICE, version: null, error: 'odd' },
      ]);
      expect(res.body.result.confinement).toEqual({
        enforced: false,
        method: 'none',
        problem: 'Windows offers no way',
        problem_code: 'windows',
      });
    });

    it('leaves the network block out when run-all does not report it or reports nonsense', async () => {
      answerJobs('find-libreoffice', 'succeeded', {
        installations: [],
        current: null,
        confinement: { enforced: 'yes' },
      });
      await start();
      const res = await asAdmin(request(server()).post('/api/setup/libreoffice/find'));
      expect(res.body.result).not.toHaveProperty('confinement');
    });

    it('shows a version that is no version, and a choice that names no program, as unusable', async () => {
      answerJobs('find-libreoffice', 'succeeded', {
        installations: [found({ version: '<b>24</b>', error: null })],
        current: { enabled: true, path: 'relative/soffice', version: VERSION },
      });
      await start();
      const res = await asAdmin(request(server()).post('/api/setup/libreoffice/find'));
      expect(res.body.result.installations).toEqual([
        { path: SOFFICE, version: null, error: 'LibreOffice did not report a version' },
      ]);
      expect(res.body.result.current).toBeNull();
      expect(res.body.result.currentUnreadable).toBe(true);
    });

    it('reuses a running search and starts a new one once it ended', async () => {
      let state = 'running';
      let n = 0;
      channel.routes.set('POST /jobs', () => ({
        status: 202,
        body: { id: `lo-${++n}`, kind: 'find-libreoffice', state: 'running' },
      }));
      channel.routes.set('GET /jobs/*', (req) => ({
        status: 200,
        body: { id: req.path.split('/')[2], kind: 'find-libreoffice', state, result: null },
      }));
      await start();
      const first = await asAdmin(request(server()).post('/api/setup/libreoffice/find'));
      const second = await asAdmin(request(server()).post('/api/setup/libreoffice/find'));
      expect([first.body.id, second.body.id]).toEqual(['lo-1', 'lo-1']);
      state = 'succeeded';
      const again = await asAdmin(request(server()).post('/api/setup/libreoffice/find'));
      expect(again.body.id).toBe('lo-2');
    });

    it('reuses a search that succeeded within five minutes, not an older one, and not after a change', async () => {
      let endedAt = new Date(Date.now() - 60_000).toISOString();
      let n = 0;
      channel.routes.set('POST /jobs', (req) => ({
        status: 202,
        body: {
          id: `lo-${++n}`,
          kind: (req.body as { kind: string }).kind,
          state: 'running',
        },
      }));
      channel.routes.set('GET /jobs/*', (req) => ({
        status: 200,
        body: {
          id: req.path.split('/')[2],
          kind: 'find-libreoffice',
          state: 'succeeded',
          ended_at: endedAt,
          result: { installations: [], current: null },
        },
      }));
      await start();
      const find = () => asAdmin(request(server()).post('/api/setup/libreoffice/find'));
      const first = await find();
      const second = await find();
      expect([first.body.id, second.body.id]).toEqual(['lo-1', 'lo-1']);

      endedAt = new Date(Date.now() - 301_000).toISOString();
      const old = await find();
      expect(old.body.id).toBe('lo-2');

      endedAt = new Date(Date.now() - 1000).toISOString();
      await asAdmin(request(server()).post('/api/setup/libreoffice')).send({ enabled: false });
      const afterChange = await find();
      expect(afterChange.body.id).not.toBe('lo-2');
      expect(afterChange.body.id).toBe('lo-4');
    });

    it('marks a switched-on choice that names no usable program as unreadable, not as off', async () => {
      answerJobs('find-libreoffice', 'succeeded', {
        installations: [],
        current: { enabled: true, path: 'relative/soffice', version: VERSION },
      });
      await start();
      const res = await asAdmin(request(server()).post('/api/setup/libreoffice/find'));
      expect(res.body.result.current).toBeNull();
      expect(res.body.result.currentUnreadable).toBe(true);
    });

    it('does not mark a switched-off choice, or none, as unreadable', async () => {
      answerJobs('find-libreoffice', 'succeeded', {
        installations: [],
        current: { enabled: false, path: '', version: '' },
      });
      await start();
      const res = await asAdmin(request(server()).post('/api/setup/libreoffice/find'));
      expect(res.body.result).toEqual({
        installations: [],
        current: { enabled: false, path: '', version: '' },
      });
    });

    it("passes an older run-all's refusal of the kind on as 400 invalid", async () => {
      channel.routes.set('POST /jobs', () => ({
        status: 400,
        body: { error: 'unknown job kind' },
      }));
      await start();
      const res = await asAdmin(request(server()).post('/api/setup/libreoffice/find'));
      expect(res.status).toBe(400);
      expect(res.body.code).toBe('invalid');
    });

    it('starts the job to switch on with the path, and the job to switch off without one', async () => {
      channel.routes.set('POST /jobs', (req) => ({
        status: 202,
        body: { id: 'j9', kind: (req.body as { kind: string }).kind, state: 'running' },
      }));
      await start();
      const upper = join(SOFFICE_DIR, 'SOFFICE.EXE');
      const on = await asAdmin(request(server()).post('/api/setup/libreoffice')).send({
        enabled: true,
        path: upper,
      });
      expect(on.status).toBe(202);
      expect(on.body).toEqual({ id: 'j9', kind: 'libreoffice', state: 'running' });
      expect(on.headers['cache-control']).toBe('no-store');
      const off = await asAdmin(request(server()).post('/api/setup/libreoffice')).send({
        enabled: false,
      });
      expect(off.status).toBe(202);
      expect(authorized(channel).map((r) => r.body)).toEqual([
        { kind: 'libreoffice', args: { enabled: true, path: upper } },
        { kind: 'libreoffice', args: { enabled: false } },
      ]);
    });

    it('answers a busy run-all with 409 busy', async () => {
      channel.routes.set('POST /jobs', () => ({
        status: 409,
        body: { error: 'another job runs' },
      }));
      await start();
      const res = await asAdmin(request(server()).post('/api/setup/libreoffice')).send({
        enabled: false,
      });
      expect(res.status).toBe(409);
      expect(res.body.code).toBe('busy');
    });

    it('cuts the result of a libreoffice job down to the choice and the restarted services', async () => {
      answerJobs('libreoffice', 'succeeded', {
        schema_version: 1,
        enabled: true,
        path: SOFFICE,
        version: VERSION,
        config: join(tmpdir(), 'libreoffice.json'),
        restarted: ['filesystem-agent', 7],
      });
      await start();
      const res = await asAdmin(request(server()).get('/api/setup/jobs/lo-5'));
      expect(res.status).toBe(200);
      expect(res.body.result).toEqual({
        enabled: true,
        path: SOFFICE,
        version: VERSION,
        restarted: ['filesystem-agent'],
      });
    });

    it('answers the failed job of a restart that did not work with its error and no result', async () => {
      channel.routes.set('GET /jobs/*', (req) => ({
        status: 200,
        body: {
          id: req.path.split('/')[2],
          kind: 'libreoffice',
          state: 'failed',
          progress: { step: 'restart', step_index: 2, steps: 2 },
          error: 'The LibreOffice setting is saved, but the documents agent did not restart.',
        },
      }));
      await start();
      const res = await asAdmin(request(server()).get('/api/setup/jobs/lo-5'));
      expect(res.body).toMatchObject({ state: 'failed', result: null });
      expect(res.body.progress.step).toBe('restart');
      expect(res.body.error).toContain('saved');
    });

    it('drops a result that is no choice', async () => {
      answerJobs('libreoffice', 'succeeded', { enabled: true, path: 'relative/soffice' });
      await start();
      const res = await asAdmin(request(server()).get('/api/setup/jobs/lo-5'));
      expect(res.body.result).toBeNull();
    });
  });

  describe('POST /api/setup/ocr', () => {
    it('asks run-all to switch OCR, and answers its job (202)', async () => {
      channel.routes.set('POST /jobs', () => ({
        status: 202,
        body: { id: 'o1', kind: 'ocr', state: 'running' },
      }));
      await start();
      for (const enabled of [false, true]) {
        const res = await asAdmin(request(server()).post('/api/setup/ocr')).send({ enabled });
        expect(res.status).toBe(202);
        expect(res.body).toEqual({ id: 'o1', kind: 'ocr', state: 'running' });
      }
      expect(authorized(channel).map((r) => r.body)).toEqual([
        { kind: 'ocr', args: { enabled: false } },
        { kind: 'ocr', args: { enabled: true } },
      ]);
    });

    it.each([
      [
        { enabled: false, restarted: ['filesystem-agent', 7], config: '/data' },
        { enabled: false, restarted: ['filesystem-agent'] },
      ],
      [{ enabled: 'no' }, null],
    ])('cuts the result of the job down to the contract (%#)', async (result, expected) => {
      channel.routes.set('GET /jobs/*', () => ({
        status: 200,
        body: { id: 'o1', kind: 'ocr', state: 'succeeded', result },
      }));
      await start();
      const res = await asAdmin(request(server()).get('/api/setup/jobs/o1'));
      expect(res.body.result).toEqual(expected);
    });
  });

  describe('POST /api/setup/finish', () => {
    it('asks run-all to reload, and only that (202)', async () => {
      channel.routes.set('POST /reload', () => ({ status: 202, body: { status: 'reloading' } }));
      channel.routes.set('POST /index', () => ({ status: 202, body: {} }));
      await start();
      const res = await asAdmin(request(server()).post('/api/setup/finish'));
      expect(res.status).toBe(202);
      expect(res.body).toEqual({ reload: 'started' });
      expect(authorized(channel).map((r) => `${r.method} ${r.path}`)).toEqual(['POST /reload']);
    });

    it("answers a refused reload with 409 `not_ready` and run-all's reason", async () => {
      channel.routes.set('POST /reload', () => ({
        status: 409,
        body: { error: 'no profile is recorded yet' },
      }));
      await start();
      const res = await asAdmin(request(server()).post('/api/setup/finish'));
      expect(res.status).toBe(409);
      expect(res.body).toMatchObject({ code: 'not_ready', message: 'no profile is recorded yet' });
    });
  });

  describe('POST /api/setup/index', () => {
    it.each([
      [202, { index: 'started' }],
      [200, { index: 'already-running' }],
    ])("passes run-all's %i on", async (status, body) => {
      channel.routes.set('POST /index', () => ({ status, body: { results: [] } }));
      await start();
      const res = await asAdmin(request(server()).post('/api/setup/index'));
      expect(res.status).toBe(status);
      expect(res.body).toEqual(body);
      expect(authorized(channel).map((r) => r.path)).toEqual(['/index']);
    });

    it('sends run-all no body for a plain run, also with an empty JSON body', async () => {
      channel.routes.set('POST /index', () => ({ status: 202, body: { results: [] } }));
      await start();
      await asAdmin(request(server()).post('/api/setup/index'));
      await asAdmin(request(server()).post('/api/setup/index').send({}));
      await asAdmin(request(server()).post('/api/setup/index').send({ retryFailed: false }));
      expect(authorized(channel).map((r) => r.body)).toEqual([undefined, undefined, undefined]);
    });

    it('asks run-all to retry the failed files and passes on how many (issue #402)', async () => {
      channel.routes.set('POST /index', () => ({
        status: 202,
        body: {
          retry_failed: true,
          results: [
            { service: 'filesystem-agent', status: 'started', via: 'agent', files_to_retry: 3 },
            { service: 'notes-agent', status: 'started', via: 'agent', files_to_retry: 2 },
            { service: 'other', status: 'started', via: 'pipeline' },
          ],
        },
      }));
      await start();
      const res = await asAdmin(
        request(server()).post('/api/setup/index').send({ retryFailed: true }),
      );
      expect(res.status).toBe(202);
      expect(res.body).toEqual({ index: 'started', filesToRetry: 5 });
      expect(authorized(channel).map((r) => r.body)).toEqual([{ retry_failed: true }]);
    });

    it('leaves the count out when run-all does not give one (a pipeline run)', async () => {
      channel.routes.set('POST /index', () => ({
        status: 200,
        body: {
          retry_failed: true,
          results: [{ service: 'filesystem-agent', status: 'already-running' }],
        },
      }));
      await start();
      const res = await asAdmin(
        request(server()).post('/api/setup/index').send({ retryFailed: true }),
      );
      expect(res.status).toBe(200);
      expect(res.body).toEqual({ index: 'already-running' });
    });

    it('does not claim a retry when an older run-all ignored the request', async () => {
      channel.routes.set('POST /index', () => ({
        status: 202,
        body: { results: [{ service: 'a', status: 'started', files_to_retry: 9 }] },
      }));
      await start();
      const res = await asAdmin(
        request(server()).post('/api/setup/index').send({ retryFailed: true }),
      );
      expect(res.body).toEqual({ index: 'started' });
    });

    it("refuses a retry no agent can do with run-all's text", async () => {
      channel.routes.set('POST /index', () => ({
        status: 409,
        body: { error: 'no agent could start indexing: x: it cannot retry failed files' },
      }));
      await start();
      const res = await asAdmin(
        request(server()).post('/api/setup/index').send({ retryFailed: true }),
      );
      expect(res.status).toBe(409);
      expect(res.body).toMatchObject({
        code: 'not_ready',
        message: 'no agent could start indexing: x: it cannot retry failed files',
      });
    });

    it.each([
      [{ retryFailed: 'yes' }, 'retryFailed'],
      [{ retryFailed: 1 }, 'retryFailed'],
      [{ retry: true }, 'retry'],
      [[true], 'body'],
    ])('refuses a body that is not {retryFailed: boolean}: %j', async (body, field) => {
      await start();
      const res = await asAdmin(request(server()).post('/api/setup/index').send(body));
      expect(res.status).toBe(400);
      expect(res.body.code).toBe('invalid');
      expect(Object.keys(res.body.fieldErrors ?? {})).toContain(field);
      expect(authorized(channel)).toHaveLength(0);
    });

    it("maps run-all's 409 to `not_ready` with its text, not `busy`", async () => {
      channel.routes.set('POST /index', () => ({
        status: 409,
        body: { error: 'no agent that can index runs in this Polder' },
      }));
      await start();
      const res = await asAdmin(request(server()).post('/api/setup/index'));
      expect(res.status).toBe(409);
      expect(res.body).toMatchObject({
        code: 'not_ready',
        message: 'no agent that can index runs in this Polder',
      });
    });

    it("prefers run-all's own 409 text, not doubled with the services' reasons", async () => {
      channel.routes.set('POST /index', () => ({
        status: 409,
        body: {
          error: 'no agent could start indexing: filesystem-agent is not running',
          results: [
            {
              service: 'filesystem-agent',
              status: 'not-running',
              error: 'filesystem-agent is not running',
            },
          ],
        },
      }));
      await start();
      const res = await asAdmin(request(server()).post('/api/setup/index'));
      expect(res.status).toBe(409);
      expect(res.body).toMatchObject({
        code: 'not_ready',
        message: 'no agent could start indexing: filesystem-agent is not running',
      });
    });

    it("gives the services' reasons when run-all's 409 has no error text", async () => {
      channel.routes.set('POST /index', () => ({
        status: 409,
        body: {
          results: [
            {
              service: 'filesystem-agent',
              status: 'not-running',
              error: 'filesystem-agent is not running',
            },
          ],
        },
      }));
      await start();
      const res = await asAdmin(request(server()).post('/api/setup/index'));
      expect(res.status).toBe(409);
      expect(res.body).toMatchObject({
        code: 'not_ready',
        message: 'filesystem-agent: filesystem-agent is not running',
      });
    });

    it('maps another status to 502 `channel_error`', async () => {
      channel.routes.set('POST /index', () => ({ status: 500, body: { error: 'KeyError' } }));
      await start();
      const res = await asAdmin(request(server()).post('/api/setup/index'));
      expect(res.status).toBe(502);
      expect(res.body.code).toBe('channel_error');
    });
  });

  describe('GET /api/setup/status', () => {
    it("maps run-all's status to camelCase", async () => {
      channel.routes.set('GET /status', () => ({
        status: 200,
        body: {
          mode: 'setup',
          supervisor: { mode: 'detached' },
          setup: {
            state: 'configs-missing',
            profile: 'cpu-16gb',
            models: 'verified',
            configs: false,
            filesystem_root: { state: 'sample', path: '../../examples/corpus' },
            problem: 'state.json\nis unreadable',
          },
          reload: {
            state: 'idle',
            profile: null,
            error: null,
            started_at: null,
            ended_at: null,
          },
          services: [
            { name: 'api', state: 'running', pid: 4, port: 3000, health: 'ok' },
            { name: 'fusion', state: 'stays down', health: 'down' },
            { state: 'nameless' },
          ],
        },
      }));
      await start();
      const res = await asAdmin(request(server()).get('/api/setup/status'));
      expect(res.status).toBe(200);
      expect(res.headers['cache-control']).toBe('no-store');
      expect(res.body).toEqual({
        channel: { available: true, mode: 'setup' },
        state: 'configs-missing',
        profile: { recorded: true, id: 'cpu-16gb' },
        models: { verified: true },
        configs: { present: false },
        folder: { state: 'sample', path: '../../examples/corpus' },
        reload: { state: 'idle', profile: null, error: null, startedAt: null, endedAt: null },
        services: [
          { name: 'api', state: 'running', health: 'ok' },
          { name: 'fusion', state: 'stays down', health: 'down' },
        ],
        problem: 'state.json is unreadable',
      });
    });

    it('marks values it does not know as unknown or null', async () => {
      channel.routes.set('GET /status', () => ({
        status: 200,
        body: {
          mode: 'maintenance',
          setup: { state: 'half-done', profile: null, models: 'partly', configs: 'yes' },
          reload: { state: 'exploded' },
          services: 'none',
        },
      }));
      await start();
      const res = await asAdmin(request(server()).get('/api/setup/status'));
      expect(res.body).toEqual({
        channel: { available: true, mode: null },
        state: 'unknown',
        profile: { recorded: false, id: null },
        models: { verified: null },
        configs: { present: null },
        folder: { state: null, path: null },
        reload: null,
        services: [],
      });
    });

    it('names the missing models of the recorded profile in running mode (#422)', async () => {
      const many = Array.from({ length: 12 }, (_v, n) => `model-${n}.gguf`);
      channel.routes.set('GET /status', () => ({
        status: 200,
        body: {
          mode: 'running',
          setup: {
            state: 'models-missing',
            profile: 'apple-silicon-32gb',
            models: 'missing',
            missing_models: ['Qwen3.5-9B-Q4_K_M.gguf\n', 7, '', 'x'.repeat(300), ...many],
          },
        },
      }));
      await start();
      const res = await asAdmin(request(server()).get('/api/setup/status'));
      expect(res.body.channel).toEqual({ available: true, mode: 'running' });
      expect(res.body.state).toBe('models-missing');
      expect(res.body.profile).toEqual({ recorded: true, id: 'apple-silicon-32gb' });
      expect(res.body.models).toEqual({
        verified: false,
        missing: ['Qwen3.5-9B-Q4_K_M.gguf', 'x'.repeat(128), ...many.slice(0, 6)],
      });
    });

    it.each([
      ['verified models', { models: 'verified', missing_models: ['a.gguf'] }],
      ['no list', { models: 'missing', missing_models: 'a.gguf' }],
    ])('leaves models.missing out with %s', async (_label, setup) => {
      channel.routes.set('GET /status', () => ({
        status: 200,
        body: { mode: 'running', setup: { profile: 'cpu-16gb', ...setup } },
      }));
      await start();
      const res = await asAdmin(request(server()).get('/api/setup/status'));
      expect(res.body.models).not.toHaveProperty('missing');
    });

    it.each([true, false])('passes on index_started (%s)', async (started) => {
      channel.routes.set('GET /status', () => ({
        status: 200,
        body: { mode: 'running', setup: { profile: 'cpu-16gb', index_started: started } },
      }));
      await start();
      const res = await asAdmin(request(server()).get('/api/setup/status'));
      expect(res.body.indexStarted).toBe(started);
    });

    it.each([true, false])('passes on start_menu_shortcut (%s)', async (offered) => {
      channel.routes.set('GET /status', () => ({
        status: 200,
        body: { mode: 'setup', setup: { profile: null, start_menu_shortcut: offered } },
      }));
      await start();
      const res = await asAdmin(request(server()).get('/api/setup/status'));
      expect(res.body.startMenuShortcut).toBe(offered);
    });

    it('leaves startMenuShortcut out when run-all does not say', async () => {
      channel.routes.set('GET /status', () => ({
        status: 200,
        body: { mode: 'setup', setup: { profile: null, start_menu_shortcut: 'yes' } },
      }));
      await start();
      const res = await asAdmin(request(server()).get('/api/setup/status'));
      expect(res.body).not.toHaveProperty('startMenuShortcut');
    });

    it.each([
      ['absent', { setup: { profile: 'cpu-16gb' } }],
      ['not a boolean', { setup: { profile: 'cpu-16gb', index_started: 'yes' } }],
      ['outside the setup section', { setup: { profile: 'cpu-16gb' }, index_started: false }],
    ])('leaves indexStarted out when run-all does not say (%s)', async (_label, extra) => {
      channel.routes.set('GET /status', () => ({
        status: 200,
        body: { mode: 'running', ...extra },
      }));
      await start();
      const res = await asAdmin(request(server()).get('/api/setup/status'));
      expect(res.status).toBe(200);
      expect(res.body).not.toHaveProperty('indexStarted');
    });

    it('passes on from_env when POLDER_FILESYSTEM_ROOT picks the folder', async () => {
      channel.routes.set('GET /status', () => ({
        status: 200,
        body: {
          mode: 'running',
          setup: {
            filesystem_root: { state: 'sample', path: '/srv/example/docs', from_env: true },
          },
        },
      }));
      await start();
      const res = await asAdmin(request(server()).get('/api/setup/status'));
      expect(res.body.folder).toEqual({
        state: 'sample',
        path: '/srv/example/docs',
        fromEnv: true,
      });
    });

    it.each([
      ['absent', { state: 'sample', path: '/srv/example/docs' }],
      ['false', { state: 'sample', path: '/srv/example/docs', from_env: false }],
      ['not a boolean', { state: 'sample', path: '/srv/example/docs', from_env: 'yes' }],
    ])('leaves fromEnv out when run-all does not say true (%s)', async (_label, root) => {
      channel.routes.set('GET /status', () => ({
        status: 200,
        body: { mode: 'running', setup: { filesystem_root: root } },
      }));
      await start();
      const res = await asAdmin(request(server()).get('/api/setup/status'));
      expect(res.status).toBe(200);
      expect(res.body.folder).toEqual({ state: 'sample', path: '/srv/example/docs' });
      expect(res.body.folder).not.toHaveProperty('fromEnv');
    });

    const empty = {
      channel: { available: false, mode: null },
      state: null,
      profile: { recorded: false, id: null },
      models: { verified: null },
      configs: { present: null },
      folder: { state: null, path: null },
      reload: null,
      services: [],
    };

    it('answers 200 with nulls without a channel', async () => {
      await start({}, { channel: false });
      const res = await asAdmin(request(server()).get('/api/setup/status'));
      expect(res.status).toBe(200);
      expect(res.body).toEqual(empty);
    });

    it('answers 200 with nulls when the channel fails', async () => {
      channel.routes.set('GET /status', () => ({ status: 500, body: { error: 'boom' } }));
      await start();
      const res = await asAdmin(request(server()).get('/api/setup/status'));
      expect(res.status).toBe(200);
      expect(res.body).toEqual(empty);
    });
  });

  describe('rate limit', () => {
    it('lets the wizard poll status and a job more often than the global limit', async () => {
      channel.routes.set('GET /status', () => ({ status: 200, body: { mode: 'setup' } }));
      channel.routes.set('GET /jobs/*', () => ({
        status: 200,
        body: { id: 'j1', kind: 'download-models', state: 'running' },
      }));
      await start({}, { throttle: true });
      for (let i = 0; i < 40; i++) {
        expect((await asAdmin(request(server()).get('/api/setup/status'))).status).toBe(200);
        expect((await asAdmin(request(server()).get('/api/setup/jobs/j1'))).status).toBe(200);
      }
    });

    it('keeps the global limit on a route that starts something', async () => {
      channel.routes.set('POST /index', () => ({ status: 200, body: {} }));
      await start({}, { throttle: true });
      const statuses: number[] = [];
      for (let i = 0; i < 31; i++) {
        statuses.push((await asAdmin(request(server()).post('/api/setup/index'))).status);
      }
      expect(statuses.slice(0, 30).every((status) => status === 200)).toBe(true);
      expect(statuses[30]).toBe(429);
    });
  });
});
