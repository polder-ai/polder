/**
 * The settings routes over HTTP (ADR 0011): the public branding subset, the admin claim and its
 * cookie, and the auth matrix of GET/PUT /api/settings: no cookie, a valid or forged admin
 * cookie, a foreign Host or Origin, the lock, and OIDC mode where only the admin group counts.
 */

import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

import type { INestApplication } from '@nestjs/common';
import { ConfigModule } from '@nestjs/config';
import { Test } from '@nestjs/testing';
import cookieParser from 'cookie-parser';
import type { NextFunction, Request, Response } from 'express';
import request from 'supertest';
import type { DataSource } from 'typeorm';

import { ADMIN_COOKIE, ADMIN_TOKEN, AdminSessionService } from '../admin/admin-session.service';
import type { AdminToken } from '../admin/admin-token';
import { PersistenceModule } from '../persistence/persistence.module';
import { createInMemoryDataSource } from '../persistence/test-utils';
import { createWebAppHandler } from '../web-app/web-app';
import { makeClaimCode } from '../admin/admin.test-utils';

import { SettingsModule } from './settings.module';
import { SettingsService } from './settings.service';
import { testConfig } from './settings.test-utils';

const TOKEN: AdminToken = { value: 'k'.repeat(43), source: 'file', path: null };
const HOST = '127.0.0.1:3000';
const WEB = 'http://127.0.0.1:4200';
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

describe('settings HTTP API', () => {
  let app: INestApplication | undefined;
  let ds: DataSource | undefined;

  /** A built web app in a temp dir: what `api.webRoot` points at when the gateway serves it. */
  let webRoot: string | undefined;

  /**
   * Starts the gateway's settings routes. By default in dev mode: no web build is served and
   * the dev server's origin (WEB) is in api.corsOrigins; `raw.api` overrides that.
   */
  async function start(raw: Record<string, unknown> = {}): Promise<INestApplication> {
    const api = {
      corsOrigins: [WEB],
      webRoot: join(tmpdir(), 'polder-no-such-webroot'),
      ...((raw['api'] as Record<string, unknown> | undefined) ?? {}),
    };
    const config = testConfig({ ...raw, api });
    ds = await createInMemoryDataSource();
    const moduleRef = await Test.createTestingModule({
      imports: [
        ConfigModule.forRoot({ isGlobal: true, ignoreEnvFile: true, load: [() => config] }),
        PersistenceModule.forTesting(ds),
        SettingsModule,
      ],
    })
      .overrideProvider(ADMIN_TOKEN)
      .useValue(config.identity.keycloak?.enabled ? null : TOKEN)
      .compile();
    app = moduleRef.createNestApplication({ logger: false });
    // As main.ts: X-Forwarded-Proto from a loopback peer (supertest) sets req.secure.
    (app as unknown as { set(key: string, value: string): void }).set('trust proxy', 'loopback');
    app.use(cookieParser());
    app.use(fakeSession);
    // As AppModule does with WebAppMiddleware: the built app in front of the gateway's routes.
    if (webRoot) app.use(createWebAppHandler(webRoot));
    await app.init();
    return app;
  }

  afterEach(async () => {
    await app?.close();
    if (ds?.isInitialized) await ds.destroy();
    app = undefined;
    ds = undefined;
    if (webRoot) rmSync(webRoot, { recursive: true, force: true });
    webRoot = undefined;
  });

  const server = (): Parameters<typeof request>[0] =>
    (app as INestApplication).getHttpServer() as Parameters<typeof request>[0];

  /** A fresh claim code, as tools/admin-url.py prints it. */
  const code = (): string => makeClaimCode(TOKEN.value);

  /** A valid admin cookie, as the claim would set it. */
  const adminCookie = (): string =>
    `${ADMIN_COOKIE}=${(app as INestApplication).get(AdminSessionService).issue()}`;

  describe('GET /api/branding', () => {
    it('is public and holds the public fields only', async () => {
      await start({ assistant: { name: 'Fien', gender: 'male' }, language: 'nl' });
      const res = await request(server()).get('/api/branding').set('Host', HOST);
      expect(res.status).toBe(200);
      expect(res.body).toEqual({
        productName: 'Polder AI',
        colors: {
          light: { accent: '#2a7354', secondary: '#7a5810' },
          dark: { accent: '#9ad3a9', secondary: '#e3c26b' },
        },
        assistantName: 'Fien',
        mascot: true,
      });
    });

    it('says when the mascot is off in polder.yaml', async () => {
      await start({ branding: { mascot: false } });
      const res = await request(server()).get('/api/branding').set('Host', HOST);
      expect(res.body.mascot).toBe(false);
    });
  });

  describe('GET /admin/claim', () => {
    it('sets the admin cookie (HttpOnly, SameSite=Strict, no Secure on http) and redirects to the dev server without a built app', async () => {
      await start();
      const res = await request(server()).get(`/admin/claim?code=${code()}`).set('Host', HOST);
      expect(res.status).toBe(303);
      expect(res.headers['location']).toBe(`${WEB}/`);
      expect(res.headers['cache-control']).toBe('no-store');
      expect(res.headers['referrer-policy']).toBe('no-referrer');
      const cookies = ([] as string[]).concat(res.headers['set-cookie'] ?? []);
      const admin = cookies.find((c) => c.startsWith(`${ADMIN_COOKIE}=`));
      expect(admin).toBeDefined();
      expect(admin).toMatch(/; HttpOnly/);
      expect(admin).toMatch(/; SameSite=Strict/);
      expect(admin).toMatch(/; Path=\//);
      expect(admin).toMatch(/; Max-Age=43200/);
      expect(admin).not.toMatch(/; Secure/);
      expect(admin).not.toContain(TOKEN.value);

      // The cookie it set opens the admin routes.
      const value = admin!.split(';')[0]!;
      const settings = await request(server())
        .get('/api/settings')
        .set('Host', HOST)
        .set('Cookie', value);
      expect(settings.status).toBe(200);
    });

    it('redirects to / on its own origin when the gateway serves the web app', async () => {
      webRoot = mkdtempSync(join(tmpdir(), 'polder-webroot-'));
      writeFileSync(join(webRoot, 'index.html'), '<!doctype html><title>app</title>');
      await start({ api: { webRoot } });

      // A browser navigation (Accept: text/html) must reach the claim, not the SPA fallback.
      const res = await request(server())
        .get(`/admin/claim?code=${code()}`)
        .set('Host', HOST)
        .set('Accept', 'text/html');
      expect(res.status).toBe(303);
      expect(res.headers['location']).toBe('/');
      const cookie = ([] as string[])
        .concat(res.headers['set-cookie'] ?? [])
        .find((c) => c.startsWith(`${ADMIN_COOKIE}=`));
      expect(cookie).toBeDefined();

      // The app's Settings page saves from the same origin.
      const put = await request(server())
        .put('/api/settings')
        .set('Host', HOST)
        .set('Origin', `http://${HOST}`)
        .set('Cookie', cookie!.split(';')[0]!)
        .send({ language: 'nl' });
      expect(put.status).toBe(200);

      // The dev server's origin no longer counts while the gateway serves the app.
      const fromDevServer = await request(server())
        .put('/api/settings')
        .set('Host', HOST)
        .set('Origin', WEB)
        .set('Cookie', cookie!.split(';')[0]!)
        .send({ language: 'en' });
      expect(fromDevServer.status).toBe(403);
      expect(fromDevServer.body.code).toBe('untrusted_request');

      // A deep link of the app still gets the app.
      const page = await request(server()).get('/admin/settings').set('Accept', 'text/html');
      expect(page.status).toBe(200);
      expect(page.text).toContain('<title>app</title>');
    });

    it('marks the cookie Secure on HTTPS', async () => {
      await start();
      const res = await request(server())
        .get(`/admin/claim?code=${code()}`)
        .set('Host', HOST)
        .set('X-Forwarded-Proto', 'https');
      expect(res.status).toBe(303);
      expect(res.headers['location']).toBe('https://127.0.0.1:4200/');
      const cookies = ([] as string[]).concat(res.headers['set-cookie'] ?? []);
      expect(cookies.find((c) => c.startsWith(`${ADMIN_COOKIE}=`))).toMatch(/; Secure/);
    });

    it.each([
      ['a code of another token', () => `?code=${makeClaimCode('x'.repeat(43))}`, 'Invalid'],
      ['the raw token', () => `?code=${TOKEN.value}`, 'Invalid'],
      ['no code', () => '', 'Invalid'],
      [
        'an expired code',
        () => `?code=${makeClaimCode(TOKEN.value, Date.now() - 301_000)}`,
        'expired',
      ],
    ])('refuses %s with 403 and no cookie', async (_label, query, why) => {
      await start();
      const res = await request(server()).get(`/admin/claim${query()}`).set('Host', HOST);
      expect(res.status).toBe(403);
      expect(res.body.code).toBe('admin_required');
      expect(res.body.message).toContain(why);
      const cookies = ([] as string[]).concat(res.headers['set-cookie'] ?? []);
      expect(cookies.some((c) => c.startsWith(`${ADMIN_COOKIE}=`))).toBe(false);
    });

    it('accepts a code once: the second use is refused', async () => {
      await start();
      const link = `/admin/claim?code=${code()}`;
      expect((await request(server()).get(link).set('Host', HOST)).status).toBe(303);
      const again = await request(server()).get(link).set('Host', HOST);
      expect(again.status).toBe(403);
      expect(again.body.message).toContain('already used');
    });

    it('refuses a foreign Host even with a good code (DNS rebinding)', async () => {
      await start();
      const res = await request(server())
        .get(`/admin/claim?code=${code()}`)
        .set('Host', 'evil.example.test:3000');
      expect(res.status).toBe(403);
      expect(res.body.code).toBe('untrusted_request');
    });

    it('does not exist in OIDC mode', async () => {
      await start(OIDC);
      const res = await request(server()).get(`/admin/claim?code=${code()}`).set('Host', HOST);
      expect(res.status).toBe(404);
    });
  });

  describe('POST /admin/logout', () => {
    it('ends every admin session and clears the cookie', async () => {
      await start();
      const cookie = adminCookie();
      const out = await request(server())
        .post('/admin/logout')
        .set('Host', HOST)
        .set('Origin', `http://${HOST}`)
        .set('Cookie', cookie);
      expect(out.status).toBe(204);
      const cleared = ([] as string[])
        .concat(out.headers['set-cookie'] ?? [])
        .find((c) => c.startsWith(`${ADMIN_COOKIE}=;`));
      expect(cleared).toMatch(/Expires=Thu, 01 Jan 1970/);
      // The old cookie is dead on the server too, not only in this browser.
      const after = await request(server())
        .get('/api/settings')
        .set('Host', HOST)
        .set('Cookie', cookie);
      expect(after.status).toBe(403);
    });

    it('refuses a cross-site sign-out', async () => {
      await start();
      const res = await request(server())
        .post('/admin/logout')
        .set('Host', HOST)
        .set('Origin', 'https://evil.example.test')
        .set('Cookie', adminCookie());
      expect(res.status).toBe(403);
    });
  });

  describe('GET/PUT /api/settings in single-user mode', () => {
    it('refuses a request without the admin cookie (403 admin_required)', async () => {
      await start();
      for (const res of [
        await request(server()).get('/api/settings').set('Host', HOST),
        await request(server()).put('/api/settings').set('Host', HOST).send({ language: 'nl' }),
      ]) {
        expect(res.status).toBe(403);
        expect(res.body.code).toBe('admin_required');
      }
    });

    it('refuses a forged admin cookie', async () => {
      await start();
      const res = await request(server())
        .get('/api/settings')
        .set('Host', HOST)
        .set('Cookie', `${ADMIN_COOKIE}=v2.0.${Math.floor(Date.now() / 1000)}.n.forged`);
      expect(res.status).toBe(403);
    });

    it('lets the admin read and change settings, effective at once', async () => {
      await start();
      const get = await request(server())
        .get('/api/settings')
        .set('Host', HOST)
        .set('Cookie', adminCookie());
      expect(get.status).toBe(200);
      expect(get.headers['cache-control']).toBe('no-store');
      expect(get.body).toMatchObject({ locked: false, overridden: [] });

      const put = await request(server())
        .put('/api/settings')
        .set('Host', HOST)
        .set('Origin', WEB)
        .set('Cookie', adminCookie())
        .send({ 'branding.productName': 'Acme Docs', 'assistant.name': 'Fien' });
      expect(put.status).toBe(200);
      expect(put.body.overridden).toEqual(['branding.productName', 'assistant.name']);
      expect((app as INestApplication).get(SettingsService).effective().assistant.name).toBe(
        'Fien',
      );

      const branding = await request(server()).get('/api/branding').set('Host', HOST);
      expect(branding.body).toMatchObject({ productName: 'Acme Docs', assistantName: 'Fien' });
    });

    it('accepts the gateway’s own Origin', async () => {
      await start();
      const res = await request(server())
        .put('/api/settings')
        .set('Host', HOST)
        .set('Origin', `http://${HOST}`)
        .set('Cookie', adminCookie())
        .send({ language: 'nl' });
      expect(res.status).toBe(200);
    });

    it.each([
      ['a foreign Host', { Host: 'evil.example.test:3000' }],
      ['a loopback Host on another port', { Host: '127.0.0.1:8080' }],
      ['a foreign Origin', { Host: HOST, Origin: 'https://evil.example.test' }],
      ['Origin null', { Host: HOST, Origin: 'null' }],
    ])('refuses %s with 403 untrusted_request, even for the admin', async (_label, headers) => {
      await start();
      const res = await request(server())
        .put('/api/settings')
        .set(headers)
        .set('Cookie', adminCookie())
        .send({ language: 'nl' });
      expect(res.status).toBe(403);
      expect(res.body.code).toBe('untrusted_request');
      expect((app as INestApplication).get(SettingsService).effective().language).toBe('en');
    });

    it('refuses a body that is not JSON with 415', async () => {
      await start();
      for (const type of ['text/plain', 'application/x-www-form-urlencoded']) {
        const res = await request(server())
          .put('/api/settings')
          .set('Host', HOST)
          .set('Cookie', adminCookie())
          .set('Content-Type', type)
          .send('language=nl');
        expect(res.status).toBe(415);
      }
      expect((app as INestApplication).get(SettingsService).effective().language).toBe('en');
    });

    it('records the single-user admin as local-admin in the audit, not the client id', async () => {
      await start();
      await request(server())
        .put('/api/settings')
        .set('Host', HOST)
        .set('Cookie', adminCookie())
        .set('X-User-Id', '11111111-1111-4111-8111-111111111111')
        .send({ language: 'nl' });
      const rows: { actor_sub: string; actor_name: string }[] = await (ds as DataSource).query(
        `SELECT "actor_sub", "actor_name" FROM "access_audit_log" WHERE "target_type" = 'settings'`,
      );
      expect(rows).toEqual([{ actor_sub: 'local-admin', actor_name: 'local-admin' }]);
    });

    it('answers 400 with field errors for invalid values', async () => {
      await start();
      const res = await request(server())
        .put('/api/settings')
        .set('Host', HOST)
        .set('Cookie', adminCookie())
        .send({ 'branding.colors.dark.accent': 'red', language: 'de' });
      expect(res.status).toBe(400);
      expect(res.body.code).toBe('invalid');
      expect(Object.keys(res.body.fieldErrors).sort()).toEqual([
        'branding.colors.dark.accent',
        'language',
      ]);
    });

    it('refuses a product name with {{ or }} and says why (#268)', async () => {
      await start();
      const res = await request(server())
        .put('/api/settings')
        .set('Host', HOST)
        .set('Cookie', adminCookie())
        .send({ 'branding.productName': 'My {{ product }} app' });
      expect(res.status).toBe(400);
      expect(res.body.code).toBe('invalid');
      expect(res.body.fieldErrors['branding.productName']).toContain('{{ or }}');
    });

    it('answers 400 with a field error for a color below the WCAG AA contrast', async () => {
      await start();
      const res = await request(server())
        .put('/api/settings')
        .set('Host', HOST)
        .set('Cookie', adminCookie())
        .send({ 'branding.colors.light.secondary': '#ffcc00' });
      expect(res.status).toBe(400);
      expect(res.body.code).toBe('invalid');
      expect(Object.keys(res.body.fieldErrors)).toEqual(['branding.colors.light.secondary']);
      expect(res.body.fieldErrors['branding.colors.light.secondary']).toContain('(needs 4.5:1)');
      const branding = await request(server()).get('/api/branding').set('Host', HOST);
      expect(branding.body.colors.light.secondary).toBe('#7a5810');
    });

    it('answers 409 locked when settings.locked is true, and GET says locked', async () => {
      await start({ settings: { locked: true } });
      const put = await request(server())
        .put('/api/settings')
        .set('Host', HOST)
        .set('Cookie', adminCookie())
        .send({ language: 'nl' });
      expect(put.status).toBe(409);
      expect(put.body.code).toBe('locked');
      const get = await request(server())
        .get('/api/settings')
        .set('Host', HOST)
        .set('Cookie', adminCookie());
      expect(get.body.locked).toBe(true);
    });
  });

  describe('GET/PUT /api/settings in OIDC mode', () => {
    it('ignores the admin cookie: only the admin group counts', async () => {
      await start(OIDC);
      // A cookie minted under some token; OIDC mode has none and never accepts one.
      const cookie = `${ADMIN_COOKIE}=v2.0.${Math.floor(Date.now() / 1000)}.n.mac`;
      const outsider = await request(server())
        .get('/api/settings')
        .set('Host', HOST)
        .set('x-test-groups', 'Polder_Users')
        .set('Cookie', cookie);
      expect(outsider.status).toBe(403);
      expect(outsider.body.code).toBe('group_required');

      const admin = await request(server())
        .put('/api/settings')
        .set('Host', HOST)
        .set('x-test-groups', 'Polder_Users,Polder_Admins')
        .send({ language: 'nl' });
      expect(admin.status).toBe(200);
      expect(admin.body.settings.language).toBe('nl');
    });
  });
});
