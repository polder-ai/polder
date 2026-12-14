/**
 * Security headers of the media proxy. Media bytes come from indexed sources, so an SVG may
 * carry script: every answer (200 and 304) gets a sandboxing CSP, nosniff and CORP, and an SVG
 * is served as an attachment, so opening its URL never renders it as a document on the
 * gateway's origin.
 */

import { HttpException, Logger } from '@nestjs/common';
import type { Request, Response } from 'express';
import { QueryFailedError } from 'typeorm';

import type { AccessPolicyService } from '../access/access-policy.service';

import { errorSummary } from './error-summary';
import { MEDIA_SECURITY_HEADERS, MediaController } from './media.controller';
import { type MediaService, MediaUpstreamRejectedError } from './media.service';

const MEDIA_ID = 'b'.repeat(64);
const SVG = Buffer.from(
  '<svg xmlns="http://www.w3.org/2000/svg"><script>alert(document.cookie)</script></svg>',
  'utf-8',
);

function fakeRes(): { res: Response; headers: Map<string, string> } {
  const headers = new Map<string, string>();
  const res = {
    setHeader: jest.fn((name: string, value: string) => headers.set(name.toLowerCase(), value)),
    status: jest.fn().mockReturnThis(),
    send: jest.fn().mockReturnThis(),
    end: jest.fn().mockReturnThis(),
  };
  return { res: res as unknown as Response, headers };
}

function controller(contentType: string): MediaController {
  const service = {
    validate: jest.fn(),
    getMedia: jest.fn().mockResolvedValue({ buffer: SVG, contentType, etag: MEDIA_ID }),
  } as unknown as MediaService;
  const policy = {
    forRequest: jest.fn().mockResolvedValue({}),
    assertSource: jest.fn(),
    agentIds: () => ['confluence', 'jira', 'filesystem'],
  } as unknown as AccessPolicyService;
  return new MediaController(service, policy);
}

function req(headers: Record<string, string> = {}): Request {
  return { headers, header: () => undefined } as unknown as Request;
}

describe('MediaController security headers', () => {
  it('serves an SVG with a sandboxing CSP, nosniff, CORP, as an attachment', async () => {
    const { res, headers } = fakeRes();
    await controller('image/svg+xml').get('confluence', MEDIA_ID, undefined, req(), res);

    expect(res.status).toHaveBeenCalledWith(200);
    const csp = headers.get('content-security-policy') ?? '';
    expect(csp).toContain("default-src 'none'");
    expect(csp.split(';').map((d) => d.trim())).toContain('sandbox');
    expect(csp).not.toContain('script-src');
    expect(headers.get('x-content-type-options')).toBe('nosniff');
    expect(headers.get('cross-origin-resource-policy')).toBe('same-site');
    expect(headers.get('content-disposition')).toBe('attachment');
  });

  it('treats a parameterized SVG type the same', async () => {
    const { res, headers } = fakeRes();
    await controller('Image/SVG+XML; charset=utf-8').get(
      'confluence',
      MEDIA_ID,
      undefined,
      req(),
      res,
    );
    expect(headers.get('content-disposition')).toBe('attachment');
  });

  it('keeps raster images inline, with the same security headers', async () => {
    const { res, headers } = fakeRes();
    await controller('image/png').get('confluence', MEDIA_ID, undefined, req(), res);
    for (const [name, value] of Object.entries(MEDIA_SECURITY_HEADERS)) {
      expect(headers.get(name.toLowerCase())).toBe(value);
    }
    expect(headers.has('content-disposition')).toBe(false);
  });

  it('answers an unexpected failure with a generic 500, the detail only in the log', async () => {
    const logError = jest.spyOn(Logger.prototype, 'error').mockImplementation(() => undefined);
    const service = {
      validate: jest.fn(),
      getMedia: jest.fn().mockRejectedValue(new Error('EACCES: /srv/secret.example.test')),
    } as unknown as MediaService;
    const policy = {
      forRequest: jest.fn().mockResolvedValue({}),
      assertSource: jest.fn(),
      agentIds: () => ['confluence', 'jira', 'filesystem'],
    } as unknown as AccessPolicyService;
    const { res } = fakeRes();
    const err = await new MediaController(service, policy)
      .get('confluence', MEDIA_ID, undefined, req(), res)
      .catch((e: unknown) => e);
    expect(err).toBeInstanceOf(HttpException);
    expect((err as HttpException).getStatus()).toBe(500);
    expect(JSON.stringify((err as HttpException).getResponse())).not.toContain('secret');
    expect(logError).toHaveBeenCalledWith(expect.stringContaining('secret.example.test'));
    logError.mockRestore();
  });

  it('answers rejected upstream content with a generic 502, not the agent’s Content-Type', async () => {
    const logWarn = jest.spyOn(Logger.prototype, 'warn').mockImplementation(() => undefined);
    const service = {
      validate: jest.fn(),
      getMedia: jest
        .fn()
        .mockRejectedValue(
          new MediaUpstreamRejectedError('agent sent Content-Type text/html; charset=evil'),
        ),
    } as unknown as MediaService;
    const policy = {
      forRequest: jest.fn().mockResolvedValue({}),
      assertSource: jest.fn(),
      agentIds: () => ['confluence', 'jira', 'filesystem'],
    } as unknown as AccessPolicyService;
    const err = await new MediaController(service, policy)
      .get('confluence', MEDIA_ID, undefined, req(), fakeRes().res)
      .catch((e: unknown) => e);
    expect((err as HttpException).getStatus()).toBe(502);
    expect((err as HttpException).getResponse()).toEqual({
      statusCode: 502,
      code: 'media_source_rejected',
      message: 'The media source did not answer with a valid image.',
    });
    expect(logWarn).toHaveBeenCalledWith(expect.stringContaining('text/html'));
    logWarn.mockRestore();
  });

  it('summarizes errors for the log: name, at most 200 characters, no JSON.parse input', () => {
    expect(errorSummary(new Error('x'.repeat(500)))).toBe(`Error: ${'x'.repeat(200)}…`);
    let parseError: unknown;
    try {
      JSON.parse('{"secret": "do-not-log"');
    } catch (e) {
      parseError = e;
    }
    expect(errorSummary(parseError)).toBe('SyntaxError');
    expect(errorSummary('a string')).toBe('string');
  });

  it('summarizes a database driver error as its name and code only (#397)', () => {
    const driverError = Object.assign(
      new Error("SQLITE_CONSTRAINT: UNIQUE failed, value 'What is my secret salary?'"),
      { code: 'SQLITE_CONSTRAINT' },
    );
    const failed = new QueryFailedError(
      'INSERT INTO "messages" ("content") VALUES (?)',
      ['What is my secret salary?'],
      driverError,
    );
    expect(errorSummary(failed)).toBe('QueryFailedError (SQLITE_CONSTRAINT)');
    // By shape: another realm's error, a driver error without a code, a numeric code.
    expect(errorSummary({ name: 'QueryFailedError', message: 'near "secret": syntax error' })).toBe(
      'QueryFailedError',
    );
    expect(
      errorSummary({
        name: 'Error',
        message: 'duplicate key value: secret',
        query: 'SELECT 1',
        parameters: ['secret'],
        driverError: { code: 23505 },
      }),
    ).toBe('Error (23505)');
    // A code that is not a plain identifier stays out too.
    expect(
      errorSummary({ name: 'Error', message: 'm', driverError: { code: 'a secret code' } }),
    ).toBe('Error');
  });

  it('sends the security headers on a 304 too', async () => {
    const { res, headers } = fakeRes();
    await controller('image/svg+xml').get(
      'confluence',
      MEDIA_ID,
      undefined,
      req({ 'if-none-match': MEDIA_ID }),
      res,
    );
    expect(res.status).toHaveBeenCalledWith(304);
    expect(headers.get('content-security-policy')).toBe(
      MEDIA_SECURITY_HEADERS['Content-Security-Policy'],
    );
  });
});
