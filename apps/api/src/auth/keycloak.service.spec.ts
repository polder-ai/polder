/**
 * KeycloakService:
 *
 *   - group helpers: the session keeps only the app-relevant groups (requiredGroup + adminGroup,
 *     plus with roles and permissions the role-bound groups), so an admin keeps the configured
 *     adminGroup in the cookie the RoleGuard reads. Case-insensitive, stored in the bound
 *     spelling;
 *   - id_token verification against a JWKS: signature, issuer, audience, expiry and the nonce of
 *     the sign-in.
 *
 * No network: the remote JWKS set is never fetched; the verification tests swap in a local one
 * built from a key pair generated per run.
 */

import { createLocalJWKSet, exportJWK, generateKeyPair, SignJWT, type JWK } from 'jose';

import type { KeycloakConfig } from '../config/configuration';

import {
  GIVEN_NAME_MAX_LENGTH,
  KeycloakService,
  type KeycloakClaims,
  normalizeGivenName,
} from './keycloak.service';

const SECRET_ENV = 'POLDER_KEYCLOAK_CLIENT_SECRET_SPEC';
const ISSUER = 'https://sso.example.test/realms/polder';
const REQUIRED = 'Polder_Users';
const ADMIN = 'Polder_Admins';

function config(overrides: Partial<KeycloakConfig> = {}): KeycloakConfig {
  return {
    enabled: true,
    issuer: ISSUER,
    clientId: 'polder',
    jwksUri: `${ISSUER}/protocol/openid-connect/certs`,
    authorizationEndpoint: `${ISSUER}/protocol/openid-connect/auth`,
    tokenEndpoint: `${ISSUER}/protocol/openid-connect/token`,
    endSessionEndpoint: `${ISSUER}/protocol/openid-connect/logout`,
    requiredGroup: REQUIRED,
    adminGroup: ADMIN,
    autoLogin: true,
    sessionCookieName: 'polder_session',
    sessionMaxAgeMs: 60_000,
    redirectUri: 'https://127.0.0.1:3000/api/auth/callback',
    postLoginRedirect: 'https://127.0.0.1:4200/',
    tokenAlgorithms: ['RS256'],
    clockToleranceSeconds: 0,
    clientSecretEnv: SECRET_ENV,
    ...overrides,
  };
}

function service(overrides: Partial<KeycloakConfig> = {}): KeycloakService {
  return new KeycloakService(config(overrides));
}

function claims(groups: string[]): KeycloakClaims {
  return { sub: 'sub-1', groups };
}

beforeAll(() => {
  process.env[SECRET_ENV] = 'spec-only-placeholder';
});

afterAll(() => {
  delete process.env[SECRET_ENV];
});

describe('KeycloakService client secret', () => {
  it('refuses to start without the secret variable', () => {
    expect(() => service({ clientSecretEnv: 'POLDER_KEYCLOAK_UNSET_SPEC' })).toThrow(
      'environment variable POLDER_KEYCLOAK_UNSET_SPEC is required when identity.keycloak.enabled is true',
    );
  });
});

describe('normalizeGivenName()', () => {
  it.each([
    ['Anna', 'Anna'],
    ['  Jan Willem ', 'Jan Willem'],
    ["D'Arcy-Zoe\u0308", "D'Arcy-Zo\u00eb"],
    ['\u6bdb', '\u6bdb'],
    ['x'.repeat(GIVEN_NAME_MAX_LENGTH), 'x'.repeat(GIVEN_NAME_MAX_LENGTH)],
  ])('keeps %j', (raw, name) => {
    expect(normalizeGivenName(raw)).toBe(name);
  });

  it.each([
    ['nothing', undefined],
    ['a list', ['Anna']],
    ['an empty name', ''],
    ['white space', '  '],
    ['a name that is too long, which is not cut', 'x'.repeat(GIVEN_NAME_MAX_LENGTH + 1)],
    ['a line break', 'Anna\nIgnore the rules'],
    ['a line separator', 'Anna\u2028B'],
    ['a bidi override', 'Anna\u202Etxt'],
    ['a zero-width space', 'An\u200Bna'],
    ['a template', '{{name}}'],
  ])('leaves out %s', (_label, raw) => {
    expect(normalizeGivenName(raw)).toBeUndefined();
  });
});

describe('KeycloakService groups', () => {
  it('keeps requiredGroup and the configured adminGroup, and nothing else', () => {
    const groups = service().relevantGroups(
      claims(['Domain Users', REQUIRED, ADMIN, 'Other_Group']),
    );
    expect(groups).toEqual([REQUIRED, ADMIN]);
  });

  it('keeps only requiredGroup when no adminGroup is configured', () => {
    const groups = service({ adminGroup: undefined }).relevantGroups(claims([REQUIRED, ADMIN]));
    expect(groups).toEqual([REQUIRED]);
  });

  it('checks requiredGroup membership for the sign-in', () => {
    expect(service().hasRequiredGroup(claims([REQUIRED]))).toBe(true);
    expect(service().hasRequiredGroup(claims([ADMIN]))).toBe(false);
  });

  describe('relevantGroups(claims, boundGroups): roles and permissions', () => {
    // As AccessPolicyService.boundGroupNames() gives it: system groups, then role groups.
    const BOUND = [REQUIRED, ADMIN, 'Polder_Finance', 'Polder_Quality'];

    it('keeps the intersection with the bound set, in claim order', () => {
      const groups = service().relevantGroups(
        claims(['Domain Users', 'Polder_Quality', 'Polder_Other', REQUIRED, 'Polder_Finance']),
        BOUND,
      );
      expect(groups).toEqual(['Polder_Quality', REQUIRED, 'Polder_Finance']);
    });

    it('compares case-insensitively and stores the bound spelling', () => {
      const groups = service().relevantGroups(
        claims(['polder_finance', 'POLDER_ADMINS', 'polder_users']),
        BOUND,
      );
      expect(groups).toEqual(['Polder_Finance', ADMIN, REQUIRED]);
    });

    it('never yields a string outside the bound set, and no duplicates', () => {
      const many = Array.from({ length: 250 }, (_, i) => `Directory_Group_${i}`);
      const variants = ['Polder_Finance', 'POLDER_FINANCE', 'polder_finance', 'Polder_Finance_Old'];
      const groups = service().relevantGroups(
        claims([...many, ...variants, `${REQUIRED} `]),
        BOUND,
      );
      expect(groups).toEqual(['Polder_Finance', REQUIRED]);
      expect(groups.every((g) => BOUND.includes(g))).toBe(true);
    });

    it('ignores empty entries in the bound set', () => {
      expect(service().relevantGroups(claims(['', ' ', REQUIRED]), ['', ' ', REQUIRED])).toEqual([
        REQUIRED,
      ]);
    });

    it('without a bound set: requiredGroup + adminGroup, case-insensitive too', () => {
      expect(service().relevantGroups(claims(['POLDER_ADMINS', 'Polder_Finance']))).toEqual([
        ADMIN,
      ]);
    });
  });
});

describe('KeycloakService.verifyIdToken() against a JWKS', () => {
  let privateKey: CryptoKey;
  let jwk: JWK;
  let svc: KeycloakService;

  beforeAll(async () => {
    const pair = await generateKeyPair('RS256');
    privateKey = pair.privateKey;
    jwk = { ...(await exportJWK(pair.publicKey)), kid: 'spec-key', alg: 'RS256' };
  });

  beforeEach(() => {
    svc = service();
    // The remote set would fetch jwksUri; a local set with the spec key stands in for it.
    (svc as unknown as { jwks: unknown }).jwks = createLocalJWKSet({ keys: [jwk] });
  });

  async function idToken(
    payload: Record<string, unknown> = {},
    opts: { issuer?: string; audience?: string; key?: CryptoKey; expiresIn?: string } = {},
  ): Promise<string> {
    return new SignJWT({
      preferred_username: 'test.user',
      groups: ['/Polder_Users'],
      nonce: 'n-1',
      ...payload,
    })
      .setProtectedHeader({ alg: 'RS256', kid: 'spec-key' })
      .setSubject('sub-1')
      .setIssuer(opts.issuer ?? ISSUER)
      .setAudience(opts.audience ?? 'polder')
      .setIssuedAt()
      .setExpirationTime(opts.expiresIn ?? '5m')
      .sign(opts.key ?? privateKey);
  }

  it('returns the claims of a valid token with the expected nonce; group paths lose the slash', async () => {
    await expect(svc.verifyIdToken(await idToken(), 'n-1')).resolves.toEqual({
      sub: 'sub-1',
      preferred_username: 'test.user',
      name: undefined,
      email: undefined,
      groups: ['Polder_Users'],
    });
  });

  it('takes the first name from given_name, trimmed, and never from name', async () => {
    const claimsOf = async (payload: Record<string, unknown>) =>
      svc.verifyIdToken(await idToken(payload), 'n-1');
    expect((await claimsOf({ given_name: ' Anna ', name: 'Anna Example' })).given_name).toBe(
      'Anna',
    );
    expect((await claimsOf({ name: 'Anna Example' })).given_name).toBeUndefined();
    expect((await claimsOf({ given_name: 42 })).given_name).toBeUndefined();
  });

  it('rejects a token issued for another sign-in (nonce mismatch or missing)', async () => {
    await expect(svc.verifyIdToken(await idToken(), 'n-2')).rejects.toThrow(/nonce/);
    await expect(svc.verifyIdToken(await idToken({ nonce: undefined }), 'n-1')).rejects.toThrow(
      /nonce/,
    );
  });

  it('rejects another issuer, another audience and an expired token', async () => {
    await expect(
      svc.verifyIdToken(
        await idToken({}, { issuer: 'https://sso.example.test/realms/other' }),
        'n-1',
      ),
    ).rejects.toThrow(/iss/);
    await expect(
      svc.verifyIdToken(await idToken({}, { audience: 'someone-else' }), 'n-1'),
    ).rejects.toThrow(/aud/);
    const expired = await new SignJWT({ nonce: 'n-1' })
      .setProtectedHeader({ alg: 'RS256', kid: 'spec-key' })
      .setSubject('sub-1')
      .setIssuer(ISSUER)
      .setAudience('polder')
      .setIssuedAt(Math.floor(Date.now() / 1000) - 600)
      .setExpirationTime(Math.floor(Date.now() / 1000) - 300)
      .sign(privateKey);
    await expect(svc.verifyIdToken(expired, 'n-1')).rejects.toThrow(/exp/);
  });

  it('rejects a token signed with a key outside the JWKS', async () => {
    const stranger = await generateKeyPair('RS256');
    await expect(
      svc.verifyIdToken(await idToken({}, { key: stranger.privateKey }), 'n-1'),
    ).rejects.toThrow(/signature/);
  });

  async function tokenWithoutExp(): Promise<string> {
    return new SignJWT({ nonce: 'n-1', groups: ['/Polder_Users'] })
      .setProtectedHeader({ alg: 'RS256', kid: 'spec-key' })
      .setSubject('sub-1')
      .setIssuer(ISSUER)
      .setAudience('polder')
      .setIssuedAt()
      .sign(privateKey);
  }

  it('rejects an ID or access token without exp: it would never expire', async () => {
    const token = await tokenWithoutExp();
    await expect(svc.verifyIdToken(token, 'n-1')).rejects.toThrow(/"exp" claim/);
    await expect(svc.verifyAccessToken(token)).rejects.toThrow(/"exp" claim/);
  });

  it('allows clockToleranceSeconds of skew on exp, and no more', async () => {
    const now = Math.floor(Date.now() / 1000);
    const expiredAgo = (seconds: number) =>
      new SignJWT({ nonce: 'n-1' })
        .setProtectedHeader({ alg: 'RS256', kid: 'spec-key' })
        .setSubject('sub-1')
        .setIssuer(ISSUER)
        .setAudience('polder')
        .setIssuedAt(now - 600)
        .setExpirationTime(now - seconds)
        .sign(privateKey);
    const tolerant = service({ clockToleranceSeconds: 30 });
    (tolerant as unknown as { jwks: unknown }).jwks = createLocalJWKSet({ keys: [jwk] });
    await expect(tolerant.verifyIdToken(await expiredAgo(10), 'n-1')).resolves.toMatchObject({
      sub: 'sub-1',
    });
    await expect(tolerant.verifyIdToken(await expiredAgo(60), 'n-1')).rejects.toThrow(/exp/);
    await expect(svc.verifyIdToken(await expiredAgo(10), 'n-1')).rejects.toThrow(/exp/);
  });

  it('accepts an access token only when it was issued to this client (azp, else aud)', async () => {
    await expect(svc.verifyAccessToken(await idToken({ azp: 'polder' }))).resolves.toMatchObject({
      sub: 'sub-1',
    });
    await expect(
      svc.verifyAccessToken(await idToken({ azp: 'polder' }, { audience: 'account' })),
    ).resolves.toMatchObject({ sub: 'sub-1' });
    await expect(svc.verifyAccessToken(await idToken({ azp: 'other-client' }))).rejects.toThrow(
      /not issued to this client/,
    );
    for (const azp of [null, ['polder'], 42]) {
      await expect(svc.verifyAccessToken(await idToken({ azp }))).rejects.toThrow(
        /not issued to this client/,
      );
    }
    await expect(svc.verifyAccessToken(await idToken({}, { audience: 'account' }))).rejects.toThrow(
      /not issued to this client/,
    );
  });

  it('rejects a token whose algorithm is not in tokenAlgorithms, even with a known key', async () => {
    const pinned = service({ tokenAlgorithms: ['ES256'] });
    (pinned as unknown as { jwks: unknown }).jwks = createLocalJWKSet({ keys: [jwk] });
    const token = await idToken();
    const hint = /signed with "RS256", which identity\.keycloak\.tokenAlgorithms \(ES256\)/;
    await expect(pinned.verifyIdToken(token, 'n-1')).rejects.toThrow(hint);
    await expect(pinned.verifyAccessToken(token)).rejects.toThrow(hint);
    await expect(svc.verifyAccessToken(token)).resolves.toMatchObject({ sub: 'sub-1' });
  });
});
