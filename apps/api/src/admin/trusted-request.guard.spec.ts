/**
 * Host and Origin rules of the settings routes: loopback Host with the gateway's port only (the
 * public host too with OIDC and api.publicUrl), and an Origin, when present, that is the
 * gateway's own or the web app's (api.corsOrigins).
 */

import { type TrustedRequestPolicy, untrustedReason } from './trusted-request.guard';

/** Dev mode: the gateway serves no web build, the dev server on :4200 calls it. */
const SINGLE: TrustedRequestPolicy = {
  port: 3000,
  oidc: false,
  corsOrigins: ['http://127.0.0.1:4200'],
  servesWebApp: false,
};
/** The default: the gateway serves the web app on its own origin. */
const SERVED: TrustedRequestPolicy = { ...SINGLE, servesWebApp: true };
const PUBLIC: TrustedRequestPolicy = {
  ...SINGLE,
  oidc: true,
  publicUrl: 'https://polder.example.test',
};

const check = (host: string | undefined, origin?: string, policy = SINGLE, secure = false) =>
  untrustedReason({ host, origin, secure }, policy);

describe('untrustedReason()', () => {
  it.each(['127.0.0.1:3000', 'localhost:3000', 'LOCALHOST:3000', '[::1]:3000'])(
    'accepts Host %s',
    (host) => expect(check(host)).toBeNull(),
  );

  it.each([
    [undefined],
    [''],
    ['127.0.0.1'],
    ['127.0.0.1:3001'],
    ['evil.example.test:3000'],
    ['192.0.2.10:3000'],
    ['127.0.0.1.evil.example.test:3000'],
    ['polder.example.test'],
  ])('refuses Host %p in single-user mode', (host) => {
    expect(check(host)).not.toBeNull();
  });

  it('accepts the bare loopback name when the gateway port is the scheme default', () => {
    expect(check('localhost', undefined, { ...SINGLE, port: 443 })).toBeNull();
  });

  it('accepts the public host only with OIDC and api.publicUrl', () => {
    expect(check('polder.example.test', undefined, PUBLIC)).toBeNull();
    expect(check('polder.example.test', undefined, { ...PUBLIC, oidc: false })).not.toBeNull();
    expect(check('other.example.test', undefined, PUBLIC)).not.toBeNull();
  });

  it.each([['http://127.0.0.1:3000'], ['http://127.0.0.1:4200'], ['http://127.0.0.1:4200/']])(
    'accepts Origin %s',
    (origin) => {
      expect(check('127.0.0.1:3000', origin)).toBeNull();
    },
  );

  it.each([
    ['https://evil.example.test'],
    ['null'],
    ['http://localhost:3000'],
    ['https://127.0.0.1:3000'],
    ['http://127.0.0.1:4201'],
  ])('refuses Origin %s', (origin) => {
    expect(check('127.0.0.1:3000', origin)).not.toBeNull();
  });

  it('accepts api.corsOrigins only while the gateway does not serve the web app', () => {
    expect(check('127.0.0.1:3000', 'http://127.0.0.1:4200', SINGLE)).toBeNull();
    expect(check('127.0.0.1:3000', 'http://127.0.0.1:4200', SERVED)).not.toBeNull();
    expect(check('127.0.0.1:3000', 'http://127.0.0.1:3000', SERVED)).toBeNull();
    expect(
      check(
        'polder.example.test',
        'https://polder.example.test',
        { ...PUBLIC, servesWebApp: true },
        true,
      ),
    ).toBeNull();
  });

  it('accepts the https origin of the received host on TLS, and the public origin', () => {
    expect(check('127.0.0.1:3000', 'https://127.0.0.1:3000', SINGLE, true)).toBeNull();
    expect(check('polder.example.test', 'https://polder.example.test', PUBLIC, true)).toBeNull();
  });
});
