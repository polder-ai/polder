/**
 * Unit tests for HttpsEnforceMiddleware. Asserts the redirect only fires
 * when `requireHttps` is true AND the request is plaintext.
 */

import { ConfigService } from '@nestjs/config';
import type { Request, Response } from 'express';

import { HttpsEnforceMiddleware } from './https-enforce.middleware';

function cfg(requireHttps: boolean): ConfigService {
  return {
    get: (k: string) => (k === 'identity' ? { requireHttps } : undefined),
  } as unknown as ConfigService;
}

function req(opts: { proto?: string; xfp?: string; host?: string; url?: string } = {}): Request {
  return {
    protocol: opts.proto ?? 'http',
    headers: opts.xfp
      ? { 'x-forwarded-proto': opts.xfp, host: opts.host ?? 'example.com' }
      : { host: opts.host ?? 'example.com' },
    originalUrl: opts.url ?? '/api/whoami',
    url: opts.url ?? '/api/whoami',
  } as unknown as Request;
}

function res(): { res: Response; redirect: jest.Mock } {
  const redirect = jest.fn();
  return { res: { redirect } as unknown as Response, redirect };
}

describe('HttpsEnforceMiddleware', () => {
  it('passes through when requireHttps is false', () => {
    const mw = new HttpsEnforceMiddleware(cfg(false));
    const next = jest.fn();
    const r = res();
    mw.use(req({ proto: 'http' }), r.res, next);
    expect(next).toHaveBeenCalled();
    expect(r.redirect).not.toHaveBeenCalled();
  });

  it('redirects 301 to https when requireHttps is true and request is http', () => {
    const mw = new HttpsEnforceMiddleware(cfg(true));
    const next = jest.fn();
    const r = res();
    mw.use(req({ proto: 'http', host: 'example.com', url: '/x' }), r.res, next);
    expect(next).not.toHaveBeenCalled();
    expect(r.redirect).toHaveBeenCalledWith(301, 'https://example.com/x');
  });

  it('passes through when X-Forwarded-Proto=https even if req.protocol=http', () => {
    const mw = new HttpsEnforceMiddleware(cfg(true));
    const next = jest.fn();
    const r = res();
    mw.use(req({ proto: 'http', xfp: 'https' }), r.res, next);
    expect(next).toHaveBeenCalled();
    expect(r.redirect).not.toHaveBeenCalled();
  });

  it.each([
    '/admin/claim?code=v1.1.nonce.mac',
    '/admin/%63laim?x=1',
    '/api/auth/callback?code=AUTHCODE&state=s',
    '/api/x?%74oken=SECRET',
  ])('answers %s over http with a 400 that repeats nothing, never a redirect', (url) => {
    const mw = new HttpsEnforceMiddleware(cfg(true));
    const next = jest.fn();
    const redirect = jest.fn();
    const json = jest.fn();
    const status = jest.fn(() => ({ json }));
    mw.use(req({ proto: 'http', url }), { redirect, status } as unknown as Response, next);
    expect(redirect).not.toHaveBeenCalled();
    expect(next).not.toHaveBeenCalled();
    expect(status).toHaveBeenCalledWith(400);
    const body = JSON.stringify(json.mock.calls[0]);
    for (const secret of ['nonce', 'AUTHCODE', 'SECRET', 'claim']) {
      expect(body).not.toContain(secret);
    }
  });
});
