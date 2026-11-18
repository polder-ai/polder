/**
 * The logo routes over HTTP (ADR 0012): who may upload (admin only, trusted Host and Origin),
 * what the body must be (multipart, exactly the variant fields, real PNGs of the right size),
 * the lock, the atomic replace (the old set is deleted, only the new one is served), the
 * reset, the public assets with their headers (served from memory, rate limited per IP), the
 * body checks before multer (411, 413), and the generated web manifest. Every file is a
 * synthetic PNG built in the test; the asset folder is a temporary directory.
 */

import {
  existsSync,
  mkdirSync,
  mkdtempSync,
  readdirSync,
  rmSync,
  statSync,
  writeFileSync,
} from 'node:fs';
import { request as httpRequest, type Server } from 'node:http';
import type { AddressInfo } from 'node:net';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

import type { ExecutionContext, INestApplication } from '@nestjs/common';
import { APP_GUARD } from '@nestjs/core';
import { ThrottlerModule } from '@nestjs/throttler';
import { ConfigModule } from '@nestjs/config';
import { Test } from '@nestjs/testing';
import { LOGO_VARIANTS, type LogoVariant } from '@polder-ai/shared-types';
import cookieParser from 'cookie-parser';
import type { NextFunction, Request, Response } from 'express';
import request from 'supertest';
import type { DataSource } from 'typeorm';

import { ADMIN_COOKIE, ADMIN_TOKEN, AdminSessionService } from '../admin/admin-session.service';
import type { AdminToken } from '../admin/admin-token';
import { UserThrottlerGuard } from '../common/user-throttler.guard';
import { AppSettingEntity } from '../persistence/entities/app-setting.entity';
import { PersistenceModule } from '../persistence/persistence.module';
import { createInMemoryDataSource } from '../persistence/test-utils';

import {
  ASSET_HEADERS,
  ASSET_RATE_LIMIT,
  LOGO_UPLOAD_MAX_BYTES,
  LogoUploadGuard,
} from './logo.controller';
import { BRANDING_DIR, LogoService } from './logo.service';
import { chunk, logoSet, png } from './png.test-utils';
import { SettingsModule } from './settings.module';
import { LOGO_SETTING_KEY, SettingsService } from './settings.service';
import { TEST_ACTOR, testConfig } from './settings.test-utils';

const TOKEN: AdminToken = { value: 'k'.repeat(43), source: 'file', path: null };
const HOST = '127.0.0.1:3000';
const ORIGIN = `http://${HOST}`;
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

/**
 * The `node:fs/promises` module object LogoService calls into (a namespace import would be a
 * copy with read-only getters, which jest cannot spy on).
 */
function fsPromises(): typeof import('node:fs/promises') {
  return jest.requireActual<typeof import('node:fs/promises')>('node:fs/promises');
}

describe('logo HTTP API', () => {
  let app: INestApplication | undefined;
  let ds: DataSource | undefined;
  let dir: string;

  beforeEach(() => {
    dir = join(mkdtempSync(join(tmpdir(), 'polder-logo-')), 'Zoë data', 'branding');
  });

  /**
   * Starts the settings module. `throttle`: with the global rate limit as AppModule sets it up
   * (here 30 per minute) and its UserThrottlerGuard.
   */
  async function start(
    raw: Record<string, unknown> = {},
    ready?: () => Promise<void>,
    throttle = false,
  ) {
    const api = { webRoot: join(tmpdir(), 'polder-no-such-webroot') };
    const config = testConfig({ ...raw, api });
    ds = await createInMemoryDataSource();
    await ready?.();
    const moduleRef = await Test.createTestingModule({
      imports: [
        ConfigModule.forRoot({ isGlobal: true, ignoreEnvFile: true, load: [() => config] }),
        PersistenceModule.forTesting(ds),
        SettingsModule,
        ...(throttle ? [ThrottlerModule.forRoot([{ ttl: 60_000, limit: 30 }])] : []),
      ],
      providers: throttle ? [{ provide: APP_GUARD, useClass: UserThrottlerGuard }] : [],
    })
      .overrideProvider(ADMIN_TOKEN)
      .useValue(config.identity.keycloak?.enabled ? null : TOKEN)
      .overrideProvider(BRANDING_DIR)
      .useValue(dir)
      .compile();
    app = moduleRef.createNestApplication({ logger: false });
    // As main.ts: X-Forwarded-For from a loopback peer (supertest) sets req.ip.
    (app as unknown as { set(key: string, value: string): void }).set('trust proxy', 'loopback');
    app.use(cookieParser());
    app.use(fakeSession);
    // As IdentityMiddleware: a user id the client chose.
    app.use((req: Request & { userId?: string }, _res: Response, next: NextFunction) => {
      const id = req.header('x-test-user-id');
      if (id !== undefined) req.userId = id;
      next();
    });
    await app.init();
    return app;
  }

  afterEach(async () => {
    await app?.close();
    if (ds?.isInitialized) await ds.destroy();
    app = undefined;
    ds = undefined;
    rmSync(join(dir, '..', '..'), { recursive: true, force: true });
  });

  const server = (): Parameters<typeof request>[0] =>
    (app as INestApplication).getHttpServer() as Parameters<typeof request>[0];
  const adminCookie = (): string =>
    `${ADMIN_COOKIE}=${(app as INestApplication).get(AdminSessionService).issue()}`;
  const settings = (): SettingsService => (app as INestApplication).get(SettingsService);

  /** A POST of `files` as the admin, from the gateway's own origin unless `headers` say else. */
  function upload(
    files: Map<string, Buffer> = logoSet(),
    headers: Record<string, string> = {},
    cookie: string | null = adminCookie(),
  ): request.Test {
    let req = request(server()).post('/api/settings/logo').set('Host', HOST).set('Origin', ORIGIN);
    if (cookie !== null) req = req.set('Cookie', cookie);
    req = req.set(headers);
    for (const [field, buf] of files) {
      req = req.attach(field, buf, { filename: `${field}.png`, contentType: 'image/png' });
    }
    return req;
  }

  /** The asset-set folders on disk. */
  const sets = (): string[] => (existsSync(dir) ? readdirSync(dir).sort() : []);

  describe('POST /api/settings/logo', () => {
    it('stores the set under a new id, serves it, and puts the id in the branding', async () => {
      await start();
      const files = logoSet();
      const res = await upload(files);
      expect(res.status).toBe(201);
      expect(res.headers['cache-control']).toBe('no-store');
      const id: string = res.body.logoId;
      expect(id).toMatch(/^[0-9a-f]{32}$/);
      expect(sets()).toEqual([id]);
      expect(readdirSync(join(dir, id)).sort()).toEqual(
        LOGO_VARIANTS.map((v) => `${v}.png`).sort(),
      );

      const branding = await request(server()).get('/api/branding').set('Host', HOST);
      expect(branding.body.logoId).toBe(id);

      for (const variant of LOGO_VARIANTS) {
        const asset = await request(server())
          .get(`/api/branding/assets/${id}/${variant}.png`)
          .buffer(true)
          .parse((r, cb) => {
            const parts: Buffer[] = [];
            r.on('data', (c: Buffer) => parts.push(c));
            r.on('end', () => cb(null, Buffer.concat(parts)));
          });
        expect(asset.status).toBe(200);
        expect(asset.headers['content-type']).toBe('image/png');
        for (const [name, value] of Object.entries(ASSET_HEADERS)) {
          expect(asset.headers[name.toLowerCase()]).toBe(value);
        }
        expect((asset.body as Buffer).equals(files.get(variant) as Buffer)).toBe(true);
      }
    });

    it('writes an audit row naming the logo key, not the files', async () => {
      await start();
      const res = await upload();
      const rows: { target_label: string; before_json: string; after_json: string }[] = await (
        ds as DataSource
      ).query(
        `SELECT "target_label", "before_json", "after_json" FROM "access_audit_log" WHERE "target_type" = 'settings'`,
      );
      expect(rows).toEqual([
        {
          target_label: LOGO_SETTING_KEY,
          before_json: JSON.stringify({ [LOGO_SETTING_KEY]: null }),
          after_json: JSON.stringify({ [LOGO_SETTING_KEY]: res.body.logoId }),
        },
      ]);
    });

    it('replaces the set atomically: the old one is deleted and no longer served', async () => {
      await start();
      const first: string = (await upload()).body.logoId;
      const second: string = (await upload()).body.logoId;
      expect(second).not.toBe(first);
      expect(sets()).toEqual([second]);
      const old = await request(server()).get(`/api/branding/assets/${first}/icon-192.png`);
      expect(old.status).toBe(404);
      const now = await request(server()).get(`/api/branding/assets/${second}/icon-192.png`);
      expect(now.status).toBe(200);
      expect(settings().logoId()).toBe(second);
    });

    it('keeps the current set when a new upload is refused', async () => {
      await start();
      const id: string = (await upload()).body.logoId;
      const files = logoSet();
      files.set('icon-512', png(511, 511));
      const res = await upload(files);
      expect(res.status).toBe(400);
      expect(sets()).toEqual([id]);
      expect(settings().logoId()).toBe(id);
    });

    it('refuses the whole set with 400 invalid_logo, naming each bad or missing variant', async () => {
      await start();
      const files = logoSet();
      files.delete('favicon-16');
      files.set('favicon-32', Buffer.concat([png(32, 32), Buffer.from('<html></html>')]));
      files.set('logo', Buffer.from([0xff, 0xd8, 0xff, 0xe0, 0, 0x10]));
      files.set('icon-192', png(192, 192, { after: [chunk('tEXt', Buffer.from('a\0<b>'))] }));
      const res = await upload(files);
      expect(res.status).toBe(400);
      expect(res.body.code).toBe('invalid_logo');
      expect(Object.keys(res.body.fieldErrors).sort()).toEqual(
        ['favicon-16', 'favicon-32', 'icon-192', 'logo'].sort(),
      );
      expect(res.body.fieldErrors['favicon-16']).toBe('is missing');
      expect(sets()).toEqual([]);
      expect(settings().logoId()).toBeNull();
    });

    it('refuses a field outside the variant list, and a text field', async () => {
      await start();
      const extra = new Map<string, Buffer>(logoSet());
      extra.set('script', png(16, 16));
      expect((await upload(extra)).status).toBe(400);
      const withField = upload().field('name', 'x');
      expect((await withField).status).toBe(400);
      expect(sets()).toEqual([]);
    });

    it('refuses a variant sent twice', async () => {
      await start();
      const res = await upload().attach('favicon-16', png(16, 16), {
        filename: 'x.png',
        contentType: 'image/png',
      });
      expect(res.status).toBe(400);
      expect(sets()).toEqual([]);
    });

    it('refuses a file above the per-file cap with 413', async () => {
      await start();
      const files = logoSet();
      files.set('logo', Buffer.alloc(5 * 1024 * 1024, 1));
      const res = await upload(files);
      expect(res.status).toBe(413);
      expect(sets()).toEqual([]);
    });

    it.each([
      ['JSON', 'application/json', '{"logo":"x"}'],
      ['text', 'text/plain', 'logo=x'],
      ['form', 'application/x-www-form-urlencoded', 'logo=x'],
    ])('refuses a %s body with 415', async (_label, type, body) => {
      await start();
      const res = await request(server())
        .post('/api/settings/logo')
        .set('Host', HOST)
        .set('Cookie', adminCookie())
        .set('Content-Type', type)
        .send(body);
      expect(res.status).toBe(415);
    });

    it('refuses an upload without the admin cookie (403 admin_required)', async () => {
      await start();
      const res = await upload(logoSet(), {}, null);
      expect(res.status).toBe(403);
      expect(res.body.code).toBe('admin_required');
      expect(sets()).toEqual([]);
    });

    it('refuses a forged admin cookie', async () => {
      await start();
      const forged = `${ADMIN_COOKIE}=v2.0.${Math.floor(Date.now() / 1000)}.n.forged`;
      expect((await upload(logoSet(), {}, forged)).status).toBe(403);
    });

    it.each([
      ['a foreign Host', { Host: 'evil.example.test:3000' }],
      ['a foreign Origin', { Origin: 'https://evil.example.test' }],
      ['Origin null', { Origin: 'null' }],
    ])('refuses %s with 403 untrusted_request, even for the admin', async (_label, headers) => {
      await start();
      const res = await upload(logoSet(), headers);
      expect(res.status).toBe(403);
      expect(res.body.code).toBe('untrusted_request');
      expect(sets()).toEqual([]);
    });

    it('answers 409 locked when settings.locked is true', async () => {
      await start({ settings: { locked: true } });
      const res = await upload();
      expect(res.status).toBe(409);
      expect(res.body.code).toBe('locked');
      expect(sets()).toEqual([]);
    });

    it('in OIDC mode takes the admin group only', async () => {
      await start(OIDC);
      const user = await upload(logoSet(), { 'x-test-groups': 'Polder_Users' }, null);
      expect(user.status).toBe(403);
      expect(user.body.code).toBe('group_required');
      const admin = await upload(
        logoSet(),
        { 'x-test-groups': 'Polder_Users,Polder_Admins' },
        null,
      );
      expect(admin.status).toBe(201);
    });

    if (process.platform !== 'win32') {
      it('creates the folders and files owner-only', async () => {
        await start();
        const id: string = (await upload()).body.logoId;
        expect(statSync(dir).mode & 0o777).toBe(0o700);
        expect(statSync(join(dir, id)).mode & 0o777).toBe(0o700);
        expect(statSync(join(dir, id, 'logo.png')).mode & 0o777).toBe(0o600);
      });
    }
  });

  describe('DELETE /api/settings/logo', () => {
    it('goes back to the default logo and deletes the set', async () => {
      await start();
      const id: string = (await upload()).body.logoId;
      const res = await request(server())
        .delete('/api/settings/logo')
        .set('Host', HOST)
        .set('Origin', ORIGIN)
        .set('Cookie', adminCookie());
      expect(res.status).toBe(200);
      expect(res.body.logoId).toBeUndefined();
      expect(sets()).toEqual([]);
      const branding = await request(server()).get('/api/branding').set('Host', HOST);
      expect(branding.body.logoId).toBeUndefined();
      expect((await request(server()).get(`/api/branding/assets/${id}/logo.png`)).status).toBe(404);
      const rows = await (ds as DataSource).getRepository(AppSettingEntity).find();
      expect(rows.map((r) => r.key)).not.toContain(LOGO_SETTING_KEY);
    });

    it('is a no-op without an uploaded logo', async () => {
      await start();
      const res = await request(server())
        .delete('/api/settings/logo')
        .set('Host', HOST)
        .set('Cookie', adminCookie());
      expect(res.status).toBe(200);
      const audit: unknown[] = await (ds as DataSource).query(
        `SELECT 1 FROM "access_audit_log" WHERE "target_type" = 'settings'`,
      );
      expect(audit).toEqual([]);
    });

    it('needs the admin, a trusted Origin, and unlocked settings', async () => {
      await start();
      const anonymous = await request(server()).delete('/api/settings/logo').set('Host', HOST);
      expect(anonymous.status).toBe(403);
      const crossSite = await request(server())
        .delete('/api/settings/logo')
        .set('Host', HOST)
        .set('Origin', 'https://evil.example.test')
        .set('Cookie', adminCookie());
      expect(crossSite.status).toBe(403);
      expect(crossSite.body.code).toBe('untrusted_request');
    });

    it('answers 409 locked when settings.locked is true', async () => {
      await start({ settings: { locked: true } });
      const res = await request(server())
        .delete('/api/settings/logo')
        .set('Host', HOST)
        .set('Cookie', adminCookie());
      expect(res.status).toBe(409);
    });
  });

  describe('GET /api/branding/assets/:id/:variant.png', () => {
    it.each([
      ['an unknown variant', (id: string) => `/api/branding/assets/${id}/icon-1024.png`],
      ['a variant without .png', (id: string) => `/api/branding/assets/${id}/logo`],
      ['another extension', (id: string) => `/api/branding/assets/${id}/logo.svg`],
      ['an id in upper case', (id: string) => `/api/branding/assets/${id.toUpperCase()}/logo.png`],
      [
        'a well-formed id that is not current',
        () => `/api/branding/assets/${'a'.repeat(32)}/logo.png`,
      ],
      ['a path climbing out', () => '/api/branding/assets/..%2F..%2Fadmin-token/logo.png'],
    ])('answers 404 for %s', async (_label, path) => {
      await start();
      const id: string = (await upload()).body.logoId;
      const res = await request(server()).get(path(id));
      expect(res.status).toBe(404);
    });

    it('answers 404 while no logo is uploaded', async () => {
      await start();
      const res = await request(server()).get(`/api/branding/assets/${'0'.repeat(32)}/logo.png`);
      expect(res.status).toBe(404);
    });
  });

  describe('GET /api/branding/manifest.webmanifest', () => {
    it('names the product, the colors and the default icons', async () => {
      await start({ branding: { productName: 'Acme Docs' } });
      const res = await request(server()).get('/api/branding/manifest.webmanifest');
      expect(res.status).toBe(200);
      expect(res.headers['content-type']).toMatch(/^application\/manifest\+json/);
      expect(res.headers['cache-control']).toBe('no-cache');
      const manifest = JSON.parse(res.text);
      expect(manifest).toMatchObject({
        name: 'Acme Docs',
        short_name: 'Acme Docs',
        start_url: '/',
        display: 'standalone',
        theme_color: '#2a7354',
        background_color: '#fafbf8',
      });
      expect(manifest.icons.map((i: { src: string }) => i.src)).toEqual([
        '/favicon.svg',
        '/apple-touch-icon.png',
      ]);
    });

    it('lists the uploaded icons, with the maskable one', async () => {
      await start();
      const id: string = (await upload()).body.logoId;
      const res = await request(server()).get('/api/branding/manifest.webmanifest');
      const icons = JSON.parse(res.text).icons as { src: string; purpose: string }[];
      expect(icons).toEqual([
        expect.objectContaining({ src: `/api/branding/assets/${id}/icon-192.png`, purpose: 'any' }),
        expect.objectContaining({ src: `/api/branding/assets/${id}/icon-512.png`, purpose: 'any' }),
        expect.objectContaining({
          src: `/api/branding/assets/${id}/icon-maskable-512.png`,
          purpose: 'maskable',
        }),
      ]);
    });
  });

  describe('at boot', () => {
    const stored = 'b'.repeat(32);

    async function storeRow(value: unknown = stored): Promise<void> {
      await (ds as DataSource).getRepository(AppSettingEntity).save({
        key: LOGO_SETTING_KEY,
        value: JSON.stringify(value),
        updatedAt: 0,
        updatedBy: TEST_ACTOR.sub,
      });
    }

    function writeSet(id: string, variants: readonly LogoVariant[] = LOGO_VARIANTS): void {
      mkdirSync(join(dir, id), { recursive: true });
      const files = logoSet();
      for (const v of variants) writeFileSync(join(dir, id, `${v}.png`), files.get(v) as Buffer);
    }

    it('serves a complete stored set and removes leftovers of other uploads', async () => {
      writeSet(stored);
      writeSet('c'.repeat(32));
      mkdirSync(join(dir, `.tmp-${'d'.repeat(32)}`), { recursive: true });
      writeFileSync(join(dir, 'README.txt'), 'not ours');
      await start({}, storeRow);
      expect(settings().logoId()).toBe(stored);
      expect(sets()).toEqual(['README.txt', stored]);
      const res = await request(server()).get(`/api/branding/assets/${stored}/favicon-16.png`);
      expect(res.status).toBe(200);
    });

    it('forgets a stored id whose set is incomplete: the default logo shows', async () => {
      writeSet(stored, ['logo', 'favicon-16']);
      await start({}, storeRow);
      expect(settings().logoId()).toBeNull();
      const branding = await request(server()).get('/api/branding').set('Host', HOST);
      expect(branding.body.logoId).toBeUndefined();
      expect(sets()).toEqual([]);
    });

    it.each([['../admin-token'], [stored.toUpperCase()], [42]])(
      'ignores a stored row that is not an asset id (%j), and keeps its set off the web',
      async (value) => {
        writeSet(stored);
        await start({}, () => storeRow(value));
        expect(settings().logoId()).toBeNull();
        expect(settings().snapshot().logoId).toBeUndefined();
        expect(sets()).toEqual([]);
      },
    );
  });

  describe('LogoUploadGuard: the body checks before multer reads a byte', () => {
    /** A raw POST, so the test decides Content-Length and Transfer-Encoding itself. */
    async function rawPost(
      headers: Record<string, string>,
      body?: string,
    ): Promise<{ status: number; text: string }> {
      const http = (app as INestApplication).getHttpServer() as Server;
      if (!http.listening) await new Promise<void>((r) => http.listen(0, '127.0.0.1', () => r()));
      const { port } = http.address() as AddressInfo;
      return new Promise((resolve, reject) => {
        const req = httpRequest(
          {
            host: '127.0.0.1',
            port,
            method: 'POST',
            path: '/api/settings/logo',
            headers: {
              Host: HOST,
              Origin: ORIGIN,
              Cookie: adminCookie(),
              'Content-Type': 'multipart/form-data; boundary=x',
              Connection: 'close',
              ...headers,
            },
          },
          (res) => {
            let text = '';
            res.setEncoding('utf8');
            res.on('data', (c: string) => (text += c));
            res.on('end', () => {
              req.destroy();
              resolve({ status: res.statusCode ?? 0, text });
            });
          },
        );
        req.on('error', reject);
        if (body === undefined) {
          req.flushHeaders();
        } else {
          // No Content-Length: Node sends the body chunked.
          req.write(body);
          req.end();
        }
      });
    }

    it('answers 411 to a chunked upload without Content-Length', async () => {
      await start();
      const res = await rawPost({}, '--x--');
      expect(res.status).toBe(411);
      expect(sets()).toEqual([]);
    });

    it('answers 413 to an upload that announces more than the total cap', async () => {
      await start();
      const res = await rawPost({ 'Content-Length': String(LOGO_UPLOAD_MAX_BYTES + 1) });
      expect(res.status).toBe(413);
      expect(JSON.parse(res.text).message).toContain(String(LOGO_UPLOAD_MAX_BYTES));
      expect(sets()).toEqual([]);
    });

    function context(headers: Record<string, string>): ExecutionContext {
      return {
        switchToHttp: () => ({ getRequest: () => ({ headers }) }),
      } as unknown as ExecutionContext;
    }
    const unlocked = new LogoUploadGuard({ locked: false } as SettingsService);
    const multipart = 'multipart/form-data; boundary=x';

    it.each([
      ['no Content-Length', {}],
      ['a Content-Length that is not a number', { 'content-length': 'abc' }],
      ['a negative Content-Length', { 'content-length': '-1' }],
      ['a fractional Content-Length', { 'content-length': '1.5' }],
    ])('refuses %s with 411', (_label, extra: Record<string, string>) => {
      expect(() => unlocked.canActivate(context({ 'content-type': multipart, ...extra }))).toThrow(
        expect.objectContaining({ status: 411 }),
      );
    });

    it('takes the total cap itself, and refuses one byte more with 413', () => {
      const at = { 'content-type': multipart, 'content-length': String(LOGO_UPLOAD_MAX_BYTES) };
      expect(unlocked.canActivate(context(at))).toBe(true);
      const over = { ...at, 'content-length': String(LOGO_UPLOAD_MAX_BYTES + 1) };
      expect(() => unlocked.canActivate(context(over))).toThrow(
        expect.objectContaining({ status: 413 }),
      );
    });

    it('checks the lock first, then the body type', () => {
      const locked = new LogoUploadGuard({ locked: true } as SettingsService);
      expect(() => locked.canActivate(context({}))).toThrow(
        expect.objectContaining({ status: 409 }),
      );
      expect(() => unlocked.canActivate(context({ 'content-type': 'text/plain' }))).toThrow(
        expect.objectContaining({ status: 415 }),
      );
    });
  });

  describe('the asset cache', () => {
    afterEach(() => jest.restoreAllMocks());

    const get = (id: string, variant: LogoVariant) =>
      request(server())
        .get(`/api/branding/assets/${id}/${variant}.png`)
        .buffer(true)
        .parse((r, cb) => {
          const parts: Buffer[] = [];
          r.on('data', (c: Buffer) => parts.push(c));
          r.on('end', () => cb(null, Buffer.concat(parts)));
        });

    async function storeRow(id: string): Promise<void> {
      await (ds as DataSource).getRepository(AppSettingEntity).save({
        key: LOGO_SETTING_KEY,
        value: JSON.stringify(id),
        updatedAt: 0,
        updatedBy: TEST_ACTOR.sub,
      });
    }

    it('serves an upload from memory: no disk read per request', async () => {
      await start();
      const files = logoSet();
      const id: string = (await upload(files)).body.logoId;
      const read = jest.spyOn(fsPromises(), 'readFile');
      for (let i = 0; i < 3; i++) {
        for (const variant of LOGO_VARIANTS) {
          const res = await get(id, variant);
          expect(res.status).toBe(200);
          expect((res.body as Buffer).equals(files.get(variant) as Buffer)).toBe(true);
        }
      }
      expect(read).not.toHaveBeenCalled();
    });

    it('follows uploads and resets', async () => {
      await start();
      const read = jest.spyOn(fsPromises(), 'readFile');
      const first: string = (await upload()).body.logoId;
      const second = logoSet();
      second.set('favicon-16', png(16, 16, { before: [chunk('pHYs', Buffer.alloc(9))] }));
      const id: string = (await upload(second)).body.logoId;
      expect((await get(first, 'favicon-16')).status).toBe(404);
      const now = await get(id, 'favicon-16');
      expect((now.body as Buffer).equals(second.get('favicon-16') as Buffer)).toBe(true);

      await request(server())
        .delete('/api/settings/logo')
        .set('Host', HOST)
        .set('Cookie', adminCookie())
        .expect(200);
      expect((await get(id, 'favicon-16')).status).toBe(404);
      expect(read).not.toHaveBeenCalled();
    });

    it('after a restart, reads the stored set from disk once', async () => {
      const stored = 'e'.repeat(32);
      mkdirSync(join(dir, stored), { recursive: true });
      for (const [v, buf] of logoSet()) writeFileSync(join(dir, stored, `${v}.png`), buf);
      await start({}, () => storeRow(stored));
      const read = jest.spyOn(fsPromises(), 'readFile');
      const [a, b] = await Promise.all([get(stored, 'logo'), get(stored, 'icon-192')]);
      expect([a.status, b.status]).toEqual([200, 200]);
      expect(read).toHaveBeenCalledTimes(LOGO_VARIANTS.length);
      for (const variant of LOGO_VARIANTS) expect((await get(stored, variant)).status).toBe(200);
      expect(read).toHaveBeenCalledTimes(LOGO_VARIANTS.length);
    });

    it('forgets a stored set whose files no longer pass the check', async () => {
      const stored = 'f'.repeat(32);
      mkdirSync(join(dir, stored), { recursive: true });
      for (const [v, buf] of logoSet()) {
        const file = v === 'icon-512' ? Buffer.concat([buf, Buffer.from('<html>')]) : buf;
        writeFileSync(join(dir, stored, `${v}.png`), file);
      }
      await start({}, () => storeRow(stored));
      expect((await get(stored, 'logo')).status).toBe(404);
      expect(settings().logoId()).toBeNull();
      const read = jest.spyOn(fsPromises(), 'readFile');
      expect((await get(stored, 'logo')).status).toBe(404);
      expect(read).not.toHaveBeenCalled();
    });
  });

  describe('the asset rate limit', () => {
    it('limits each client IP, whatever user id it sends, far above the global limit', async () => {
      await start({}, undefined, true);
      const id: string = (await upload()).body.logoId;
      const path = `/api/branding/assets/${id}/favicon-32.png`;
      // Above the global 30 per minute: the asset route has its own, higher limit.
      for (let i = 0; i < 40; i++) {
        const res = await request(server()).get(path).set('x-test-user-id', `u${i}`);
        expect(res.status).toBe(200);
      }
      for (let i = 40; i < ASSET_RATE_LIMIT.limit; i++) {
        await request(server()).get(path).set('x-test-user-id', `u${i}`);
      }
      const over = await request(server()).get(path).set('x-test-user-id', 'fresh-user');
      expect(over.status).toBe(429);
      expect(over.body.code).toBe('rate_limited');
      // Another client IP (through a loopback proxy) has its own budget.
      const other = await request(server()).get(path).set('X-Forwarded-For', '192.0.2.10');
      expect(other.status).toBe(200);
    }, 60_000);
  });

  it('LogoService refuses a locked upload before it reads a file', async () => {
    await start({ settings: { locked: true } });
    await expect(
      (app as INestApplication).get(LogoService).upload(undefined, TEST_ACTOR),
    ).rejects.toMatchObject({ status: 409 });
  });
});
