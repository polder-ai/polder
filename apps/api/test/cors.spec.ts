/**
 * CORS preflight contract.
 *
 * Boots a minimal Nest application with a stand-in controller (no Persistence
 * or Identity wiring needed) and asserts that:
 *   - OPTIONS preflight from the allowed web origin succeeds with the
 *     expected Access-Control-Allow-* headers (204 + headers);
 *   - OPTIONS preflight from a disallowed origin does NOT echo the origin
 *     back in Access-Control-Allow-Origin;
 *   - the web app may read X-Request-ID, and the Retry-After of a throttled
 *     (429) answer, which its retry backoff honors.
 *
 * Uses the CORS options main.ts wires up (common/cors-options.ts), so a
 * change there is checked here.
 */

import { Controller, Get, Module, UseGuards } from '@nestjs/common';
import { NestFactory } from '@nestjs/core';
import type { INestApplication } from '@nestjs/common';
import { ThrottlerGuard, ThrottlerModule } from '@nestjs/throttler';
import request from 'supertest';

import { corsOptions } from '../src/common/cors-options';

@Controller()
class StubController {
  @Get('threads')
  list(): { ok: true } {
    return { ok: true };
  }

  /** One request per minute: the second one gets the throttler's 429. */
  @Get('limited')
  @UseGuards(ThrottlerGuard)
  limited(): { ok: true } {
    return { ok: true };
  }
}

@Module({
  imports: [ThrottlerModule.forRoot([{ ttl: 60_000, limit: 1 }])],
  controllers: [StubController],
})
class StubModule {}

const ALLOWED_ORIGIN = 'http://127.0.0.1:4200';
const DISALLOWED_ORIGIN = 'https://evil.example';

/** The response headers the browser lets the page read, lower-cased. */
function exposedHeaders(res: request.Response): string[] {
  const value = (res.headers['access-control-expose-headers'] as string | undefined) ?? '';
  return value
    .toLowerCase()
    .split(',')
    .map((name) => name.trim())
    .filter(Boolean);
}

describe('CORS preflight', () => {
  let app: INestApplication;

  beforeAll(async () => {
    app = await NestFactory.create(StubModule, { logger: false });
    app.enableCors(corsOptions([ALLOWED_ORIGIN]));
    await app.init();
  });

  afterAll(async () => {
    await app.close();
  });

  it('responds 204 with allow-headers for the allowed web origin', async () => {
    const res = await request(app.getHttpServer())
      .options('/threads')
      .set('Origin', ALLOWED_ORIGIN)
      .set('Access-Control-Request-Method', 'POST')
      .set('Access-Control-Request-Headers', 'content-type,x-request-id,x-user-id');

    expect(res.status).toBe(204);
    expect(res.headers['access-control-allow-origin']).toBe(ALLOWED_ORIGIN);
    expect(res.headers['access-control-allow-credentials']).toBe('true');
    expect(res.headers['access-control-allow-methods']).toContain('POST');
    // The admin pages edit through PUT (settings, roles) from the web app's origin.
    expect(res.headers['access-control-allow-methods']).toContain('PUT');
    expect(res.headers['access-control-allow-methods']).toContain('OPTIONS');
    const allowedHeaders = (res.headers['access-control-allow-headers'] || '').toLowerCase();
    expect(allowedHeaders).toContain('content-type');
    expect(allowedHeaders).toContain('x-request-id');
    expect(allowedHeaders).toContain('x-user-id');
    expect(res.headers['access-control-max-age']).toBe('86400');
  });

  it('does not echo the origin back for a disallowed origin', async () => {
    const res = await request(app.getHttpServer())
      .options('/threads')
      .set('Origin', DISALLOWED_ORIGIN)
      .set('Access-Control-Request-Method', 'POST')
      .set('Access-Control-Request-Headers', 'content-type');

    // Express CORS middleware returns 204 for the OPTIONS itself but does
    // NOT include Access-Control-Allow-Origin (or echoes a different value),
    // so the browser will block the actual request.
    expect(res.headers['access-control-allow-origin']).not.toBe(DISALLOWED_ORIGIN);
  });

  it('exposes X-Request-ID on simple responses for the allowed origin', async () => {
    const res = await request(app.getHttpServer()).get('/threads').set('Origin', ALLOWED_ORIGIN);
    expect(res.status).toBe(200);
    expect(res.headers['access-control-allow-origin']).toBe(ALLOWED_ORIGIN);
    expect(exposedHeaders(res)).toContain('x-request-id');
  });

  it('lets the web app read the Retry-After of a throttled answer', async () => {
    const server = app.getHttpServer();
    const first = await request(server).get('/limited').set('Origin', ALLOWED_ORIGIN);
    expect(first.status).toBe(200);

    const res = await request(server).get('/limited').set('Origin', ALLOWED_ORIGIN);
    expect(res.status).toBe(429);
    // The header the throttler sends...
    expect(Number(res.headers['retry-after'])).toBeGreaterThan(0);
    // ...is one the browser hands to the cross-origin web app.
    expect(res.headers['access-control-allow-origin']).toBe(ALLOWED_ORIGIN);
    expect(exposedHeaders(res)).toEqual(expect.arrayContaining(['x-request-id', 'retry-after']));
  });
});
