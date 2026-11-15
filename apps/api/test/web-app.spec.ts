/**
 * The gateway serves the built web app (web-app/).
 *
 * Boots a minimal Nest application with stand-ins for the gateway's own routes (`/api/ping`,
 * `/healthz`) and WebAppMiddleware mounted the way AppModule mounts it (`forRoutes('*')`), over
 * a synthetic build in a temporary directory. Asserts that:
 *   - files are served with their content type, hashed bundles cached for a year and everything
 *     else revalidated;
 *   - a deep link that accepts HTML falls back to index.html, anything else does not;
 *   - `/api/*` and `/healthz` always reach the gateway, even when the build has such a file;
 *   - the security headers are on every web app response and only there;
 *   - a missing build turns serving off with one INFO line.
 * The last block checks that the real index.html and build configuration still satisfy the CSP.
 */

import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';

import {
  Controller,
  Get,
  Logger,
  type MiddlewareConsumer,
  Module,
  type NestModule,
} from '@nestjs/common';
import type { INestApplication } from '@nestjs/common';
import { ConfigModule } from '@nestjs/config';
import { NestFactory } from '@nestjs/core';
import request from 'supertest';

import {
  WEB_APP_CSP,
  WEB_APP_SECURITY_HEADERS,
  isGatewayPath,
  isHashedAsset,
} from '../src/web-app/web-app';
import { WebAppMiddleware } from '../src/web-app/web-app.middleware';

const INDEX_HTML = '<!doctype html><html><head><script src="theme-init.js"></script></head></html>';
const MAIN_JS = 'console.log("main");';

@Controller()
class GatewayStub {
  @Get('api/ping')
  ping(): { pong: true } {
    return { pong: true };
  }

  @Get('healthz')
  health(): { status: 'ok' } {
    return { status: 'ok' };
  }
}

async function boot(webRoot: string): Promise<INestApplication> {
  @Module({
    imports: [ConfigModule.forRoot({ ignoreEnvFile: true, load: [() => ({ api: { webRoot } })] })],
    controllers: [GatewayStub],
  })
  class StubModule implements NestModule {
    configure(consumer: MiddlewareConsumer): void {
      consumer.apply(WebAppMiddleware).forRoutes('*');
    }
  }
  const app = await NestFactory.create(StubModule, { logger: false });
  await app.init();
  return app;
}

/** A small stand-in for `apps/web/dist/web/browser`. */
function writeBuild(root: string): void {
  const file = (rel: string, text: string): void => {
    const path = join(root, ...rel.split('/'));
    mkdirSync(join(path, '..'), { recursive: true });
    writeFileSync(path, text);
  };
  file('index.html', INDEX_HTML);
  file('main-OJDPMN2R.js', MAIN_JS);
  file('chunk-CGrWn1U9.js', 'export {};');
  file('styles-RJKAU6E4.css', 'body{}');
  file('media/inter-latin-wght-normal-NRMW37G5.woff2', 'woff2');
  file('theme-init.js', '(function () {})();');
  file('i18n/en/common.json', '{"hello":"Hello"}');
  file('.env', 'SECRET=1');
  // Files that would shadow the gateway if the handler looked at the disk first.
  file('api/ping', 'from disk');
  file('healthz', 'from disk');
}

function expectSecurityHeaders(res: request.Response): void {
  for (const [name, value] of Object.entries(WEB_APP_SECURITY_HEADERS)) {
    expect(res.headers[name.toLowerCase()]).toBe(value);
  }
}

describe('the gateway serves the web app', () => {
  let dir: string;
  let app: INestApplication;

  beforeAll(async () => {
    dir = mkdtempSync(join(tmpdir(), 'polder-web-'));
    writeBuild(join(dir, 'browser'));
    writeFileSync(join(dir, 'outside.txt'), 'outside the web root');
    app = await boot(join(dir, 'browser'));
  });

  afterAll(async () => {
    await app.close();
    rmSync(dir, { recursive: true, force: true });
  });

  const get = (path: string) => request(app.getHttpServer()).get(path);

  it('serves index.html at the root, revalidated on every load, with the security headers', async () => {
    const res = await get('/').set('Accept', 'text/html');

    expect(res.status).toBe(200);
    expect(res.headers['content-type']).toMatch(/^text\/html/);
    expect(res.headers['cache-control']).toBe('no-cache');
    expect(res.text).toBe(INDEX_HTML);
    expectSecurityHeaders(res);
  });

  it('serves a hashed bundle with its content type and a year of immutable caching', async () => {
    const res = await get('/main-OJDPMN2R.js');

    expect(res.status).toBe(200);
    expect(res.headers['content-type']).toMatch(/^(text|application)\/javascript/);
    expect(res.headers['cache-control']).toBe('public, max-age=31536000, immutable');
    expect(res.text).toBe(MAIN_JS);
    expectSecurityHeaders(res);
  });

  it.each([
    ['/styles-RJKAU6E4.css', /^text\/css/],
    ['/media/inter-latin-wght-normal-NRMW37G5.woff2', /^font\/woff2/],
  ])('caches the hashed %s for a year', async (path, type) => {
    const res = await get(path);

    expect(res.status).toBe(200);
    expect(res.headers['content-type']).toMatch(type);
    expect(res.headers['cache-control']).toBe('public, max-age=31536000, immutable');
  });

  it('revalidates files that keep their name between builds', async () => {
    for (const path of ['/theme-init.js', '/i18n/en/common.json', '/index.html']) {
      const res = await get(path);
      expect(res.status).toBe(200);
      expect(res.headers['cache-control']).toBe('no-cache');
    }
  });

  it('answers a revalidation with 304', async () => {
    const first = await get('/theme-init.js');
    const etag = first.headers['etag'] as string;
    expect(etag).toBeTruthy();

    const again = await get('/theme-init.js').set('If-None-Match', etag);

    expect(again.status).toBe(304);
    expectSecurityHeaders(again);
  });

  it('falls back to index.html for a deep link that accepts HTML', async () => {
    for (const accept of ['text/html,application/xhtml+xml', '*/*']) {
      const res = await get('/admin/roles').set('Accept', accept);
      expect(res.status).toBe(200);
      expect(res.headers['content-type']).toMatch(/^text\/html/);
      expect(res.headers['cache-control']).toBe('no-cache');
      expect(res.text).toBe(INDEX_HTML);
      expectSecurityHeaders(res);
    }
  });

  it('answers HEAD like GET, without a body', async () => {
    const res = await request(app.getHttpServer()).head('/admin/audit').set('Accept', 'text/html');

    expect(res.status).toBe(200);
    expect(res.headers['content-type']).toMatch(/^text\/html/);
    expect(res.text ?? '').toBe('');
  });

  it('does not fall back for a client that does not accept HTML', async () => {
    const res = await get('/admin/roles').set('Accept', 'application/json');

    expect(res.status).toBe(404);
    expect(res.headers['content-security-policy']).toBeUndefined();
  });

  it('answers 404 for a missing file instead of handing out index.html', async () => {
    const res = await get('/main-MISSING0.js').set('Accept', '*/*');

    expect(res.status).toBe(404);
    expect(res.text).not.toBe(INDEX_HTML);
  });

  it('only serves GET and HEAD', async () => {
    const res = await request(app.getHttpServer()).post('/').set('Accept', 'text/html');

    expect(res.status).toBe(404);
  });

  it('never serves a dotfile or a file outside the web root', async () => {
    for (const path of ['/.env', '/..%2foutside.txt', '/%2e%2e/outside.txt', '/..%5coutside.txt']) {
      const res = await get(path).set('Accept', '*/*');
      expect(res.status).toBe(404);
      expect(res.text).not.toContain('SECRET');
      expect(res.text).not.toContain('outside the web root');
    }
  });

  describe('never shadows the gateway', () => {
    it('leaves /api routes to the gateway, even when the build has a file of that name', async () => {
      const res = await get('/api/ping').set('Accept', 'text/html');

      expect(res.status).toBe(200);
      expect(res.body).toEqual({ pong: true });
      // The API keeps its own headers; the web app's are not added to it.
      expect(res.headers['content-security-policy']).toBeUndefined();
    });

    it('answers an unknown /api path with the gateway 404, not with index.html', async () => {
      for (const path of ['/api/unknown', '/api', '/api/']) {
        const res = await get(path).set('Accept', 'text/html');
        expect(res.status).toBe(404);
        expect(res.headers['content-type']).toMatch(/^application\/json/);
      }
    });

    it('leaves /healthz to the gateway for a browser too', async () => {
      const res = await get('/healthz').set('Accept', 'text/html');

      expect(res.status).toBe(200);
      expect(res.body).toEqual({ status: 'ok' });
    });
  });
});

describe('without a web build', () => {
  it('serves nothing, logs one INFO line, and leaves the gateway as it was', async () => {
    const dir = mkdtempSync(join(tmpdir(), 'polder-web-'));
    const log = jest.spyOn(Logger.prototype, 'log').mockImplementation(() => undefined);
    let app: INestApplication | undefined;
    try {
      // The directory exists but holds no index.html: no build.
      app = await boot(dir);
      const lines = log.mock.calls.map(([message]) => String(message));
      const notices = lines.filter((line) => line.includes('not serving the web app'));
      expect(notices).toHaveLength(1);
      expect(notices[0]).toContain(join(dir, 'index.html'));

      const root = await request(app.getHttpServer()).get('/').set('Accept', 'text/html');
      expect(root.status).toBe(404);
      expect(root.headers['content-security-policy']).toBeUndefined();
      const api = await request(app.getHttpServer()).get('/api/ping');
      expect(api.body).toEqual({ pong: true });
    } finally {
      await app?.close();
      log.mockRestore();
      rmSync(dir, { recursive: true, force: true });
    }
  });
});

describe('path rules', () => {
  it.each([
    ['/api', true],
    ['/api/threads', true],
    ['/healthz', true],
    ['/apis', false],
    ['/healthzz', false],
    ['/', false],
    ['/admin/roles', false],
    ['/admin/settings', false],
    ['/admin/claim', true],
    ['/admin/claims', false],
  ])('isGatewayPath(%p) is %p', (path, expected) => {
    expect(isGatewayPath(path)).toBe(expected);
  });

  it.each([
    ['/main-OJDPMN2R.js', true],
    ['/chunk-CGrWn1U9.js', true],
    ['/styles-RJKAU6E4.css', true],
    ['/media/inter-latin-wght-normal-NRMW37G5.woff2', true],
    ['/theme-init.js', false],
    ['/index.html', false],
    ['/branding.json', false],
    ['/images/polder-logo-dark.svg', false],
    ['/fonts/OFL-JetBrainsMono.txt', false],
    ['/i18n/en/main-OJDPMN2R.js', false],
  ])('isHashedAsset(%p) is %p', (path, expected) => {
    expect(isHashedAsset(path)).toBe(expected);
  });
});

describe('the web app satisfies its CSP', () => {
  const web = resolve(__dirname, '..', '..', 'web');

  it("has no inline script or event handler in index.html (script-src 'self')", () => {
    const html = readFileSync(join(web, 'src', 'index.html'), 'utf-8');
    const scripts = [...html.matchAll(/<script\b([^>]*)>/gi)].map((m) => m[1]);

    expect(scripts.length).toBeGreaterThan(0);
    for (const attributes of scripts) expect(attributes).toMatch(/\ssrc=/);
    expect(html).not.toMatch(/\son[a-z]+\s*=/i);
    expect(WEB_APP_CSP).toContain("script-src 'self'");
    expect(WEB_APP_CSP).not.toMatch(/script-src[^;]*'unsafe-inline'/);
  });

  it('builds without critical-CSS inlining, which would add an onload handler', () => {
    const angular = JSON.parse(readFileSync(join(web, 'angular.json'), 'utf-8')) as {
      projects: {
        web: { architect: { build: { configurations: { production: Record<string, unknown> } } } };
      };
    };
    const production = angular.projects.web.architect.build.configurations.production;

    expect(production['optimization']).toMatchObject({ styles: { inlineCritical: false } });
  });
});
