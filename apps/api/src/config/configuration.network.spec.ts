/**
 * Anonymous identity never sits behind a reverse proxy (#53): with api.publicUrl set or
 * POLDER_MODE=prod the gateway is reachable from the network through the proxy, even on a
 * loopback bind, so identity.allowAnonymousIdentity is refused there.
 */

import { validate } from './configuration';

const ROOT = '/srv/polder';
const PUBLIC_URL = 'https://polder.example.test';

const KEYCLOAK = {
  enabled: true,
  issuer: 'https://sso.example.test/realms/polder',
  clientId: 'polder',
  requiredGroup: 'Polder_Users',
  redirectUri: `${PUBLIC_URL}/api/auth/callback`,
  postLoginRedirect: `${PUBLIC_URL}/`,
};

describe('anonymous identity behind a reverse proxy', () => {
  it('is refused when api.publicUrl is set', () => {
    expect(() =>
      validate(
        { api: { publicUrl: PUBLIC_URL }, identity: { allowAnonymousIdentity: true } },
        'dev',
        ROOT,
      ),
    ).toThrow(/allowAnonymousIdentity is true while api\.publicUrl is set/);
  });

  it('is refused with POLDER_MODE=prod', () => {
    expect(() => validate({ identity: { allowAnonymousIdentity: true } }, 'prod', ROOT)).toThrow(
      /allowAnonymousIdentity is true while POLDER_MODE is prod/,
    );
  });

  it('is still allowed on loopback without a public URL in dev mode', () => {
    const cfg = validate({ identity: { allowAnonymousIdentity: true } }, 'dev', ROOT);
    expect(cfg.identity.allowAnonymousIdentity).toBe(true);
    expect(cfg.api.publicUrl).toBeUndefined();
  });

  it('does not stop sign-in behind the proxy', () => {
    const raw = {
      api: { publicUrl: PUBLIC_URL },
      identity: { keycloak: KEYCLOAK, keycloakProd: {} },
    };
    expect(validate(raw, 'dev', ROOT).api.publicUrl).toBe(PUBLIC_URL);
    expect(validate(raw, 'prod', ROOT).mode).toBe('prod');
  });
});
