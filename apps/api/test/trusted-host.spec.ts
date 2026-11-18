/**
 * DNS rebinding and cross-site writes (#53): TrustedHostMiddleware on every gateway route.
 *
 * Boots a minimal Nest application with stand-ins for gateway routes (`POST /api/ask`,
 * `GET /api/media/...`, `GET /admin/claim`, `GET /healthz`) and the middleware mounted the way
 * AppModule mounts it (`forRoutes('*')`). Asserts that:
 *   - a Host other than the gateway on loopback gets 403 `untrusted_request`, on reads too;
 *   - a write with a foreign Origin is refused, a read with one is not;
 *   - the `ng serve` dev server's origin is accepted only while the gateway serves no web build;
 *   - with OIDC the public host is accepted, and on a network bind any Host (Origin still checked).
 * The last block checks that AppModule mounts the middleware before IdentityMiddleware.
 */

import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

import {
  Body,
  Controller,
  Get,
  type INestApplication,
  type MiddlewareConsumer,
  Module,
  type NestModule,
  Param,
  Post,
} from '@nestjs/common';
import { ConfigModule } from '@nestjs/config';
import { NestFactory } from '@nestjs/core';
import request from 'supertest';

import { TrustedHostMiddleware } from '../src/common/trusted-host.middleware';

@Controller()
class GatewayStub {
  @Post('api/ask')
  ask(@Body() body: unknown): { answer: string; body: unknown } {
    return { answer: 'from the documents', body };
  }

  @Get('api/media/:source/:id')
  media(@Param('id') id: string): { id: string } {
    return { id };
  }

  @Get('admin/claim')
  claim(): { claimed: true } {
    return { claimed: true };
  }

  @Get('healthz')
  health(): { status: 'ok' } {
    return { status: 'ok' };
  }
}

interface Options {
  host?: string;
  webRoot?: string;
  oidc?: boolean;
  publicUrl?: string;
}

async function boot(opts: Options = {}): Promise<INestApplication> {
  const config = {
    api: {
      host: opts.host ?? '127.0.0.1',
      port: 3000,
      corsOrigins: ['http://127.0.0.1:4200'],
      webRoot: opts.webRoot ?? join(tmpdir(), 'polder-no-web-build-here'),
      ...(opts.publicUrl ? { publicUrl: opts.publicUrl } : {}),
    },
    identity: opts.oidc ? { keycloak: { enabled: true } } : { allowAnonymousIdentity: true },
  };
  @Module({
    imports: [ConfigModule.forRoot({ ignoreEnvFile: true, load: [() => config] })],
    controllers: [GatewayStub],
  })
  class StubModule implements NestModule {
    configure(consumer: MiddlewareConsumer): void {
      consumer.apply(TrustedHostMiddleware).forRoutes('*');
    }
  }
  const app = await NestFactory.create(StubModule, { logger: false });
  await app.init();
  return app;
}

const LOOPBACK = '127.0.0.1:3000';
const EVIL = 'evil.example:3000';

function expectRefused(res: request.Response): void {
  expect(res.status).toBe(403);
  expect(res.body).toMatchObject({ statusCode: 403, code: 'untrusted_request' });
  expect(JSON.stringify(res.body)).not.toContain('from the documents');
}

describe('TrustedHostMiddleware (single-user, the default)', () => {
  let app: INestApplication;

  beforeAll(async () => {
    app = await boot();
  });

  afterAll(async () => {
    await app.close();
  });

  const http = () => request(app.getHttpServer());

  it.each([LOOPBACK, 'localhost:3000', '[::1]:3000'])(
    'answers a request with Host %s',
    async (host) => {
      const res = await http().post('/api/ask').set('Host', host).send({ question: 'q' });
      expect(res.status).toBe(201);
      expect(res.body.answer).toBe('from the documents');
    },
  );

  it.each([
    ['POST', '/api/ask'],
    ['GET', '/api/media/filesystem/abc'],
    ['GET', '/admin/claim'],
    ['GET', '/API/media/filesystem/abc'],
    ['GET', '/healthz'],
  ])('refuses %s %s with a rebound Host', async (method, path) => {
    const req = method === 'POST' ? http().post(path).send({ question: 'q' }) : http().get(path);
    expectRefused(await req.set('Host', EVIL));
  });

  it.each([['127.0.0.1:3001'], ['127.0.0.1.evil.example:3000'], ['192.0.2.10:3000']])(
    'refuses Host %s',
    async (host) => {
      expectRefused(await http().get('/api/media/filesystem/abc').set('Host', host));
    },
  );

  it('refuses a write from a foreign Origin, and from a null Origin', async () => {
    for (const origin of ['https://evil.example', 'null']) {
      const res = await http()
        .post('/api/ask')
        .set('Host', LOOPBACK)
        .set('Origin', origin)
        .send({ question: 'q' });
      expectRefused(res);
    }
  });

  it('accepts a write from its own origin, and from the dev server while it serves no build', async () => {
    for (const origin of ['http://127.0.0.1:3000', 'http://127.0.0.1:4200']) {
      const res = await http()
        .post('/api/ask')
        .set('Host', LOOPBACK)
        .set('Origin', origin)
        .send({ question: 'q' });
      expect(res.status).toBe(201);
    }
  });

  it('does not check the Origin of a read', async () => {
    const res = await http()
      .get('/api/media/filesystem/abc')
      .set('Host', LOOPBACK)
      .set('Origin', 'https://evil.example');
    expect(res.status).toBe(200);
  });
});

describe('TrustedHostMiddleware with a web build', () => {
  let dir: string;
  let app: INestApplication;

  beforeAll(async () => {
    dir = mkdtempSync(join(tmpdir(), 'polder-trusted-host-'));
    mkdirSync(join(dir, 'browser'));
    writeFileSync(join(dir, 'browser', 'index.html'), '<!doctype html>');
    app = await boot({ webRoot: join(dir, 'browser') });
  });

  afterAll(async () => {
    await app.close();
    rmSync(dir, { recursive: true, force: true });
  });

  it('accepts api.corsOrigins only while the gateway serves no web build', async () => {
    const res = await request(app.getHttpServer())
      .post('/api/ask')
      .set('Host', LOOPBACK)
      .set('Origin', 'http://127.0.0.1:4200')
      .send({ question: 'q' });
    expectRefused(res);
  });
});

describe('TrustedHostMiddleware with OIDC sign-in', () => {
  it('accepts the public host behind the reverse proxy, and still refuses another', async () => {
    const app = await boot({ oidc: true, publicUrl: 'https://polder.example.test' });
    try {
      const ok = await request(app.getHttpServer())
        .post('/api/ask')
        .set('Host', 'polder.example.test')
        .set('X-Forwarded-Proto', 'https')
        .send({ question: 'q' });
      expect(ok.status).toBe(201);
      expectRefused(
        await request(app.getHttpServer()).get('/api/media/filesystem/abc').set('Host', EVIL),
      );
    } finally {
      await app.close();
    }
  });

  it('accepts any Host on a network bind, but not a foreign Origin on a write', async () => {
    const app = await boot({ oidc: true, host: '0.0.0.0' });
    try {
      const ok = await request(app.getHttpServer())
        .get('/api/media/filesystem/abc')
        .set('Host', 'polder-host.example.test:3000');
      expect(ok.status).toBe(200);
      const res = await request(app.getHttpServer())
        .post('/api/ask')
        .set('Host', 'polder-host.example.test:3000')
        .set('Origin', 'https://evil.example')
        .send({ question: 'q' });
      expectRefused(res);
    } finally {
      await app.close();
    }
  });
});

describe('AppModule', () => {
  it('mounts TrustedHostMiddleware on every route, before IdentityMiddleware', () => {
    const dir = mkdtempSync(join(tmpdir(), 'polder-app-module-'));
    const config = join(dir, 'polder.yaml');
    writeFileSync(config, 'identity: {allowAnonymousIdentity: true}\n');
    const saved = process.env['POLDER_CONFIG'];
    process.env['POLDER_CONFIG'] = config;
    try {
      jest.isolateModules(() => {
        const { AppModule } = require('../src/app.module') as typeof import('../src/app.module');
        const identity =
          require('../src/identity/identity.middleware') as typeof import('../src/identity/identity.middleware');
        const trusted =
          require('../src/common/trusted-host.middleware') as typeof import('../src/common/trusted-host.middleware');
        const applied: unknown[] = [];
        const routes: unknown[] = [];
        const consumer = {
          apply: (...middleware: unknown[]) => {
            applied.push(...middleware);
            return { forRoutes: (...r: unknown[]) => (routes.push(...r), consumer) };
          },
        };
        new AppModule().configure(consumer as unknown as MiddlewareConsumer);

        const at = applied.indexOf(trusted.TrustedHostMiddleware);
        expect(at).toBeGreaterThanOrEqual(0);
        expect(at).toBeLessThan(applied.indexOf(identity.IdentityMiddleware));
        expect(routes).toEqual(['*']);
      });
    } finally {
      if (saved === undefined) delete process.env['POLDER_CONFIG'];
      else process.env['POLDER_CONFIG'] = saved;
      rmSync(dir, { recursive: true, force: true });
    }
  });
});
