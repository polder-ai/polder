/**
 * The sign-in callback with roles and permissions, over HTTP (supertest)
 * with the real SessionService, AuthGuard, KeycloakService group filtering
 * and AccessPolicyService on an in-memory database. Only the token exchange
 * and verification are stubbed.
 *
 *   - admission matrix with test accounts, per flag and admission mode;
 *   - the cookie holds only groups of the bound set, in their bound spelling,
 *     and `accessSchema: 1` only with the flag on;
 *   - an oversized cookie fails the sign-in (`failed` + error log) instead of
 *     dropping groups; an unreadable policy fails it too, except for an admin
 *     (break-glass);
 *   - the minted session passes the AuthGuard; a pre-RBAC one gets a 401.
 *
 * The pre-RBAC behavior itself is covered, unchanged, by auth.controller.spec.ts.
 */

import { randomBytes } from 'node:crypto';
import { Logger, type INestApplication } from '@nestjs/common';
import { ConfigService } from '@nestjs/config';
import { Test } from '@nestjs/testing';
import cookieParser from 'cookie-parser';
import request from 'supertest';

import { AccessPolicyService } from '../access/access-policy.service';
import { ACCESS_SETTINGS } from '../access/access.settings';
import {
  ACTOR,
  ADMIN_GROUP,
  CUSTOM_GROUP,
  REQUIRED_GROUP,
  ROLE_GROUP_PREFIXES,
  accessHarness,
  customRole,
  testSettings,
  type AccessHarness,
} from '../access/access.test-utils';
import type { AccessConfig, KeycloakConfig } from '../config/configuration';

import { AuthController } from './auth.controller';
import { AuthGuard } from './auth.guard';
import { KEYCLOAK_CONFIG, SESSION_SECRET } from './auth.tokens';
import { KeycloakService, type KeycloakClaims } from './keycloak.service';
import { SessionService } from './session.service';
import {
  SESSION_ACCESS_SCHEMA,
  SESSION_COOKIE_MAX_BYTES,
  type SessionPayload,
} from './session.types';

const SECRET_ENV = 'POLDER_KEYCLOAK_CLIENT_SECRET_ACCESS_SPEC';

const CFG: KeycloakConfig = {
  enabled: true,
  issuer: 'https://sso.example.test/realms/polder',
  clientId: 'polder',
  jwksUri: 'https://sso.example.test/realms/polder/protocol/openid-connect/certs',
  authorizationEndpoint: 'https://sso.example.test/realms/polder/protocol/openid-connect/auth',
  tokenEndpoint: 'https://sso.example.test/realms/polder/protocol/openid-connect/token',
  endSessionEndpoint: 'https://sso.example.test/realms/polder/protocol/openid-connect/logout',
  requiredGroup: REQUIRED_GROUP,
  adminGroup: ADMIN_GROUP,
  autoLogin: true,
  sessionCookieName: 'polder_session',
  sessionMaxAgeMs: 60_000,
  redirectUri: 'https://127.0.0.1:3000/api/auth/callback',
  postLoginRedirect: 'https://127.0.0.1:4200/',
  tokenAlgorithms: ['RS256'],
  clockToleranceSeconds: 0,
  clientSecretEnv: SECRET_ENV,
};

const PRE_AUTH = {
  state: 'state-1',
  nonce: 'nonce-1',
  codeVerifier: 'verifier-1',
  redirectUri: 'https://127.0.0.1:3000/api/auth/callback',
  feOrigin: 'https://127.0.0.1:4443',
};
const HOME = 'https://127.0.0.1:4443/';

/** The two role-group prefixes of testSettings(); CUSTOM_GROUP starts with the second one. */
const [APP_PREFIX, TEAM_PREFIX] = ROLE_GROUP_PREFIXES;
/** Another custom-role group. */
const QUALITY_GROUP = `${TEAM_PREFIX}Quality`;
/** Directory noise around the relevant groups: unbound, also when a prefix matches. */
const NOISE = ['domain-users', `${TEAM_PREFIX}Other`, `${APP_PREFIX}Other`];
const ACCOUNTS: Record<string, string[]> = {
  't-admin': [ADMIN_GROUP, ...NOISE],
  't-user': [REQUIRED_GROUP, ...NOISE],
  't-finance': [CUSTOM_GROUP, ...NOISE],
  't-finance-user': [CUSTOM_GROUP, ...NOISE, REQUIRED_GROUP],
  't-none': NOISE,
};

describe('AuthController: roles and permissions at sign-in', () => {
  let app: INestApplication;
  let h: AccessHarness;
  let keycloak: KeycloakService;
  let claims: KeycloakClaims;
  let logs: { warn: string[]; error: string[] };

  beforeAll(() => {
    process.env[SECRET_ENV] = 'spec-only-placeholder';
  });
  afterAll(() => {
    delete process.env[SECRET_ENV];
  });

  beforeEach(() => {
    logs = { warn: [], error: [] };
    jest.spyOn(Logger.prototype, 'log').mockImplementation(() => undefined);
    jest.spyOn(Logger.prototype, 'debug').mockImplementation(() => undefined);
    for (const level of ['warn', 'error'] as const) {
      jest.spyOn(Logger.prototype, level).mockImplementation((...args: unknown[]) => {
        logs[level].push(String(args[0]));
      });
    }
  });

  afterEach(async () => {
    jest.restoreAllMocks();
    await app?.close();
    if (h?.ds.isInitialized) await h.ds.destroy();
  });

  /** Boots the controller on a seeded policy with the CUSTOM_GROUP role (filesystem only). */
  async function boot(access: Partial<AccessConfig> = {}, harness?: AccessHarness): Promise<void> {
    h = harness ?? (await accessHarness(testSettings({ access })));
    if (!harness) await h.policy.createRole(customRole(), ACTOR);
    keycloak = new KeycloakService(CFG);
    claims = { sub: 'sub-1', preferred_username: 'test.user', groups: [] };
    jest.spyOn(keycloak, 'exchangeCode').mockResolvedValue({
      access_token: 'access-token-secret',
      id_token: 'id-token-secret',
      expires_in: 300,
      token_type: 'Bearer',
    });
    jest.spyOn(keycloak, 'verifyIdToken').mockImplementation(async () => claims);
    const appConfig = {
      get: (key: string) =>
        ({ api: { port: 3000 }, web: { port: 4200 }, mode: 'dev' })[key as 'api' | 'web' | 'mode'],
    };
    const moduleRef = await Test.createTestingModule({
      controllers: [AuthController],
      providers: [
        { provide: KEYCLOAK_CONFIG, useValue: CFG },
        { provide: SESSION_SECRET, useValue: randomBytes(32) },
        { provide: KeycloakService, useValue: keycloak },
        { provide: ConfigService, useValue: appConfig },
        { provide: AccessPolicyService, useValue: h.policy },
        { provide: ACCESS_SETTINGS, useValue: h.settings },
        SessionService,
        AuthGuard,
      ],
    }).compile();
    app = moduleRef.createNestApplication();
    app.useLogger(false);
    app.use(cookieParser());
    await app.init();
  }

  /** Runs the callback for a user with these claim groups. */
  async function login(
    groups: string[],
  ): Promise<{ location: string; cookie?: string; session?: SessionPayload }> {
    claims = { ...claims, groups };
    const res = await request(app.getHttpServer())
      .get('/api/auth/callback?code=code-1&state=state-1')
      .set('Cookie', `polder_preauth=${encodeURIComponent(JSON.stringify(PRE_AUTH))}`);
    expect(res.status).toBe(302);
    const header = res.headers['set-cookie'] as string[] | string | undefined;
    const lines = header === undefined ? [] : Array.isArray(header) ? header : [header];
    const cookie = lines.find((c) => /^polder_session=[^;]+/.test(c))?.split(';')[0];
    const session = cookie
      ? ((await app.get(SessionService).verify(cookie.slice('polder_session='.length))) ??
        undefined)
      : undefined;
    return { location: res.headers['location'] as string, cookie, session };
  }

  describe('flag on, admission requiredGroupOrRole', () => {
    beforeEach(() => boot({ enabled: true }));

    it.each([
      ['t-admin', [ADMIN_GROUP]],
      ['t-user', [REQUIRED_GROUP]],
      ['t-finance', [CUSTOM_GROUP]],
      ['t-finance-user', [CUSTOM_GROUP, REQUIRED_GROUP]],
    ])('admits %s; the cookie carries only %j and accessSchema 1', async (account, expected) => {
      const { location, session } = await login(ACCOUNTS[account]);

      expect(location).toBe(HOME);
      expect(session).toMatchObject({
        sub: 'sub-1',
        authorized: true,
        accessSchema: SESSION_ACCESS_SCHEMA,
      });
      expect(session?.groups).toEqual(expected);
    });

    it('refuses t-none: forbidden, no session', async () => {
      const { location, session } = await login(ACCOUNTS['t-none']);

      expect(location).toBe(`${HOME}?auth_error=forbidden`);
      expect(session).toBeUndefined();
      expect(logs.warn.join('\n')).toContain('test.user');
      expect(logs.warn.join('\n')).not.toContain('token-secret');
      expect(logs.warn.join('\n')).not.toContain(`${TEAM_PREFIX}Other`);
    });

    it('admits through an active role only: a deactivated role no longer lets anyone in', async () => {
      const role = (await h.policy.listRoles()).find((r) => r.kind === 'custom');
      await h.policy.updateRole(role!.id, { ...customRole({ enabled: false }), version: 1 }, ACTOR);

      expect((await login(ACCOUNTS['t-finance'])).location).toBe(`${HOME}?auth_error=forbidden`);
      // A member who also has requiredGroup still keeps the (inactive) role group in the
      // cookie, so re-activating the role applies without a new sign-in.
      expect((await login(ACCOUNTS['t-finance-user'])).session?.groups).toEqual([
        CUSTOM_GROUP,
        REQUIRED_GROUP,
      ]);
    });

    it('never puts a group outside the bound set in the cookie; case variants get the bound spelling', async () => {
      await h.policy.createRole(customRole({ groupName: QUALITY_GROUP, label: 'Quality' }), ACTOR);
      const directory = Array.from({ length: 300 }, (_, i) => `directory-group-${i}`);
      const { session } = await login([
        ...directory,
        CUSTOM_GROUP.toUpperCase(),
        CUSTOM_GROUP,
        `${CUSTOM_GROUP}-old`,
        REQUIRED_GROUP.toUpperCase(),
        ADMIN_GROUP.toLowerCase(),
        QUALITY_GROUP.toUpperCase(),
      ]);

      const bound = await h.policy.boundGroupNames();
      expect(session?.groups).toEqual([CUSTOM_GROUP, REQUIRED_GROUP, ADMIN_GROUP, QUALITY_GROUP]);
      expect(session?.groups?.every((g) => bound.includes(g))).toBe(true);
    });

    it('drops a role whose group no longer matches access.roleGroupPrefixes, and does not admit through it', async () => {
      const narrowed = await accessHarness(
        testSettings({ access: { enabled: true, roleGroupPrefixes: [APP_PREFIX] } }),
        { ds: h.ds, seeded: false },
      );
      await app.close();
      await boot({}, narrowed);

      expect((await login(ACCOUNTS['t-finance'])).location).toBe(`${HOME}?auth_error=forbidden`);
      expect(logs.warn.join('\n')).toContain('roleGroupPrefixes');
      expect((await login(ACCOUNTS['t-finance-user'])).session?.groups).toEqual([REQUIRED_GROUP]);
    });

    it('mints a session the AuthGuard accepts; a pre-RBAC session gets a 401 with autoLogin', async () => {
      const { cookie } = await login(ACCOUNTS['t-finance']);
      const me = await request(app.getHttpServer()).get('/api/auth/me').set('Cookie', cookie!);
      expect(me.status).toBe(200);

      const legacy = await app
        .get(SessionService)
        .sign({ sub: 'sub-1', authorized: true, groups: [REQUIRED_GROUP] }, 60_000);
      const old = await request(app.getHttpServer())
        .get('/api/auth/me')
        .set('Cookie', `polder_session=${legacy}`);
      expect(old.status).toBe(401);
      expect(old.body).toMatchObject({
        statusCode: 401,
        code: 'session_outdated',
        autoLogin: true,
      });
    });

    it('fails a sign-in whose cookie would exceed the limit, without dropping groups', async () => {
      const names: string[] = [];
      for (let i = 0; i < 60; i += 1) {
        // 64 characters each.
        const stem = `${TEAM_PREFIX}Dept_${String(i).padStart(3, '0')}_`;
        const groupName = stem + 'x'.repeat(64 - stem.length);
        names.push(groupName);
        await h.policy.createRole(customRole({ groupName, label: `Department ${i}` }), ACTOR);
      }

      const { location, session } = await login([REQUIRED_GROUP, ...names]);

      expect(location).toBe(`${HOME}?auth_error=failed`);
      expect(session).toBeUndefined();
      const error = logs.error.join('\n');
      expect(error).toContain(`limit ${SESSION_COOKIE_MAX_BYTES}`);
      expect(error).toContain('61 groups');
      expect(error).toContain('test.user');
    });

    it('keeps an ordinary role user well below the limit', async () => {
      const { cookie } = await login(ACCOUNTS['t-finance-user']);
      expect(Buffer.byteLength(cookie!)).toBeLessThan(SESSION_COOKIE_MAX_BYTES / 3);
    });

    describe('policy unreadable (database down)', () => {
      beforeEach(async () => {
        h.policy.invalidate();
        await h.ds.destroy();
      });

      it.each(['t-finance', 't-user', 't-finance-user'])(
        'fails %s closed with an error log',
        async (account) => {
          const { location, session } = await login(ACCOUNTS[account]);

          expect(location).toBe(`${HOME}?auth_error=failed`);
          expect(session).toBeUndefined();
          expect(logs.error.join('\n')).toContain('access policy unreadable');
        },
      );

      it('still lets an admin in (break-glass), with requiredGroup/adminGroup only', async () => {
        const { location, session } = await login([
          ...ACCOUNTS['t-admin'],
          REQUIRED_GROUP,
          CUSTOM_GROUP,
        ]);

        expect(location).toBe(HOME);
        expect(session?.groups).toEqual([ADMIN_GROUP, REQUIRED_GROUP]);
        expect(session?.accessSchema).toBe(SESSION_ACCESS_SCHEMA);
        expect(logs.error.join('\n')).toContain(
          'admin signed in with requiredGroup and adminGroup only',
        );
      });
    });
  });

  describe('flag on, admission requiredGroup', () => {
    beforeEach(() => boot({ enabled: true, admission: 'requiredGroup' }));

    it.each([
      ['t-admin', HOME],
      ['t-user', HOME],
      ['t-finance', `${HOME}?auth_error=forbidden`],
      ['t-finance-user', HOME],
      ['t-none', `${HOME}?auth_error=forbidden`],
    ])('%s → %s', async (account, location) => {
      expect((await login(ACCOUNTS[account])).location).toBe(location);
    });

    it('roles still refine: the role group of t-finance-user is in the cookie', async () => {
      expect((await login(ACCOUNTS['t-finance-user'])).session?.groups).toEqual([
        CUSTOM_GROUP,
        REQUIRED_GROUP,
      ]);
    });
  });

  describe('flag off: the pre-RBAC sign-in', () => {
    beforeEach(() => boot({ enabled: false }));

    it.each([
      ['t-admin', `${HOME}?auth_error=forbidden`],
      ['t-user', HOME],
      ['t-finance', `${HOME}?auth_error=forbidden`],
      ['t-finance-user', HOME],
      ['t-none', `${HOME}?auth_error=forbidden`],
    ])('%s → %s', async (account, location) => {
      expect((await login(ACCOUNTS[account])).location).toBe(location);
    });

    it('keeps the cookie to requiredGroup + adminGroup, without accessSchema', async () => {
      const { session } = await login([...ACCOUNTS['t-finance-user'], ADMIN_GROUP]);
      expect(session?.groups).toEqual([REQUIRED_GROUP, ADMIN_GROUP]);
      expect(session).not.toHaveProperty('accessSchema');
    });

    it('keeps the gate case-sensitive, as before', async () => {
      expect((await login([REQUIRED_GROUP.toUpperCase()])).location).toBe(
        `${HOME}?auth_error=forbidden`,
      );
      expect(logs.warn.join('\n')).toContain(`is not in required group "${REQUIRED_GROUP}"`);
    });

    it('needs no database', async () => {
      h.policy.invalidate();
      await h.ds.destroy();
      const { location, session } = await login(ACCOUNTS['t-user']);
      expect(location).toBe(HOME);
      expect(session?.groups).toEqual([REQUIRED_GROUP]);
    });

    it('the AuthGuard refuses a session minted with the flag on without requiredGroup (rollback)', async () => {
      const onlyRole = await app.get(SessionService).sign(
        {
          sub: 'sub-1',
          authorized: true,
          groups: [CUSTOM_GROUP],
          accessSchema: SESSION_ACCESS_SCHEMA,
        },
        60_000,
      );
      const res = await request(app.getHttpServer())
        .get('/api/auth/me')
        .set('Cookie', `polder_session=${onlyRole}`);
      expect(res.status).toBe(403);
      expect(res.body).toMatchObject({ code: 'group_required' });
    });
  });
});
