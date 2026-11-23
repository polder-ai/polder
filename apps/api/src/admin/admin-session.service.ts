/**
 * AdminSessionService: who is an admin in single-user mode (sign-in off), ADR 0011.
 *
 *   - `mode` is `oidc` when identity.keycloak.enabled is true. Then the admin group of the
 *     sign-in session decides (RoleGuard), the token is never loaded, the claim and logout
 *     routes answer 404 and `isAdmin()` is always false.
 *   - In `single-user` mode the admin token (admin-token.ts) never leaves its file. The operator
 *     tool `tools/admin-url.py` reads it and prints a sign-in link with a claim code:
 *
 *       v1.<issued-at, epoch s>.<random nonce, base64url>.<HMAC-SHA256(token, "claim|iat|nonce")>
 *
 *     A code is valid for CLAIM_CODE_TTL_S and only once: its nonce is remembered (in memory)
 *     until it would have expired anyway. Opening the link sets the `polder_admin` cookie:
 *
 *       v2.<epoch>.<issued-at, epoch s>.<nonce>.<HMAC-SHA256, base64url>
 *
 *     The HMAC covers everything before it under a key derived from the token, so a new token
 *     (delete the file, restart) invalidates every cookie. The cookie expires after
 *     `settings.adminSessionMaxAgeMs` (12 hours by default); the server checks the age too.
 *     `epoch` is the revocation counter: POST /admin/logout raises it (stored in `app_settings`
 *     as `admin.sessionEpoch`, so it survives a restart), which ends every admin session.
 *   - Every comparison with a secret is constant-time (timingSafeEqual over SHA-256 digests,
 *     so different lengths do not short-circuit either).
 *
 * Neither the token, a claim code nor the cookie value reaches a log line.
 */

import { createHash, createHmac, randomBytes, timingSafeEqual } from 'node:crypto';
import { Inject, Injectable, Logger, OnModuleInit, Optional } from '@nestjs/common';
import { ConfigService } from '@nestjs/config';
import type { Request } from 'express';
import type { Repository } from 'typeorm';

import type { PolderConfig } from '../config/configuration';
import { isBundleRoot } from '../config/platform-config';
import type { AppSettingEntity } from '../persistence/entities/app-setting.entity';
import { APP_SETTING_REPOSITORY } from '../persistence/persistence.module';

import { ADMIN_TOKEN_ENV, type AdminToken, DATA_DIR_ENV } from './admin-token';

/** DI token holding the AdminToken (null in OIDC mode). */
export const ADMIN_TOKEN = Symbol('POLDER_ADMIN_TOKEN');

export const ADMIN_COOKIE = 'polder_admin';
export const ADMIN_CLAIM_PATH = '/admin/claim';
/** The operator tool that prints a sign-in link (the gateway never logs the token). */
export const ADMIN_URL_TOOL = 'tools/admin-url.py';
/**
 * How to get a sign-in link in an installed Polder (a bundle), where the tool above does not
 * work: no usable python3, and it cannot find the per-user data folder. The launchers open one.
 */
export const ADMIN_LAUNCHER_HINT =
  'start Polder again with Polder.command (macOS) or Polder.cmd (Windows)';
/** How long a claim code from tools/admin-url.py is valid, in seconds. The tool says so too. */
export const CLAIM_CODE_TTL_S = 300;
/** The `app_settings` row of the revocation epoch (an internal key, not a runtime setting). */
export const SESSION_EPOCH_KEY = 'admin.sessionEpoch';

const COOKIE_VERSION = 'v2';
/** Version prefix of a claim code. */
export const CLAIM_VERSION = 'v1';
const KEY_LABEL = 'polder-admin-session-v1';
/** Clock skew tolerated for an issued-at in the future, in seconds. */
const MAX_SKEW_S = 60;
const CLAIM_CODE = /^v1\.(\d{1,12})\.([A-Za-z0-9_-]{16,64})\.([A-Za-z0-9_-]{43})$/;

export type AdminMode = 'oidc' | 'single-user';
/** What a claim code turned out to be. */
export type ClaimResult = 'ok' | 'invalid' | 'expired' | 'used';

@Injectable()
export class AdminSessionService implements OnModuleInit {
  private readonly logger = new Logger(AdminSessionService.name);
  readonly mode: AdminMode;
  readonly maxAgeMs: number;
  private readonly key: Buffer | null;
  private readonly tokenValue: string | null;
  /** Claim-code nonces already redeemed, with the time (ms) after which they expire anyway. */
  private readonly usedNonces = new Map<string, number>();
  private epoch = 0;
  /** The project root; startupNotice() checks it for the bundle marker. */
  private readonly root: string;

  constructor(
    cfg: ConfigService,
    @Optional() @Inject(ADMIN_TOKEN) private readonly token: AdminToken | null = null,
    // Optional: specs without a database keep the epoch in memory only.
    @Optional()
    @Inject(APP_SETTING_REPOSITORY)
    private readonly rows: Repository<AppSettingEntity> | null = null,
  ) {
    const identity = cfg.get<PolderConfig['identity']>('identity');
    this.mode = identity?.keycloak?.enabled ? 'oidc' : 'single-user';
    this.maxAgeMs =
      cfg.get<PolderConfig['settings']>('settings')?.adminSessionMaxAgeMs ?? 43_200_000;
    const usable = this.mode === 'single-user' && token !== null;
    this.key = usable ? createHmac('sha256', token.value).update(KEY_LABEL).digest() : null;
    this.tokenValue = usable ? token.value : null;
    this.root = cfg.getOrThrow<PolderConfig['root']>('root');
  }

  async onModuleInit(): Promise<void> {
    if (this.mode !== 'single-user' || this.rows === null) return;
    const row = await this.rows.findOne({ where: { key: SESSION_EPOCH_KEY } });
    const stored = row ? Number(JSON.parse(row.value)) : 0;
    this.epoch = Number.isSafeInteger(stored) && stored >= 0 ? stored : 0;
  }

  /**
   * Checks a claim code (constant-time) and, when it is good, uses it up. `invalid` covers a
   * malformed code, a wrong MAC and OIDC mode alike.
   */
  redeemClaimCode(code: unknown, now: number = Date.now()): ClaimResult {
    if (this.tokenValue === null || typeof code !== 'string') return 'invalid';
    const match = CLAIM_CODE.exec(code);
    if (!match) return 'invalid';
    const [, iatRaw, nonce, mac] = match as unknown as [string, string, string, string];
    const expected = claimMac(this.tokenValue, iatRaw, nonce);
    if (!timingSafeEqual(sha256(mac), sha256(expected))) return 'invalid';

    const iatMs = Number(iatRaw) * 1000;
    const expiresAt = iatMs + CLAIM_CODE_TTL_S * 1000;
    for (const [seen, until] of this.usedNonces) {
      if (until < now) this.usedNonces.delete(seen);
    }
    if (iatMs > now + MAX_SKEW_S * 1000 || expiresAt < now) return 'expired';
    if (this.usedNonces.has(nonce)) return 'used';
    this.usedNonces.set(nonce, expiresAt);
    return 'ok';
  }

  /** A fresh `polder_admin` cookie value; only call after redeemClaimCode() said `ok`. */
  issue(now: number = Date.now()): string {
    if (this.key === null) throw new Error('no admin token in this mode');
    const nonce = randomBytes(16).toString('base64url');
    const payload = `${COOKIE_VERSION}.${this.epoch}.${Math.floor(now / 1000)}.${nonce}`;
    return `${payload}.${this.mac(payload)}`;
  }

  /** True when `value` is a cookie of the current token and epoch, and it is fresh. */
  verify(value: unknown, now: number = Date.now()): boolean {
    if (this.key === null || typeof value !== 'string' || value.length > 256) return false;
    const parts = value.split('.');
    if (parts.length !== 5 || parts[0] !== COOKIE_VERSION) return false;
    const [version, epochRaw, iatRaw, nonce, mac] = parts as [
      string,
      string,
      string,
      string,
      string,
    ];
    if (!/^\d{1,12}$/.test(epochRaw) || !/^\d{1,12}$/.test(iatRaw) || nonce.length === 0) {
      return false;
    }
    const expected = this.mac(`${version}.${epochRaw}.${iatRaw}.${nonce}`);
    if (!timingSafeEqual(sha256(mac), sha256(expected))) return false;
    if (Number(epochRaw) !== this.epoch) return false;
    const iatMs = Number(iatRaw) * 1000;
    return iatMs <= now + MAX_SKEW_S * 1000 && now - iatMs <= this.maxAgeMs;
  }

  /** True in single-user mode when the request carries a valid `polder_admin` cookie. */
  isAdmin(req: Request): boolean {
    if (this.mode !== 'single-user') return false;
    const cookies = (req as Request & { cookies?: Record<string, unknown> }).cookies;
    return this.verify(cookies?.[ADMIN_COOKIE]);
  }

  /** Ends every admin session at once (POST /admin/logout): the epoch goes up and is stored. */
  async revokeAll(now: number = Date.now()): Promise<void> {
    this.epoch += 1;
    if (this.rows !== null) {
      await this.rows.save({
        key: SESSION_EPOCH_KEY,
        value: JSON.stringify(this.epoch),
        updatedAt: now,
        updatedBy: 'local-admin',
      });
    }
    this.logger.log('admin sessions ended (sign-out)');
  }

  /**
   * The startup line about the admin token (main.ts logs it on a loopback bind): where it
   * lives and how to get a sign-in link. Never the token itself. Null in OIDC mode.
   *
   * The advice depends on the install: in a checkout it is `python3 tools/admin-url.py`; in an
   * installed Polder (`bundle.json` in the root) that tool does not work, so it says to start
   * Polder again with its launcher, which opens a sign-in link. Checked on each call.
   */
  startupNotice(): string | null {
    if (this.mode !== 'single-user' || this.token === null) return null;
    const link = isBundleRoot(this.root)
      ? `${ADMIN_LAUNCHER_HINT}: it opens a sign-in link`
      : `run \`python3 ${ADMIN_URL_TOOL}\` for a sign-in link`;
    switch (this.token.source) {
      case 'env':
        return `admin token: from ${ADMIN_TOKEN_ENV}; ${link}`;
      case 'memory':
        return (
          // Two causes: no state directory (an in-memory database), or a token file that
          // could not be checked or kept private (admin-token.ts logs a SECURITY warning).
          `admin token: kept in memory only (no state directory, or a token file that could not ` +
          `be kept private: see the SECURITY warning above), so no sign-in link exists; set ` +
          `${DATA_DIR_ENV} or ${ADMIN_TOKEN_ENV}, or fix the token file's folder, to administer ` +
          `this gateway`
        );
      default:
        return `admin token: ${this.token.path}; ${link}`;
    }
  }

  private mac(payload: string): string {
    return createHmac('sha256', this.key as Buffer)
      .update(payload)
      .digest('base64url');
  }
}

/** The MAC of a claim code; tools/admin-url.py computes the same (a shared test vector pins it). */
export function claimMac(token: string, iat: string, nonce: string): string {
  return createHmac('sha256', token).update(`claim|${iat}|${nonce}`).digest('base64url');
}

function sha256(value: string): Buffer {
  return createHash('sha256').update(value, 'utf8').digest();
}
