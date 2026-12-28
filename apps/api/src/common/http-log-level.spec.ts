/**
 * Tests for httpLogLevel: the gateway's health probes must not drown `polder logs`.
 *
 * These drive a REAL pino-http instance (the production redact paths and serializers, an
 * in-memory stream) behind node:http, so a regression in how the option is wired shows up here,
 * not only in the function's return value.
 */

import { createServer, type IncomingMessage, type Server, type ServerResponse } from 'node:http';
import { Writable } from 'node:stream';

import pinoHttp from 'pino-http';
import request from 'supertest';

import { httpLogLevel } from './http-log-level';
import {
  LOG_REDACT_CENSOR,
  LOG_REDACT_PATHS,
  redactRequestForLog,
  redactResponseForLog,
} from './log-redact';

interface LogLine {
  level: number;
  msg?: string;
  req?: { url?: string; headers?: Record<string, unknown> };
}

const LEVEL_DEBUG = 20;
const LEVEL_INFO = 30;

/** A server that logs through pino-http at `level` and answers `statusFor(url)`. */
function startServer(
  level: string,
  statusFor: (url: string) => number = () => 200,
): { server: Server; lines: LogLine[] } {
  const lines: LogLine[] = [];
  const stream = new Writable({
    write(chunk: Buffer, _enc, done) {
      for (const text of chunk.toString().split('\n')) {
        if (text.trim() !== '') lines.push(JSON.parse(text) as LogLine);
      }
      done();
    },
  });
  const logger = pinoHttp(
    {
      level,
      customLogLevel: httpLogLevel,
      redact: { paths: [...LOG_REDACT_PATHS], censor: LOG_REDACT_CENSOR },
      serializers: { req: redactRequestForLog, res: redactResponseForLog },
    },
    stream,
  );
  const server = createServer((req: IncomingMessage, res: ServerResponse) => {
    logger(req, res);
    res.statusCode = statusFor(req.url ?? '');
    res.end('{}');
  });
  return { server, lines };
}

/**
 * The per-request lines for `url`: pino-http words a finished request "request completed" and a
 * failed one (5xx) "request errored", so match on the request, not the message.
 */
function completedFor(lines: LogLine[], url: string): LogLine[] {
  return lines.filter((l) => l.msg?.startsWith('request ') === true && l.req?.url === url);
}

describe('httpLogLevel through a real pino-http instance', () => {
  describe('at info level', () => {
    it.each(['/healthz', '/healthz?x=1', '/healthz/', '/HEALTHZ'])(
      'does not log a successful GET %s',
      async (url) => {
        const { server, lines } = startServer('info');
        await request(server).get(url).expect(200);
        expect(lines.filter((l) => l.msg?.startsWith('request ') === true)).toHaveLength(0);
      },
    );

    it('does not log a successful HEAD /healthz', async () => {
      const { server, lines } = startServer('info');
      await request(server).head('/healthz').expect(200);
      expect(lines.filter((l) => l.msg?.startsWith('request ') === true)).toHaveLength(0);
    });

    it('still logs an ordinary request at info', async () => {
      const { server, lines } = startServer('info');
      await request(server).get('/api/threads').expect(200);
      const done = completedFor(lines, '/api/threads');
      expect(done).toHaveLength(1);
      expect(done[0]?.level).toBe(LEVEL_INFO);
    });

    it.each([301, 403, 503])(
      'still logs a /healthz probe that answers %i at info',
      async (status) => {
        const { server, lines } = startServer('info', () => status);
        await request(server).get('/healthz').expect(status);
        const done = completedFor(lines, '/healthz');
        expect(done).toHaveLength(1);
        expect(done[0]?.level).toBe(LEVEL_INFO);
      },
    );

    it('does not log who rated an answer, unless it failed', async () => {
      const url = '/api/threads/t-1/messages/m-1/feedback';
      const { server, lines } = startServer('info');
      await request(server).put(url).expect(200);
      await request(server).delete(url).expect(200);
      expect(completedFor(lines, url)).toHaveLength(0);

      const failing = startServer('info', () => 409);
      await request(failing.server).put(url).expect(409);
      expect(completedFor(failing.lines, url)).toHaveLength(1);

      await request(server).get('/api/feedback').expect(200);
      expect(completedFor(lines, '/api/feedback')).toHaveLength(1);
    });

    it('still logs a non-GET request to /healthz', async () => {
      const { server, lines } = startServer('info');
      await request(server).post('/healthz').expect(200);
      expect(completedFor(lines, '/healthz')).toHaveLength(1);
    });

    it.each(['/healthzz', '/api/healthz', '/healthz-extra', '/x/healthz'])(
      'still logs GET %s: only the exact health path is quiet',
      async (url) => {
        const { server, lines } = startServer('info');
        await request(server).get(url).expect(200);
        const done = completedFor(lines, url);
        expect(done).toHaveLength(1);
        expect(done[0]?.level).toBe(LEVEL_INFO);
      },
    );
  });

  describe('after a router rewrote req.url', () => {
    const probe = (originalUrl: string, url: string) =>
      httpLogLevel(
        { method: 'GET', originalUrl, url } as unknown as IncomingMessage,
        { statusCode: 200 } as ServerResponse,
      );

    it('judges the original path, not the rewritten one', () => {
      expect(probe('/healthz', '/')).toBe('debug');
      expect(probe('/api/healthz', '/healthz')).toBe('info');
    });
  });

  describe('at debug level', () => {
    it('logs a successful GET /healthz at debug', async () => {
      const { server, lines } = startServer('debug');
      await request(server).get('/healthz').expect(200);
      const done = completedFor(lines, '/healthz');
      expect(done).toHaveLength(1);
      expect(done[0]?.level).toBe(LEVEL_DEBUG);
    });
  });
});
