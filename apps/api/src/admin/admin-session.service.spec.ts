/**
 * AdminSessionService: claim codes (MAC, five-minute life, single use), the HMAC'd
 * `polder_admin` cookie (tamper, expiry, rotation, revocation epoch), the startup notice, and
 * that OIDC mode ignores all of it.
 */

import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

import { ConfigService } from '@nestjs/config';
import type { Request } from 'express';

import { AppSettingEntity } from '../persistence/entities/app-setting.entity';
import { createInMemoryDataSource } from '../persistence/test-utils';
import { testConfig } from '../settings/settings.test-utils';

import {
  ADMIN_COOKIE,
  AdminSessionService,
  CLAIM_CODE_TTL_S,
  SESSION_EPOCH_KEY,
  claimMac,
} from './admin-session.service';
import type { AdminToken } from './admin-token';
import { makeClaimCode } from './admin.test-utils';

const TOKEN: AdminToken = { value: 'T'.repeat(43), source: 'file', path: '/srv/state/admin-token' };
const OIDC = {
  identity: {
    keycloak: {
      enabled: true,
      issuer: 'https://sso.example.test/realms/polder',
      clientId: 'polder',
      requiredGroup: 'Polder_Users',
      adminGroup: 'Polder_Admins',
      redirectUri: 'http://127.0.0.1:3000/api/auth/callback',
      postLoginRedirect: 'http://127.0.0.1:4200/',
    },
  },
};
const NOW = Date.UTC(2026, 10, 14, 12, 0, 0);

function service(
  raw: Record<string, unknown> = {},
  token: AdminToken | null = TOKEN,
): AdminSessionService {
  return new AdminSessionService(new ConfigService(testConfig(raw)), token);
}

function requestWith(cookie: string | undefined): Request {
  return { cookies: cookie === undefined ? {} : { [ADMIN_COOKIE]: cookie } } as unknown as Request;
}

describe('claim codes', () => {
  it('computes the MAC tools/admin-url.py computes (shared test vector)', () => {
    // The same vector is pinned in tools/tests/test_admin_url.py.
    expect(claimMac('A'.repeat(43), '1794657600', 'bm9uY2Utbm9uY2Utbm9uY2U')).toBe(
      'VZ1GDBLrKRxiUwkPJAi3tJz28-qjr_-CRmHoMcJmQ-I',
    );
  });

  it('accepts a fresh code once, then says it was used', () => {
    const s = service();
    const code = makeClaimCode(TOKEN.value, NOW);
    expect(s.redeemClaimCode(code, NOW + 1000)).toBe('ok');
    expect(s.redeemClaimCode(code, NOW + 2000)).toBe('used');
  });

  it('says a code is expired after the TTL, and refuses one from the future', () => {
    const s = service();
    expect(CLAIM_CODE_TTL_S).toBe(300);
    expect(s.redeemClaimCode(makeClaimCode(TOKEN.value, NOW), NOW + 301_000)).toBe('expired');
    expect(s.redeemClaimCode(makeClaimCode(TOKEN.value, NOW + 3_600_000), NOW)).toBe('expired');
    expect(s.redeemClaimCode(makeClaimCode(TOKEN.value, NOW), NOW + 299_000)).toBe('ok');
  });

  it('refuses a code of another token, a tampered one, the raw token and junk', () => {
    const s = service();
    const code = makeClaimCode(TOKEN.value, NOW);
    const [v, iat, nonce, mac] = code.split('.') as [string, string, string, string];
    const flipped = mac.endsWith('A') ? 'B' : 'A';
    for (const bad of [
      makeClaimCode('R'.repeat(43), NOW),
      `${v}.${Number(iat) + 1}.${nonce}.${mac}`,
      `${v}.${iat}.${nonce}x.${mac}`,
      `${v}.${iat}.${nonce}.${mac.slice(0, -1)}${flipped}`,
      TOKEN.value,
      '',
      undefined,
      ['x'],
    ]) {
      expect(s.redeemClaimCode(bad, NOW)).toBe('invalid');
    }
  });
});

describe('admin cookie', () => {
  it('is verified when issued, refused when tampered with', () => {
    const s = service();
    const cookie = s.issue();
    expect(cookie).toMatch(/^v2\.0\.\d+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$/);
    expect(cookie).not.toContain(TOKEN.value);
    expect(s.verify(cookie)).toBe(true);
    expect(s.isAdmin(requestWith(cookie))).toBe(true);

    const [v, epoch, iat, nonce, mac] = cookie.split('.') as [
      string,
      string,
      string,
      string,
      string,
    ];
    const flipped = mac.endsWith('A') ? 'B' : 'A';
    expect(s.verify(`${v}.${epoch}.${Number(iat) + 1}.${nonce}.${mac}`)).toBe(false);
    expect(s.verify(`${v}.1.${iat}.${nonce}.${mac}`)).toBe(false);
    expect(s.verify(`${v}.${epoch}.${iat}.${nonce}.${mac.slice(0, -1)}${flipped}`)).toBe(false);
    expect(s.verify(`v1.${iat}.${nonce}.${mac}`)).toBe(false);
    expect(s.verify('garbage')).toBe(false);
    expect(s.isAdmin(requestWith(undefined))).toBe(false);
  });

  it('lasts 12 hours by default; an expired or future cookie is refused', () => {
    const s = service();
    expect(s.maxAgeMs).toBe(43_200_000);
    const cookie = s.issue(NOW);
    expect(s.verify(cookie, NOW + 43_199_000)).toBe(true);
    expect(s.verify(cookie, NOW + 43_201_000)).toBe(false);
    expect(s.verify(s.issue(NOW + 3_600_000), NOW)).toBe(false);
  });

  it('is refused under another token (rotation)', () => {
    const cookie = service().issue();
    expect(service({}, { ...TOKEN, value: 'R'.repeat(43) }).verify(cookie)).toBe(false);
  });

  it('is refused after a sign-out, also after a restart (stored epoch)', async () => {
    const ds = await createInMemoryDataSource();
    try {
      const rows = ds.getRepository(AppSettingEntity);
      const cfg = new ConfigService(testConfig());
      const first = new AdminSessionService(cfg, TOKEN, rows);
      await first.onModuleInit();
      const before = first.issue();
      await first.revokeAll();
      expect(first.verify(before)).toBe(false);
      const after = first.issue();
      expect(first.verify(after)).toBe(true);

      const restarted = new AdminSessionService(cfg, TOKEN, rows);
      await restarted.onModuleInit();
      expect(restarted.verify(before)).toBe(false);
      expect(restarted.verify(after)).toBe(true);
      expect(await rows.findOneBy({ key: SESSION_EPOCH_KEY })).toMatchObject({
        value: '1',
        updatedBy: 'local-admin',
      });
    } finally {
      await ds.destroy();
    }
  });
});

describe('startup notice in an installed Polder (#106)', () => {
  const LAUNCHER = 'start Polder again with Polder.command (macOS) or Polder.cmd (Windows)';
  let dir: string | undefined;

  afterEach(() => {
    if (dir) rmSync(dir, { recursive: true, force: true });
    dir = undefined;
  });

  function inRoot(setup: (root: string) => void, token: AdminToken = TOKEN): AdminSessionService {
    dir = mkdtempSync(join(tmpdir(), 'polder-106-'));
    setup(dir);
    return new AdminSessionService(new ConfigService({ ...testConfig(), root: dir }), token);
  }

  const bundle = (root: string): void => writeFileSync(join(root, 'bundle.json'), '{}');
  const ENV_TOKEN: AdminToken = { value: TOKEN.value, source: 'env', path: null };

  it('points to the launcher, not to python3, when the root holds bundle.json', () => {
    const fromFile = inRoot(bundle).startupNotice();
    expect(fromFile).toBe(
      `admin token: /srv/state/admin-token; ${LAUNCHER}: it opens a sign-in link`,
    );
    const fromEnv = inRoot(bundle, ENV_TOKEN).startupNotice();
    expect(fromEnv).toBe(
      `admin token: from POLDER_ADMIN_TOKEN; ${LAUNCHER}: it opens a sign-in link`,
    );
    expect(fromEnv).toContain('Polder.cmd');
    for (const text of [fromFile, fromEnv]) {
      expect(text).not.toContain('python3');
      expect(text).not.toContain(TOKEN.value);
    }
  });

  it('keeps the memory text in an installed Polder', () => {
    const notice = inRoot(bundle, {
      value: TOKEN.value,
      source: 'memory',
      path: null,
    }).startupNotice();
    expect(notice).toContain('kept in memory only');
    expect(notice).not.toContain('Polder.cmd');
  });

  it('keeps the python3 text in a checkout (no bundle.json)', () => {
    expect(inRoot(() => undefined).startupNotice()).toBe(
      'admin token: /srv/state/admin-token; run `python3 tools/admin-url.py` for a sign-in link',
    );
    expect(inRoot(() => undefined, ENV_TOKEN).startupNotice()).toBe(
      'admin token: from POLDER_ADMIN_TOKEN; run `python3 tools/admin-url.py` for a sign-in link',
    );
  });

  it('does not count a directory named bundle.json as a bundle', () => {
    const notice = inRoot((root) => mkdirSync(join(root, 'bundle.json'))).startupNotice();
    expect(notice).toContain('run `python3 tools/admin-url.py`');
    expect(notice).not.toContain('Polder.cmd');
  });
});

describe('startup notice and OIDC mode', () => {
  it('names where the token lives and the tool for a link, never the token', () => {
    const notice = service().startupNotice();
    expect(notice).toBe(
      'admin token: /srv/state/admin-token; run `python3 tools/admin-url.py` for a sign-in link',
    );
    const fromEnv = service({}, { value: TOKEN.value, source: 'env', path: null }).startupNotice();
    expect(fromEnv).toContain('from POLDER_ADMIN_TOKEN');
    const inMemory = service({}, { value: TOKEN.value, source: 'memory', path: null });
    expect(inMemory.startupNotice()).toContain('set POLDER_DATA_DIR or POLDER_ADMIN_TOKEN');
    for (const text of [notice, fromEnv, inMemory.startupNotice()]) {
      expect(text).not.toContain(TOKEN.value);
    }
  });

  it('ignores codes, cookies and the token in OIDC mode', () => {
    const cookie = service().issue();
    for (const s of [service(OIDC, null), service(OIDC, TOKEN)]) {
      expect(s.mode).toBe('oidc');
      expect(s.redeemClaimCode(makeClaimCode(TOKEN.value))).toBe('invalid');
      expect(s.isAdmin(requestWith(cookie))).toBe(false);
      expect(s.startupNotice()).toBeNull();
    }
  });
});
