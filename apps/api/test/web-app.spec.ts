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
 *   - a missing build turns serving off with one INFO line;
 *   - precompressed copies (`.br`, `.gz`) are sent for text files when the client accepts them
 *     and they are fresh, with Vary, a per-coding ETag and the original's headers, and are
 *     never served by name.
 * The last block checks that the real index.html and build configuration still satisfy the CSP.
 */

import fs, {
  mkdirSync,
  mkdtempSync,
  readFileSync,
  rmSync,
  statSync,
  utimesSync,
  writeFileSync,
} from 'node:fs';
import fsPromises from 'node:fs/promises';
import { type IncomingHttpHeaders, request as httpRequest, type Server } from 'node:http';
import type { AddressInfo } from 'node:net';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { Readable } from 'node:stream';
import { brotliCompressSync, brotliDecompressSync, gunzipSync, gzipSync } from 'node:zlib';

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
import type { NextFunction, Request, Response } from 'express';
import request from 'supertest';

import { PRECOMPRESSED_TYPES } from '../src/web-app/encoding';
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

async function boot(
  webRoot: string,
  before?: (req: Request, res: Response, next: NextFunction) => void,
): Promise<INestApplication> {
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
  // A middleware that runs before the module's, such as CORS adding `Vary: Origin`.
  if (before) app.use(before);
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

interface RawResponse {
  status: number;
  headers: IncomingHttpHeaders;
  body: Buffer;
}

/**
 * A request through node:http, which sends only the headers given (supertest adds
 * `Accept-Encoding: gzip, deflate` and decodes the body) and returns the raw bytes.
 */
function raw(
  server: Server,
  path: string,
  headers: Record<string, string> = {},
  method = 'GET',
): Promise<RawResponse> {
  const { port } = server.address() as AddressInfo;
  return new Promise((done, fail) => {
    const req = httpRequest({ host: '127.0.0.1', port, path, method, headers }, (res) => {
      const chunks: Buffer[] = [];
      res.on('data', (chunk: Buffer) => chunks.push(chunk));
      res.on('end', () =>
        done({ status: res.statusCode ?? 0, headers: res.headers, body: Buffer.concat(chunks) }),
      );
      res.on('error', fail);
    });
    req.on('error', fail);
    req.end();
  });
}

function expectRawSecurityHeaders(res: RawResponse): void {
  for (const [name, value] of Object.entries(WEB_APP_SECURITY_HEADERS)) {
    expect(res.headers[name.toLowerCase()]).toBe(value);
  }
}

/** Text large enough that the compressed copies are clearly smaller than the original. */
const BIG_JS = 'console.log("main bundle line");\n'.repeat(200);
const BIG_HTML = `<!doctype html><html><head><script src="theme-init.js"></script></head><body>${'<p>splash</p>'.repeat(200)}</body></html>`;
const OUTSIDE_JS = 'console.log("outside the web root");\n'.repeat(50);
const BROWSER_ACCEPT_ENCODING = 'gzip, deflate, br, zstd';

/**
 * Writes the `.br` and/or `.gz` copy of `path`, with the original's modification time truncated
 * to the millisecond (what the build's precompress step does), or `mtime` to make a stale copy.
 * Not `stats.mtime`: that Date rounds, and can land in the second after the original's.
 */
function writeVariants(path: string, codings: ('br' | 'gzip')[], mtime?: Date): void {
  const original = readFileSync(path);
  const stats = statSync(path);
  for (const coding of codings) {
    const variant = coding === 'br' ? `${path}.br` : `${path}.gz`;
    writeFileSync(variant, coding === 'br' ? brotliCompressSync(original) : gzipSync(original));
    utimesSync(variant, stats.atime, mtime ?? Math.floor(stats.mtimeMs) / 1000);
  }
}

/**
 * Makes `fs.createReadStream` fail with EACCES for paths that `matches` picks, the way send sees
 * a file it may stat but not open. Restore the returned spy.
 */
function failOpen(matches: (path: string) => boolean): jest.SpyInstance {
  const real = fs.createReadStream;
  return jest.spyOn(fs, 'createReadStream').mockImplementation(((
    path: string,
    options?: Parameters<typeof real>[1],
  ) => {
    if (!matches(String(path))) return real(path, options);
    const failing = new Readable({ read: () => undefined });
    process.nextTick(() =>
      failing.destroy(Object.assign(new Error('permission denied'), { code: 'EACCES' })),
    );
    return failing;
  }) as typeof real);
}

describe('the gateway serves precompressed web app files', () => {
  let dir: string;
  let root: string;
  let app: INestApplication;
  let server: Server;

  const at = (rel: string): string => join(root, ...rel.split('/'));
  const file = (rel: string, text: string): string => {
    const path = at(rel);
    mkdirSync(join(path, '..'), { recursive: true });
    writeFileSync(path, text);
    return path;
  };
  const br = { 'Accept-Encoding': BROWSER_ACCEPT_ENCODING };

  beforeAll(async () => {
    dir = mkdtempSync(join(tmpdir(), 'polder-web-'));
    root = join(dir, 'browser');
    writeVariants(file('index.html', BIG_HTML), ['br', 'gzip']);
    writeVariants(file('main-OJDPMN2R.js', BIG_JS), ['br', 'gzip']);
    writeVariants(file('chunk-GZONLY01.js', BIG_JS), ['gzip']);
    const stale = file('chunk-STALE001.js', BIG_JS);
    writeVariants(stale, ['br', 'gzip'], new Date(statSync(stale).mtimeMs - 10_000));
    writeVariants(file('chunk-GHOST001.js', BIG_JS), ['br']);
    rmSync(at('chunk-GHOST001.js'));
    writeVariants(file('media/inter-latin-wght-normal-NRMW37G5.woff2', 'woff2'.repeat(300)), [
      'br',
    ]);
    file('i18n/en/small.json', '{"hello":"Hello"}');
    for (const ext of Object.keys(PRECOMPRESSED_TYPES)) {
      writeVariants(file(`parity${ext}`, `/* parity */ ${'x'.repeat(2000)}`), ['br']);
    }
    // Next to the root, as if a copy of a file outside it could be reached.
    writeFileSync(join(dir, 'outside.js'), OUTSIDE_JS);
    writeVariants(join(dir, 'outside.js'), ['br', 'gzip']);

    app = await boot(root);
    await app.listen(0, '127.0.0.1');
    server = app.getHttpServer() as Server;
  });

  afterAll(async () => {
    await app.close();
    rmSync(dir, { recursive: true, force: true });
  });

  it('sends the Brotli copy of a hashed bundle with the original headers', async () => {
    const res = await raw(server, '/main-OJDPMN2R.js', br);

    expect(res.status).toBe(200);
    expect(res.headers['content-encoding']).toBe('br');
    expect(res.headers['content-type']).toBe('text/javascript; charset=utf-8');
    expect(res.headers['cache-control']).toBe('public, max-age=31536000, immutable');
    expect(res.headers['vary']).toBe('Accept-Encoding');
    expect(res.headers['accept-ranges']).toBeUndefined();
    expect(res.headers['content-length']).toBe(String(statSync(at('main-OJDPMN2R.js.br')).size));
    expectRawSecurityHeaders(res);
    expect(brotliDecompressSync(res.body).toString('utf-8')).toBe(BIG_JS);
  });

  it('sends the gzip copy when the client accepts only gzip, or Brotli is missing', async () => {
    const gzipOnly = await raw(server, '/main-OJDPMN2R.js', { 'Accept-Encoding': 'gzip' });
    const noBrotli = await raw(server, '/chunk-GZONLY01.js', br);

    for (const res of [gzipOnly, noBrotli]) {
      expect(res.status).toBe(200);
      expect(res.headers['content-encoding']).toBe('gzip');
      expect(res.headers['content-type']).toBe('text/javascript; charset=utf-8');
      expect(res.headers['vary']).toBe('Accept-Encoding');
      expect(gunzipSync(res.body).toString('utf-8')).toBe(BIG_JS);
    }
  });

  it('sends the original, with Vary, to a client without Accept-Encoding', async () => {
    const res = await raw(server, '/main-OJDPMN2R.js');

    expect(res.status).toBe(200);
    expect(res.headers['content-encoding']).toBeUndefined();
    expect(res.headers['vary']).toBe('Accept-Encoding');
    expect(res.headers['accept-ranges']).toBe('bytes');
    expect(res.body.toString('utf-8')).toBe(BIG_JS);
  });

  it('never answers 406, even for identity;q=0', async () => {
    const res = await raw(server, '/i18n/en/small.json', { 'Accept-Encoding': 'identity;q=0' });

    expect(res.status).toBe(200);
    expect(res.body.toString('utf-8')).toBe('{"hello":"Hello"}');
  });

  it('answers a Range request with bytes of the original', async () => {
    const res = await raw(server, '/main-OJDPMN2R.js', { ...br, Range: 'bytes=0-9' });

    expect(res.status).toBe(206);
    expect(res.headers['content-encoding']).toBeUndefined();
    expect(res.headers['content-range']).toBe(`bytes 0-9/${Buffer.byteLength(BIG_JS)}`);
    expect(res.headers['vary']).toBe('Accept-Encoding');
    expect(res.body.toString('utf-8')).toBe(BIG_JS.slice(0, 10));
  });

  it('answers HEAD with the headers of the copy and no body', async () => {
    const res = await raw(server, '/main-OJDPMN2R.js', br, 'HEAD');

    expect(res.status).toBe(200);
    expect(res.headers['content-encoding']).toBe('br');
    expect(res.headers['content-length']).toBe(String(statSync(at('main-OJDPMN2R.js.br')).size));
    expect(res.body).toHaveLength(0);
  });

  it('revalidates a copy against its own ETag', async () => {
    const first = await raw(server, '/main-OJDPMN2R.js', br);
    const etag = first.headers['etag'] as string;
    expect(etag).toMatch(/^W\/"[0-9a-f]+-[0-9a-f]+-br"$/);

    const again = await raw(server, '/main-OJDPMN2R.js', { ...br, 'If-None-Match': etag });
    expect(again.status).toBe(304);
    expect(again.headers['content-encoding']).toBeUndefined();
    expect(again.headers['vary']).toBe('Accept-Encoding');
    expectRawSecurityHeaders(again);

    // The same tag from a client that now only takes gzip is another representation.
    const gzip = await raw(server, '/main-OJDPMN2R.js', {
      'Accept-Encoding': 'gzip',
      'If-None-Match': etag,
    });
    expect(gzip.status).toBe(200);
    expect(gzip.headers['content-encoding']).toBe('gzip');
  });

  it('gives the original and each copy a different ETag', async () => {
    const requests: Record<string, string>[] = [
      {},
      { 'Accept-Encoding': 'br' },
      { 'Accept-Encoding': 'gzip' },
    ];
    const tags = await Promise.all(
      requests.map(
        async (headers) => (await raw(server, '/main-OJDPMN2R.js', headers)).headers['etag'],
      ),
    );

    for (const tag of tags) expect(tag).toBeTruthy();
    expect(new Set(tags).size).toBe(3);
  });

  it('sends the compressed index.html for the SPA fallback, revalidated', async () => {
    const res = await raw(server, '/admin/roles', { ...br, Accept: 'text/html' });

    expect(res.status).toBe(200);
    expect(res.headers['content-encoding']).toBe('br');
    expect(res.headers['content-type']).toBe('text/html; charset=utf-8');
    expect(res.headers['cache-control']).toBe('no-cache');
    expect(res.headers['vary']).toBe('Accept-Encoding');
    expectRawSecurityHeaders(res);
    expect(brotliDecompressSync(res.body).toString('utf-8')).toBe(BIG_HTML);
  });

  it('never serves a copy by name', async () => {
    for (const path of [
      '/main-OJDPMN2R.js.br',
      '/main-OJDPMN2R.js.gz',
      '/main-OJDPMN2R.js.BR',
      '/main-OJDPMN2R.js.br.',
      '/main-OJDPMN2R.js.br%20',
      '/main-OJDPMN2R.js.br::$DATA',
      '/index.html.br',
      '/index.html:$DATA',
    ]) {
      const res = await raw(server, path, { ...br, Accept: 'text/html' });
      expect(res.status).toBe(404);
      expect(res.headers['content-security-policy']).toBeUndefined();
      expect(res.headers['content-encoding']).toBeUndefined();
      expect(res.body.toString('utf-8')).not.toContain('splash');
    }
  });

  it('sends the original when the copies are stale', async () => {
    const res = await raw(server, '/chunk-STALE001.js', br);

    expect(res.status).toBe(200);
    expect(res.headers['content-encoding']).toBeUndefined();
    expect(res.headers['vary']).toBe('Accept-Encoding');
    expect(res.body.toString('utf-8')).toBe(BIG_JS);
  });

  it('sends the original when a copy goes away after it was picked', async () => {
    // There is no copy on disk, but stat reports the original's stats for it: the handler picks
    // the copy, and sending it finds no file, as when a rebuild deletes it in between.
    const path = file('chunk-RACE0001.js', BIG_JS);
    const real = fsPromises.stat;
    const stat = jest
      .spyOn(fsPromises, 'stat')
      .mockImplementation(((p: string) => real(p === `${path}.br` ? path : p)) as typeof real);
    try {
      const res = await raw(server, '/chunk-RACE0001.js', br);

      expect(stat).toHaveBeenCalledWith(`${path}.br`);
      expect(res.status).toBe(200);
      expect(res.headers['content-encoding']).toBeUndefined();
      expect(res.headers['content-type']).toBe('text/javascript; charset=utf-8');
      expect(res.headers['etag']).not.toMatch(/-br"$/);
      expect(res.headers['vary']).toBe('Accept-Encoding');
      expect(res.body.toString('utf-8')).toBe(BIG_JS);
    } finally {
      stat.mockRestore();
    }
  });

  it('answers 404 for a copy without its original', async () => {
    const res = await raw(server, '/chunk-GHOST001.js', { ...br, Accept: '*/*' });

    expect(res.status).toBe(404);
    expect(res.headers['content-encoding']).toBeUndefined();
  });

  it('never sends a copy of a file outside the web root', async () => {
    for (const path of ['/..%2foutside.js', '/..%5coutside.js', '/%2e%2e/outside.js']) {
      const res = await raw(server, path, { ...br, Accept: '*/*' });
      expect(res.status).toBe(404);
      expect(res.headers['content-encoding']).toBeUndefined();
      expect(res.body.toString('utf-8')).not.toContain('outside the web root');
    }
  });

  it('sends other files as they are, without Vary', async () => {
    const res = await raw(server, '/media/inter-latin-wght-normal-NRMW37G5.woff2', br);

    expect(res.status).toBe(200);
    expect(res.headers['content-encoding']).toBeUndefined();
    expect(res.headers['vary']).toBeUndefined();
    expect(res.headers['content-type']).toMatch(/^font\/woff2/);
    expect(res.body.toString('utf-8')).toBe('woff2'.repeat(300));
  });

  it('sends a text file without copies as it is, with Vary', async () => {
    const res = await raw(server, '/i18n/en/small.json', br);

    expect(res.status).toBe(200);
    expect(res.headers['content-encoding']).toBeUndefined();
    expect(res.headers['vary']).toBe('Accept-Encoding');
    expect(res.body.toString('utf-8')).toBe('{"hello":"Hello"}');
  });

  it.each(Object.entries(PRECOMPRESSED_TYPES))(
    'sends a %s copy with the Content-Type of its original (%s)',
    async (ext, type) => {
      const original = await raw(server, `/parity${ext}`);
      const copy = await raw(server, `/parity${ext}`, br);

      expect(original.headers['content-encoding']).toBeUndefined();
      expect(original.headers['content-type']).toBe(type);
      expect(copy.headers['content-encoding']).toBe('br');
      expect(copy.headers['content-type']).toBe(type);
    },
  );

  it('leaves API responses uncompressed', async () => {
    const res = await raw(server, '/api/ping', br);

    expect(res.status).toBe(200);
    expect(res.headers['content-encoding']).toBeUndefined();
    expect(JSON.parse(res.body.toString('utf-8'))).toEqual({ pong: true });
  });

  it('answers a failed If-Match on a copy with 412 and no headers of the copy', async () => {
    const res = await raw(server, '/main-OJDPMN2R.js', { ...br, 'If-Match': '"another"' });

    expect(res.status).toBe(412);
    expectRawSecurityHeaders(res);
    for (const name of ['content-encoding', 'etag', 'cache-control', 'vary', 'last-modified']) {
      expect(res.headers[name]).toBeUndefined();
    }

    const tag = (await raw(server, '/main-OJDPMN2R.js', br)).headers['etag'] as string;
    const match = await raw(server, '/main-OJDPMN2R.js', { ...br, 'If-Match': tag });
    expect(match.status).toBe(200);
    expect(match.headers['content-encoding']).toBe('br');
  });

  it('answers a range beyond the end with 416 and no caching headers', async () => {
    const res = await raw(server, '/main-OJDPMN2R.js', { ...br, Range: 'bytes=999999-' });

    expect(res.status).toBe(416);
    expect(res.headers['content-range']).toBe(`bytes */${Buffer.byteLength(BIG_JS)}`);
    expectRawSecurityHeaders(res);
    for (const name of ['content-encoding', 'etag', 'cache-control', 'vary', 'accept-ranges']) {
      expect(res.headers[name]).toBeUndefined();
    }
  });

  it('sends the original when the copy cannot be opened', async () => {
    const open = failOpen((path) => path.endsWith('main-OJDPMN2R.js.br'));
    try {
      const res = await raw(server, '/main-OJDPMN2R.js', br);

      expect(open).toHaveBeenCalledWith(
        expect.stringMatching(/main-OJDPMN2R\.js\.br$/),
        expect.anything(),
      );
      expect(res.status).toBe(200);
      expect(res.headers['content-encoding']).toBeUndefined();
      expect(res.headers['etag']).not.toMatch(/-br"$/);
      expect(res.headers['vary']).toBe('Accept-Encoding');
      expect(res.body.toString('utf-8')).toBe(BIG_JS);
    } finally {
      open.mockRestore();
    }
  });

  it('leaves no headers on the gateway 404 when a file cannot be opened', async () => {
    const open = failOpen((path) => path.endsWith('main-OJDPMN2R.js'));
    try {
      const res = await raw(server, '/main-OJDPMN2R.js', { Accept: '*/*' });

      expect(res.status).toBe(404);
      // The gateway's own JSON 404 (Express gives it an ETag of its body, not of the file).
      expect(res.headers['content-type']).toMatch(/^application\/json/);
      for (const name of ['content-security-policy', 'cache-control', 'last-modified', 'vary']) {
        expect(res.headers[name]).toBeUndefined();
      }
    } finally {
      open.mockRestore();
    }
  });

  it('never sends what is not a regular file', async () => {
    // A device (`/COM1.js` on Windows) is not portable to create: stat reports these real files
    // as a directory instead, which the handler must treat the same way.
    const js = file('device-like.js', BIG_JS);
    const font = file('media/device-like.woff2', 'woff2');
    writeVariants(js, ['br']);
    const real = fsPromises.stat;
    const stat = jest
      .spyOn(fsPromises, 'stat')
      .mockImplementation(((p: string) => real(p === js || p === font ? root : p)) as typeof real);
    try {
      for (const [path, headers] of [
        ['/device-like.js', br],
        ['/device-like.js', {}],
        ['/media/device-like.woff2', {}],
      ] as const) {
        const res = await raw(server, path, { ...headers, Accept: '*/*' });
        expect(res.status).toBe(404);
        expect(res.headers['content-security-policy']).toBeUndefined();
        expect(res.headers['content-encoding']).toBeUndefined();
      }
    } finally {
      stat.mockRestore();
    }
  });

  it('answers 404 for a directory named like a file', async () => {
    mkdirSync(at('folder.js'), { recursive: true });
    writeFileSync(at('folder.js.br'), brotliCompressSync(BIG_JS));

    const res = await raw(server, '/folder.js', { ...br, Accept: '*/*' });

    expect(res.status).toBe(404);
    expect(res.headers['content-security-policy']).toBeUndefined();
    expect(res.headers['content-encoding']).toBeUndefined();
  });

  it('leaves a very long path to the gateway', async () => {
    const res = await raw(server, `/${'a'.repeat(3000)}`, { ...br, Accept: 'text/html' });

    expect(res.status).toBe(404);
    expect(res.headers['content-security-policy']).toBeUndefined();
  });

  it('falls back to index.html for a deep link with a colon but no dot', async () => {
    const res = await raw(server, '/threads/a:b', { ...br, Accept: 'text/html' });

    expect(res.status).toBe(200);
    expect(res.headers['content-encoding']).toBe('br');
    expect(brotliDecompressSync(res.body).toString('utf-8')).toBe(BIG_HTML);
  });

  it('adds Accept-Encoding to a Vary set by an earlier middleware', async () => {
    const other = await boot(root, (_req, res, next) => {
      res.setHeader('Vary', 'Origin');
      next();
    });
    try {
      await other.listen(0, '127.0.0.1');
      const otherServer = other.getHttpServer() as Server;

      const text = await raw(otherServer, '/main-OJDPMN2R.js', br);
      expect(text.headers['content-encoding']).toBe('br');
      expect(text.headers['vary']).toBe('Origin, Accept-Encoding');

      const font = await raw(otherServer, '/media/inter-latin-wght-normal-NRMW37G5.woff2', br);
      expect(font.headers['vary']).toBe('Origin');
    } finally {
      await other.close();
    }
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
