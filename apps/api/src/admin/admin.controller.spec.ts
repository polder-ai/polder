/**
 * The claim redirect's `next` (ADR 0011): only a page on CLAIM_NEXT_PAGES (`/setup`) is
 * followed, on the gateway's own origin or the dev server's; anything else, another origin in
 * particular, falls back to the start page, so the claim is never an open redirect. The rest of
 * the claim (cookie, codes, OIDC) is covered in settings/settings.controller.spec.ts.
 */

import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

import type { INestApplication } from '@nestjs/common';
import { ConfigModule } from '@nestjs/config';
import { Test } from '@nestjs/testing';
import cookieParser from 'cookie-parser';
import request from 'supertest';
import type { DataSource } from 'typeorm';

import { PersistenceModule } from '../persistence/persistence.module';
import { createInMemoryDataSource } from '../persistence/test-utils';
import { SettingsModule } from '../settings/settings.module';
import { testConfig } from '../settings/settings.test-utils';
import { createWebAppHandler } from '../web-app/web-app';

import { ADMIN_TOKEN } from './admin-session.service';
import type { AdminToken } from './admin-token';
import { claimNextPage } from './admin.controller';
import { makeClaimCode } from './admin.test-utils';

const TOKEN: AdminToken = { value: 'k'.repeat(43), source: 'file', path: null };
const HOST = '127.0.0.1:3000';
const WEB = 'http://127.0.0.1:4200';

const FOREIGN = [
  'https://evil.example.test/',
  '//evil.example.test/',
  '/\\evil.example.test',
  '/setup/../admin',
  '/setup?x=1',
  '/setup#x',
  '/SETUP',
  ' /setup',
  'setup',
  '',
];

describe('claimNextPage', () => {
  it('keeps /setup', () => {
    expect(claimNextPage('/setup')).toBe('/setup');
  });

  it.each(FOREIGN)('turns %j into the start page', (next) => {
    expect(claimNextPage(next)).toBe('/');
  });

  it.each([undefined, null, ['/setup'], { next: '/setup' }])('turns %j into /', (next) => {
    expect(claimNextPage(next)).toBe('/');
  });
});

describe('GET /admin/claim with next', () => {
  let app: INestApplication | undefined;
  let ds: DataSource | undefined;
  let webRoot: string | undefined;

  afterEach(async () => {
    await app?.close();
    if (ds?.isInitialized) await ds.destroy();
    if (webRoot) rmSync(webRoot, { recursive: true, force: true });
    app = undefined;
    ds = undefined;
    webRoot = undefined;
  });

  async function start(serveWebApp: boolean): Promise<void> {
    if (serveWebApp) {
      webRoot = mkdtempSync(join(tmpdir(), 'polder-webroot-'));
      writeFileSync(join(webRoot, 'index.html'), '<!doctype html><title>app</title>');
    }
    const config = testConfig({
      api: {
        corsOrigins: [WEB],
        webRoot: webRoot ?? join(tmpdir(), 'polder-no-such-webroot'),
      },
    });
    ds = await createInMemoryDataSource();
    const moduleRef = await Test.createTestingModule({
      imports: [
        ConfigModule.forRoot({ isGlobal: true, ignoreEnvFile: true, load: [() => config] }),
        PersistenceModule.forTesting(ds),
        SettingsModule,
      ],
    })
      .overrideProvider(ADMIN_TOKEN)
      .useValue(TOKEN)
      .compile();
    app = moduleRef.createNestApplication({ logger: false });
    app.use(cookieParser());
    if (webRoot) app.use(createWebAppHandler(webRoot));
    await app.init();
  }

  const claim = (next: string): Promise<request.Response> =>
    request((app as INestApplication).getHttpServer() as Parameters<typeof request>[0])
      .get('/admin/claim')
      .query({ code: makeClaimCode(TOKEN.value), next })
      .set('Host', HOST)
      .set('Accept', 'text/html');

  it('redirects to the setup wizard on the dev server', async () => {
    await start(false);
    const res = await claim('/setup');
    expect(res.status).toBe(303);
    expect(res.headers['location']).toBe(`${WEB}/setup`);
  });

  it('redirects to the setup wizard on its own origin when it serves the web app', async () => {
    await start(true);
    const res = await claim('/setup');
    expect(res.status).toBe(303);
    expect(res.headers['location']).toBe('/setup');
  });

  it.each(FOREIGN)('ignores next=%j', async (next) => {
    await start(true);
    const res = await claim(next);
    expect(res.status).toBe(303);
    expect(res.headers['location']).toBe('/');
  });
});

describe('GET /admin/claim refusals (#106)', () => {
  let app: INestApplication | undefined;
  let ds: DataSource | undefined;
  let root: string | undefined;

  afterEach(async () => {
    await app?.close();
    if (ds?.isInitialized) await ds.destroy();
    if (root) rmSync(root, { recursive: true, force: true });
    app = undefined;
    ds = undefined;
    root = undefined;
  });

  async function refusal(bundle: boolean, code: string): Promise<request.Response> {
    root = mkdtempSync(join(tmpdir(), 'polder-106-'));
    if (bundle) writeFileSync(join(root, 'bundle.json'), '{}');
    const config = { ...testConfig(), root };
    ds = await createInMemoryDataSource();
    const moduleRef = await Test.createTestingModule({
      imports: [
        ConfigModule.forRoot({ isGlobal: true, ignoreEnvFile: true, load: [() => config] }),
        PersistenceModule.forTesting(ds),
        SettingsModule,
      ],
    })
      .overrideProvider(ADMIN_TOKEN)
      .useValue(TOKEN)
      .compile();
    app = moduleRef.createNestApplication({ logger: false });
    app.use(cookieParser());
    await app.init();
    return request((app as INestApplication).getHttpServer() as Parameters<typeof request>[0])
      .get('/admin/claim')
      .query({ code })
      .set('Host', HOST)
      .set('Accept', 'application/json');
  }

  const EXPIRED = (): string => makeClaimCode(TOKEN.value, Date.now() - 3_600_000);

  it('names the launcher in an installed Polder, with the same status and code', async () => {
    const res = await refusal(true, EXPIRED());
    expect(res.status).toBe(403);
    expect(res.body).toMatchObject({
      code: 'admin_required',
      message:
        'This sign-in link has expired; start Polder again with Polder.command (macOS) or ' +
        'Polder.cmd (Windows) for a new one',
    });
    expect(JSON.stringify(res.body)).not.toContain('admin-url');
  });

  it('says so for an invalid code too', async () => {
    const res = await refusal(true, 'nonsense');
    expect(res.status).toBe(403);
    expect(res.body).toMatchObject({
      code: 'admin_required',
      message:
        'Invalid sign-in link; start Polder again with Polder.command (macOS) or Polder.cmd ' +
        '(Windows) for a new one',
    });
  });

  it('keeps the tool text in a checkout', async () => {
    const res = await refusal(false, EXPIRED());
    expect(res.status).toBe(403);
    expect(res.body).toMatchObject({
      code: 'admin_required',
      message: 'This sign-in link has expired; run tools/admin-url.py for a new one',
    });
  });
});
