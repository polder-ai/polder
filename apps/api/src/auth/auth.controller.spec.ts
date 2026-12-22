/**
 * AuthController over HTTP (supertest), with the identity provider stubbed at
 * the KeycloakService boundary and a real SessionService/AuthGuard.
 *
 *   - /api/auth/callback: every failure is a 302 back to the web app with a
 *     fixed `?auth_error=<code>` (forbidden | failed | cancelled), the
 *     pre-auth cookie is cleared in every branch, the id_token is checked
 *     against this sign-in's nonce, and the target origin never comes from
 *     the query string (no open redirect).
 *   - /api/auth/me: the 401 keeps Nest's error shape and adds `code` and
 *     `autoLogin` (identity.keycloak.autoLogin), also when the AuthGuard
 *     throws it.
 */

import { randomBytes } from 'node:crypto';
import { Logger, type INestApplication } from '@nestjs/common';
import { ConfigService } from '@nestjs/config';
import { Test } from '@nestjs/testing';
import cookieParser from 'cookie-parser';
import request from 'supertest';

import type { KeycloakConfig } from '../config/configuration';

import { AuthController } from './auth.controller';
import { AuthGuard } from './auth.guard';
import { KEYCLOAK_CONFIG, SESSION_SECRET } from './auth.tokens';
import { KeycloakService, type KeycloakClaims } from './keycloak.service';
import { SessionService } from './session.service';
import { SESSION_COOKIE_MAX_BYTES } from './session.types';

const CFG: KeycloakConfig = {
  enabled: true,
  issuer: 'https://sso.example.test/realms/polder',
  clientId: 'polder',
  jwksUri: 'https://sso.example.test/realms/polder/protocol/openid-connect/certs',
  authorizationEndpoint: 'https://sso.example.test/realms/polder/protocol/openid-connect/auth',
  tokenEndpoint: 'https://sso.example.test/realms/polder/protocol/openid-connect/token',
  endSessionEndpoint: 'https://sso.example.test/realms/polder/protocol/openid-connect/logout',
  requiredGroup: 'Polder_Users',
  adminGroup: 'Polder_Admins',
  autoLogin: true,
  sessionCookieName: 'polder_session',
  sessionMaxAgeMs: 60_000,
  redirectUri: 'https://127.0.0.1:3000/api/auth/callback',
  postLoginRedirect: 'https://127.0.0.1:4200/',
  tokenAlgorithms: ['RS256'],
  clockToleranceSeconds: 0,
  clientSecretEnv: 'POLDER_KEYCLOAK_CLIENT_SECRET',
};

/** Where supertest's requests land: host 127.0.0.1, https per the configured redirectUri. */
const REQUEST_FE_ORIGIN = 'https://127.0.0.1:4200';

/** A sign-in flow started from another web port on the same host (the cookie wins over the request). */
const PRE_AUTH = {
  state: 'state-1',
  nonce: 'nonce-1',
  codeVerifier: 'verifier-1',
  redirectUri: 'https://127.0.0.1:3000/api/auth/callback',
  feOrigin: 'https://127.0.0.1:4443',
};

const MEMBER: KeycloakClaims = {
  sub: 'sub-1',
  preferred_username: 'test.user',
  groups: ['Polder_Users', 'Polder_Admins', 'Other_Group'],
};

const TOKENS = {
  access_token: 'access-token-secret',
  id_token: 'id-token-secret',
  expires_in: 300,
  token_type: 'Bearer',
};

function preAuthCookie(value: unknown = PRE_AUTH): string {
  const raw = typeof value === 'string' ? value : JSON.stringify(value);
  return `polder_preauth=${encodeURIComponent(raw)}`;
}

/** Set-Cookie lines of a response. */
function setCookies(res: request.Response): string[] {
  const header = res.headers['set-cookie'] as string[] | string | undefined;
  return header === undefined ? [] : Array.isArray(header) ? header : [header];
}

function clearsPreAuth(res: request.Response): boolean {
  return setCookies(res).some(
    (c) => c.startsWith('polder_preauth=;') && c.includes('Path=/api/auth') && c.includes('1970'),
  );
}

function setsSession(res: request.Response): boolean {
  return setCookies(res).some((c) => /^polder_session=[^;]+/.test(c));
}

describe('AuthController', () => {
  let app: INestApplication;
  let keycloak: {
    exchangeCode: jest.Mock;
    verifyIdToken: jest.Mock;
    verifyAccessToken: jest.Mock;
    hasRequiredGroup: jest.Mock;
    relevantGroups: jest.Mock;
    buildAuthorizationUrl: jest.Mock;
    buildLogoutUrl: jest.Mock;
  };
  let warnings: string[];

  /** Boots the controller. */
  async function boot(cfg: KeycloakConfig = CFG): Promise<void> {
    keycloak = {
      exchangeCode: jest.fn(async () => TOKENS),
      verifyIdToken: jest.fn(async () => MEMBER),
      verifyAccessToken: jest.fn(async () => MEMBER),
      hasRequiredGroup: jest.fn((c: KeycloakClaims) => c.groups.includes(cfg.requiredGroup)),
      relevantGroups: jest.fn((c: KeycloakClaims) =>
        c.groups.filter((g) => g === cfg.requiredGroup || g === cfg.adminGroup),
      ),
      buildAuthorizationUrl: jest.fn(() => `${cfg.authorizationEndpoint}?client_id=polder`),
      buildLogoutUrl: jest.fn(() => cfg.endSessionEndpoint),
    };
    const appConfig = {
      get: (key: string) =>
        ({ api: { port: 3000 }, web: { port: 4200 }, mode: 'dev' })[key as 'api' | 'web' | 'mode'],
    };
    const moduleRef = await Test.createTestingModule({
      controllers: [AuthController],
      providers: [
        { provide: KEYCLOAK_CONFIG, useValue: cfg },
        { provide: SESSION_SECRET, useValue: randomBytes(32) },
        { provide: KeycloakService, useValue: keycloak },
        { provide: ConfigService, useValue: appConfig },
        SessionService,
        AuthGuard,
      ],
    }).compile();
    app = moduleRef.createNestApplication();
    app.useLogger(false);
    app.use(cookieParser());
    await app.init();
  }

  beforeEach(() => {
    warnings = [];
    jest.spyOn(Logger.prototype, 'warn').mockImplementation((message: unknown) => {
      warnings.push(String(message));
    });
  });

  afterEach(async () => {
    jest.restoreAllMocks();
    await app?.close();
  });

  function callback(query: string, cookie: string | null = preAuthCookie()): request.Test {
    const req = request(app.getHttpServer()).get(`/api/auth/callback${query}`);
    return cookie === null ? req : req.set('Cookie', cookie);
  }

  describe('GET /api/auth/callback', () => {
    beforeEach(() => boot());

    it('signs a member in and sends them back to the web origin the flow started from', async () => {
      const res = await callback('?code=code-1&state=state-1');

      expect(res.status).toBe(302);
      expect(res.headers['location']).toBe('https://127.0.0.1:4443/');
      expect(setsSession(res)).toBe(true);
      expect(clearsPreAuth(res)).toBe(true);
      expect(keycloak.exchangeCode).toHaveBeenCalledWith(
        'code-1',
        'verifier-1',
        PRE_AUTH.redirectUri,
      );
      // The id_token must carry the nonce this sign-in sent.
      expect(keycloak.verifyIdToken).toHaveBeenCalledWith('id-token-secret', PRE_AUTH.nonce);
    });

    /** What GET /api/auth/me says for the session cookie of a sign-in. */
    async function meAfter(res: request.Response): Promise<Record<string, unknown>> {
      const cookie = setCookies(res).find((c) => c.startsWith('polder_session='));
      expect(cookie).toBeDefined();
      expect(Buffer.byteLength(cookie!.split(';')[0]!)).toBeLessThanOrEqual(
        SESSION_COOKIE_MAX_BYTES,
      );
      const me = await request(app.getHttpServer())
        .get('/api/auth/me')
        .set('Cookie', cookie!.split(';')[0]!);
      expect(me.status).toBe(200);
      return me.body as Record<string, unknown>;
    }

    it('carries the first name in the session, and says nothing without one', async () => {
      keycloak.verifyIdToken.mockResolvedValue({
        ...MEMBER,
        name: 'Anna Example',
        given_name: 'Anna',
      });
      expect(await meAfter(await callback('?code=code-1&state=state-1'))).toMatchObject({
        name: 'Anna Example',
        givenName: 'Anna',
      });

      keycloak.verifyIdToken.mockResolvedValue({ ...MEMBER, name: 'Anna Example' });
      expect(await meAfter(await callback('?code=code-1&state=state-1'))).not.toHaveProperty(
        'givenName',
      );
    });

    it('signs in without the first name when the cookie would not fit with it', async () => {
      const claims = { ...MEMBER, given_name: 'x'.repeat(40) };
      // The longest display name that still signs in without a first name.
      const cookieBytes = async (name: string): Promise<number> => {
        keycloak.verifyIdToken.mockResolvedValue({ ...MEMBER, name });
        const res = await callback('?code=code-1&state=state-1');
        const cookie = setCookies(res).find((c) => c.startsWith('polder_session='));
        return cookie === undefined ? Infinity : Buffer.byteLength(cookie.split(';')[0]!);
      };
      const base = await cookieBytes('n');
      const name = 'n'.repeat(Math.floor(((SESSION_COOKIE_MAX_BYTES - base) * 3) / 4) - 8);
      expect(await cookieBytes(name)).toBeLessThanOrEqual(SESSION_COOKIE_MAX_BYTES);

      keycloak.verifyIdToken.mockResolvedValue({ ...claims, name });
      const me = await meAfter(await callback('?code=code-1&state=state-1'));
      expect(me['name']).toBe(name);
      expect(me).not.toHaveProperty('givenName');
    });

    it('sends a user outside requiredGroup to ?auth_error=forbidden without a session', async () => {
      keycloak.verifyIdToken.mockResolvedValue({ ...MEMBER, groups: ['Other_Group'] });

      const res = await callback('?code=code-1&state=state-1');

      expect(res.status).toBe(302);
      expect(res.headers['location']).toBe('https://127.0.0.1:4443/?auth_error=forbidden');
      expect(setsSession(res)).toBe(false);
      expect(clearsPreAuth(res)).toBe(true);
      expect(warnings.join('\n')).toContain('test.user');
      // No token material in the log line.
      expect(warnings.join('\n')).not.toMatch(/token-secret/);
    });

    it.each([
      ['access_denied', 'cancelled'],
      ['login_required', 'failed'],
      ['temporarily_unavailable', 'failed'],
    ])('maps provider error=%s to auth_error=%s', async (kcError, code) => {
      const res = await callback(`?error=${kcError}&error_description=nope&state=state-1`);

      expect(res.status).toBe(302);
      expect(res.headers['location']).toBe(`https://127.0.0.1:4443/?auth_error=${code}`);
      expect(clearsPreAuth(res)).toBe(true);
      expect(keycloak.exchangeCode).not.toHaveBeenCalled();
    });

    it('keeps a garbled provider error out of the log line', async () => {
      const res = await callback(`?error=${encodeURIComponent('x\nFAKE LOG LINE')}`);

      expect(res.headers['location']).toBe('https://127.0.0.1:4443/?auth_error=failed');
      expect(warnings.join('\n')).not.toContain('FAKE LOG LINE');
    });

    it.each([
      ['no code', '?state=state-1'],
      ['no state', '?code=code-1'],
      ['empty code', '?code=&state=state-1'],
    ])('fails on %s', async (_label, query) => {
      const res = await callback(query);

      expect(res.headers['location']).toBe('https://127.0.0.1:4443/?auth_error=failed');
      expect(clearsPreAuth(res)).toBe(true);
      expect(keycloak.exchangeCode).not.toHaveBeenCalled();
    });

    it('fails without a pre-auth cookie and falls back to the request-derived web origin', async () => {
      const res = await callback('?code=code-1&state=state-1', null);

      expect(res.status).toBe(302);
      expect(res.headers['location']).toBe(`${REQUEST_FE_ORIGIN}/?auth_error=failed`);
      expect(clearsPreAuth(res)).toBe(true);
      expect(keycloak.exchangeCode).not.toHaveBeenCalled();
    });

    it.each([
      ['not JSON', 'not-json{'],
      ['JSON null', 'null'],
      ['missing fields', JSON.stringify({ state: 'state-1' })],
    ])('fails on a malformed pre-auth cookie (%s)', async (_label, raw) => {
      const res = await callback('?code=code-1&state=state-1', preAuthCookie(raw));

      expect(res.headers['location']).toBe(`${REQUEST_FE_ORIGIN}/?auth_error=failed`);
      expect(clearsPreAuth(res)).toBe(true);
      expect(keycloak.exchangeCode).not.toHaveBeenCalled();
    });

    it('fails on a state mismatch', async () => {
      const res = await callback('?code=code-1&state=someone-elses-state');

      expect(res.headers['location']).toBe('https://127.0.0.1:4443/?auth_error=failed');
      expect(setsSession(res)).toBe(false);
      expect(keycloak.exchangeCode).not.toHaveBeenCalled();
    });

    it('fails when the code exchange fails', async () => {
      keycloak.exchangeCode.mockRejectedValue(
        new Error('token exchange failed: HTTP 400 invalid_grant'),
      );

      const res = await callback('?code=code-1&state=state-1');

      expect(res.headers['location']).toBe('https://127.0.0.1:4443/?auth_error=failed');
      expect(setsSession(res)).toBe(false);
      expect(clearsPreAuth(res)).toBe(true);
    });

    it('fails when the id_token nonce does not match this sign-in', async () => {
      keycloak.verifyIdToken.mockRejectedValue(
        new Error('id_token nonce does not match this sign-in'),
      );

      const res = await callback('?code=code-1&state=state-1');

      expect(res.headers['location']).toBe('https://127.0.0.1:4443/?auth_error=failed');
      expect(setsSession(res)).toBe(false);
      expect(warnings.join('\n')).toContain('nonce');
    });

    it('fails when the id_token does not verify', async () => {
      keycloak.verifyIdToken.mockRejectedValue(new Error('signature verification failed'));

      const res = await callback('?code=code-1&state=state-1');

      expect(res.headers['location']).toBe('https://127.0.0.1:4443/?auth_error=failed');
      expect(setsSession(res)).toBe(false);
      expect(warnings.join('\n')).not.toMatch(/token-secret/);
    });

    describe('no open redirect', () => {
      it('ignores redirect-like query parameters', async () => {
        const evil = encodeURIComponent('https://evil.example');
        const res = await callback(
          `?error=access_denied&redirect_uri=${evil}&feOrigin=${evil}&post_login_redirect=${evil}&next=${evil}`,
        );

        expect(res.headers['location']).toBe('https://127.0.0.1:4443/?auth_error=cancelled');
      });

      it.each([
        ['another host', 'https://evil.example'],
        ['a protocol-relative URL', '//evil.example'],
        ['a javascript: URL', 'javascript:alert(1)'],
        ['a sibling subdomain', 'https://127.0.0.1.evil.example:4200'],
      ])('does not trust a pre-auth feOrigin on %s', async (_label, feOrigin) => {
        const cookie = preAuthCookie({ ...PRE_AUTH, feOrigin });

        const failed = await callback('?error=access_denied', cookie);
        expect(failed.headers['location']).toBe(`${REQUEST_FE_ORIGIN}/?auth_error=cancelled`);

        const ok = await callback('?code=code-1&state=state-1', cookie);
        expect(ok.headers['location']).toBe(`${REQUEST_FE_ORIGIN}/`);
      });

      it('drops a path or query smuggled into the pre-auth feOrigin', async () => {
        const cookie = preAuthCookie({ ...PRE_AUTH, feOrigin: 'https://127.0.0.1:4443/x?y=1' });

        const res = await callback('?error=access_denied', cookie);

        expect(res.headers['location']).toBe('https://127.0.0.1:4443/?auth_error=cancelled');
      });
    });
  });

  describe('GET /api/auth/me', () => {
    it('adds code and autoLogin to the 401 body and keeps Nest’s error shape', async () => {
      await boot();

      const res = await request(app.getHttpServer()).get('/api/auth/me');

      expect(res.status).toBe(401);
      expect(res.body).toEqual({
        statusCode: 401,
        message: 'No session cookie',
        error: 'Unauthorized',
        code: 'session_missing',
        autoLogin: true,
      });
    });

    it('reports autoLogin: false when the config switches it off', async () => {
      await boot({ ...CFG, autoLogin: false });

      const res = await request(app.getHttpServer())
        .get('/api/auth/me')
        .set('Cookie', 'polder_session=not-a-jwt');

      expect(res.status).toBe(401);
      expect(res.body).toMatchObject({
        statusCode: 401,
        code: 'session_invalid',
        autoLogin: false,
      });
    });

    it('answers a valid session as before, without autoLogin', async () => {
      await boot();
      const token = await app
        .get(SessionService)
        .sign(
          { sub: 'sub-1', username: 'test.user', authorized: true, groups: ['Polder_Admins'] },
          60_000,
        );

      const res = await request(app.getHttpServer())
        .get('/api/auth/me')
        .set('Cookie', `polder_session=${token}`);

      expect(res.status).toBe(200);
      expect(res.body).toEqual({
        sub: 'sub-1',
        username: 'test.user',
        authorized: true,
        admin: true,
      });
    });
  });
});
