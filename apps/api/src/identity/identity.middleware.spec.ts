/**
 * Unit tests for IdentityMiddleware. Drives synthetic Express request /
 * response objects so we can assert the cookie flags, header conflict
 * resolution and the lazy user upsert without booting Nest.
 */

import { ConfigService } from '@nestjs/config';
import type { Request, Response, NextFunction } from 'express';
import { Repository } from 'typeorm';

import { IdentityMiddleware } from './identity.middleware';
import { UserEntity } from '../persistence/entities/user.entity';
import type { IdentityConfig } from '../config/configuration';

function makeReq(opts: { cookieValue?: string; headerValue?: string } = {}): Request {
  const cookies: Record<string, string> = {};
  if (opts.cookieValue) cookies['polder_uid'] = opts.cookieValue;
  const headers: Record<string, string | string[] | undefined> = {};
  if (opts.headerValue) headers['x-user-id'] = opts.headerValue;
  return {
    cookies,
    headers,
    method: 'GET',
    url: '/api/whoami',
  } as unknown as Request;
}

function makeRes(): { res: Response; setCookie: jest.Mock; locals: Record<string, unknown> } {
  const setCookie = jest.fn();
  const locals: Record<string, unknown> = {};
  const res = {
    setHeader: setCookie,
    locals,
  } as unknown as Response;
  return { res, setCookie, locals };
}

function makeUsersRepo(): {
  repo: Repository<UserEntity>;
  insert: jest.Mock;
  findOne: jest.Mock;
  update: jest.Mock;
} {
  const insert = jest.fn().mockResolvedValue(undefined);
  const findOne = jest.fn().mockResolvedValue(undefined);
  const update = jest.fn().mockResolvedValue(undefined);
  const repo = { insert, findOne, update } as unknown as Repository<UserEntity>;
  return { repo, insert, findOne, update };
}

function makeCfg(overrides?: Partial<IdentityConfig>): ConfigService {
  const identity: IdentityConfig = {
    cookieName: 'polder_uid',
    cookieMaxAgeMs: 31_536_000_000,
    requireHttps: false,
    ...overrides,
  };
  return {
    get: (k: string) => (k === 'identity' ? identity : undefined),
  } as unknown as ConfigService;
}

const VALID_UUID = '12345678-1234-1234-1234-123456789012';
const OTHER_UUID = '99999999-1234-1234-1234-123456789012';

describe('IdentityMiddleware', () => {
  it('mints a UUID + sets HttpOnly+SameSite=Strict cookie when no identity present', async () => {
    const { repo } = makeUsersRepo();
    const mw = new IdentityMiddleware(makeCfg(), repo);
    const req = makeReq();
    const { res, setCookie, locals } = makeRes();
    const next: NextFunction = jest.fn();

    await mw.use(req, res, next);

    expect(next).toHaveBeenCalled();
    expect((req as Request & { userId: string }).userId).toMatch(/^[0-9a-f-]{36}$/);
    const setCookieCall = setCookie.mock.calls.find((c) => c[0] === 'Set-Cookie');
    expect(setCookieCall).toBeDefined();
    const cookieHeader = setCookieCall![1] as string;
    expect(cookieHeader).toContain('HttpOnly');
    expect(cookieHeader).toContain('SameSite=Strict');
    expect(cookieHeader).toContain('Path=/');
    expect(cookieHeader).not.toContain('Secure');
    expect(locals['newIdentity']).toBe(true);
  });

  it('reuses an existing cookie value', async () => {
    const { repo, findOne } = makeUsersRepo();
    findOne.mockResolvedValue({ id: VALID_UUID, createdAt: 0, lastSeenAt: Date.now() });
    const mw = new IdentityMiddleware(makeCfg(), repo);
    const req = makeReq({ cookieValue: VALID_UUID });
    const { res, locals } = makeRes();
    const next: NextFunction = jest.fn();

    await mw.use(req, res, next);

    expect((req as Request & { userId: string }).userId).toBe(VALID_UUID);
    expect(locals['newIdentity']).toBeUndefined();
  });

  it('on cookie/header mismatch the cookie wins and a WARN is logged', async () => {
    const { repo, findOne } = makeUsersRepo();
    findOne.mockResolvedValue({ id: VALID_UUID, createdAt: 0, lastSeenAt: Date.now() });
    const mw = new IdentityMiddleware(makeCfg(), repo);
    const warnSpy = jest.spyOn(
      (mw as unknown as { logger: { warn: (m: string) => void } }).logger,
      'warn',
    );
    const req = makeReq({ cookieValue: VALID_UUID, headerValue: OTHER_UUID });
    const { res } = makeRes();
    const next: NextFunction = jest.fn();

    await mw.use(req, res, next);
    expect((req as Request & { userId: string }).userId).toBe(VALID_UUID);
    expect(warnSpy).toHaveBeenCalled();
    expect(warnSpy.mock.calls[0][0]).toMatch(/cookie wins/i);
    expect(warnSpy.mock.calls[0][0]).not.toContain(VALID_UUID);
    expect(warnSpy.mock.calls[0][0]).not.toContain(OTHER_UUID);
  });

  it('appends Secure when requireHttps=true', async () => {
    const { repo } = makeUsersRepo();
    const mw = new IdentityMiddleware(makeCfg({ requireHttps: true }), repo);
    const req = makeReq();
    const { res, setCookie } = makeRes();
    await mw.use(req, res, jest.fn());
    const cookieHeader = setCookie.mock.calls.find((c) => c[0] === 'Set-Cookie')![1] as string;
    expect(cookieHeader).toContain('Secure');
  });
});
