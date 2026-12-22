/**
 * AuthController: BFF (Backend-For-Frontend) routes for OIDC sign-in.
 *
 *   GET  /api/auth/login     → redirect the browser to the identity provider
 *                              with PKCE, state and nonce
 *   GET  /api/auth/callback  → exchange the code, mint the session cookie,
 *                              redirect to the web app (on failure:
 *                              `/?auth_error=<code>`, see AuthCallbackError)
 *   POST /api/auth/logout    → clear the cookie and return the end-session URL
 *   GET  /api/auth/me        → the current session (minimal user info); its
 *                              401 carries `autoLogin` and a `code`
 *
 * The sign-in flow stores the PKCE code_verifier, state and nonce in a
 * short-lived "pre-auth" cookie; the callback checks the state (CSRF), sends
 * the verifier (authorization-code injection) and checks the nonce in the
 * id_token (replay). After a successful exchange the pre-auth cookie is
 * replaced by the long-lived session cookie.
 *
 * Roles and permissions: the callback asks AccessPolicyService who gets in
 * and which groups the cookie may carry; with access.enabled false both
 * answers are the pre-RBAC ones (requiredGroup; requiredGroup + adminGroup).
 */

import { createHash, randomBytes } from 'node:crypto';
import {
  BadRequestException,
  Controller,
  Get,
  Inject,
  Logger,
  Optional,
  Post,
  Req,
  Res,
  UseFilters,
  UseGuards,
} from '@nestjs/common';
import { ConfigService } from '@nestjs/config';
import type { AccessAdmittedVia, AuthCallbackError } from '@polder-ai/shared-types';
import type { Request, Response } from 'express';

import { AccessPolicyService } from '../access/access-policy.service';
import type { KeycloakConfig, PolderConfig } from '../config/configuration';

import { resolveAuthUrls, type ResolvedAuthUrls } from './auth-urls';
import { AuthGuard } from './auth.guard';
import { KEYCLOAK_CONFIG } from './auth.tokens';
import { AutoLoginHintFilter } from './auto-login-hint.filter';
import { KeycloakService, type KeycloakClaims } from './keycloak.service';
import { Public } from './public.decorator';
import { SessionService } from './session.service';
import {
  SESSION_ACCESS_SCHEMA,
  SESSION_COOKIE_MAX_BYTES,
  type SessionPayload,
} from './session.types';

export const PRE_AUTH_COOKIE = 'polder_preauth';
const PRE_AUTH_TTL_MS = 10 * 60 * 1000; // 10 minutes

interface PreAuthState {
  state: string;
  nonce: string;
  codeVerifier: string;
  /**
   * The exact redirect_uri sent in /authorize. OAuth2 requires the same
   * value at /token, so it is pinned here per flow rather than read from
   * config (which can't know whether the user came in via loopback or
   * another host name).
   */
  redirectUri: string;
  /**
   * Web app origin (https://<host>:<webPort>, or api.publicUrl behind the
   * reverse proxy), used for the post-callback redirect.
   */
  feOrigin: string;
}

/** The pre-auth cookie as /login wrote it; null when it is missing or not in that shape. */
function parsePreAuth(raw: string | undefined): PreAuthState | null {
  if (typeof raw !== 'string' || raw.length === 0) return null;
  let parsed: unknown;
  try {
    parsed = JSON.parse(raw);
  } catch {
    return null;
  }
  if (!parsed || typeof parsed !== 'object') return null;
  const fields = parsed as Record<string, unknown>;
  const keys: (keyof PreAuthState)[] = [
    'state',
    'nonce',
    'codeVerifier',
    'redirectUri',
    'feOrigin',
  ];
  return keys.every((k) => typeof fields[k] === 'string') ? (parsed as PreAuthState) : null;
}

/**
 * Origin the callback sends the browser back to: the web app origin the
 * sign-in flow started from (pre-auth cookie), but only when it is an
 * http(s) origin on the host this request came in on. The cookie is not
 * signed, so a value planted from a sibling domain must not turn the
 * callback into an open redirect. Otherwise (or without a cookie) the origin
 * derived from the request itself.
 */
function returnOrigin(preAuth: PreAuthState | null, urls: ResolvedAuthUrls): string {
  const fallback = new URL(urls.postLoginRedirect);
  if (preAuth) {
    try {
      const candidate = new URL(preAuth.feOrigin);
      if (
        (candidate.protocol === 'https:' || candidate.protocol === 'http:') &&
        candidate.hostname.toLowerCase() === fallback.hostname.toLowerCase()
      ) {
        return candidate.origin;
      }
    } catch {
      // Not a URL: fall through to the request-derived origin.
    }
  }
  return fallback.origin;
}

@Controller('api/auth')
export class AuthController {
  private readonly logger = new Logger(AuthController.name);

  constructor(
    private readonly keycloak: KeycloakService,
    private readonly sessions: SessionService,
    @Inject(KEYCLOAK_CONFIG) private readonly cfg: KeycloakConfig,
    private readonly appConfig: ConfigService<PolderConfig>,
    // Optional: without the (global) AccessModule, as in bare specs, the
    // callback keeps the pre-RBAC gate (requiredGroup) and cookie.
    @Optional() private readonly policy?: AccessPolicyService,
  ) {}

  /**
   * Derive the OIDC redirect URLs from the inbound request so the same
   * NestJS instance can serve loopback (https://127.0.0.1:3000), network
   * (https://<host>:3000) and reverse-proxied (api.publicUrl, e.g.
   * https://polder.example.test) clients without static config edits.
   *
   * A request whose hostname matches api.publicUrl gets port-less URLs on
   * that single origin; every other host keeps the api.port / web.port
   * URLs. See resolveAuthUrls() for the exact rules.
   */
  private resolveUrls(req: Request): ResolvedAuthUrls {
    const apiCfg = this.appConfig.get<PolderConfig['api']>('api');
    const webCfg = this.appConfig.get<PolderConfig['web']>('web');
    return resolveAuthUrls({
      hostname: req.hostname,
      secure: req.secure,
      forwardedProto: req.headers['x-forwarded-proto'] as string | undefined,
      configuredRedirectUri: this.cfg.redirectUri,
      apiPort: apiCfg?.port ?? 3000,
      webPort: webCfg?.port ?? 4200,
      // Only prod mode (POLDER_MODE=prod) sits behind the proxy on :443; in
      // dev mode a request for the public host still hits :4200/:3000 directly.
      publicUrl:
        this.appConfig.get<PolderConfig['mode']>('mode') === 'prod' ? apiCfg?.publicUrl : undefined,
    });
  }

  @Public()
  @Get('login')
  login(@Req() req: Request, @Res() res: Response): void {
    const urls = this.resolveUrls(req);
    const state = randomBytes(16).toString('hex');
    const nonce = randomBytes(16).toString('hex');
    const codeVerifier = randomBytes(32).toString('base64url');
    const codeChallenge = createHash('sha256').update(codeVerifier).digest('base64url');

    const preAuth: PreAuthState = {
      state,
      nonce,
      codeVerifier,
      redirectUri: urls.redirectUri,
      feOrigin: urls.feOrigin,
    };
    res.cookie(PRE_AUTH_COOKIE, JSON.stringify(preAuth), {
      httpOnly: true,
      sameSite: 'lax', // required so the cookie survives the cross-domain redirect back
      secure: urls.isHttps,
      path: '/api/auth',
      maxAge: PRE_AUTH_TTL_MS,
    });

    const url = this.keycloak.buildAuthorizationUrl({
      state,
      nonce,
      codeChallenge,
      redirectUri: urls.redirectUri,
    });
    res.redirect(url);
  }

  /**
   * OIDC callback. Every failure sends the browser back to the web app with a
   * fixed `?auth_error=<code>` (see AuthCallbackError) instead of a JSON error
   * page, so the app can explain what happened and offer a manual retry:
   *
   *   - the provider returned `error=access_denied`     → cancelled
   *   - the provider returned any other `error`         → failed
   *   - missing code/state, missing/malformed pre-auth
   *     cookie, state mismatch, token exchange or
   *     verification failure (nonce included)            → failed
   *   - access policy unreadable (roles and permissions
   *     on; not for an admin), or the signed session
   *     cookie above SESSION_COOKIE_MAX_BYTES            → failed (error log)
   *   - authenticated but not in requiredGroup (roles
   *     and permissions on: nor in adminGroup or the
   *     group of an active role)                         → forbidden
   *
   * The target origin comes from the pre-auth cookie or the request itself
   * (see returnOrigin), never from a query parameter.
   */
  @Public()
  @Get('callback')
  async callback(@Req() req: Request, @Res() res: Response): Promise<void> {
    const urls = this.resolveUrls(req);
    const preAuthRaw = (req as Request & { cookies?: Record<string, string> }).cookies?.[
      PRE_AUTH_COOKIE
    ];
    const preAuth = parsePreAuth(preAuthRaw);
    // Single use, whatever the outcome below.
    res.clearCookie(PRE_AUTH_COOKIE, { path: '/api/auth' });
    const feOrigin = returnOrigin(preAuth, urls);
    const fail = (
      code: AuthCallbackError,
      reason: string,
      level: 'warn' | 'error' = 'warn',
    ): void => {
      this.logger[level](`login callback failed (${code}): ${reason}`);
      res.redirect(`${feOrigin}/?auth_error=${code}`);
    };

    const { code, state, error } = req.query;
    if (error !== undefined) {
      // Only a plain OAuth2 error code goes into the log line.
      const kcError = typeof error === 'string' && /^[a-z_]{1,64}$/.test(error) ? error : 'unknown';
      fail(
        kcError === 'access_denied' ? 'cancelled' : 'failed',
        `identity provider returned error "${kcError}"`,
      );
      return;
    }
    if (typeof code !== 'string' || typeof state !== 'string' || !code || !state) {
      fail('failed', 'missing code or state');
      return;
    }
    if (!preAuth) {
      fail(
        'failed',
        preAuthRaw
          ? 'malformed pre-auth cookie'
          : 'missing pre-auth cookie (login flow may have timed out)',
      );
      return;
    }
    if (preAuth.state !== state) {
      fail('failed', 'state mismatch (possible CSRF)');
      return;
    }

    let claims: KeycloakClaims;
    try {
      // Exchange the auth code for tokens — must use the same redirect_uri
      // that was sent to /authorize.
      const tokens = await this.keycloak.exchangeCode(
        code,
        preAuth.codeVerifier,
        preAuth.redirectUri,
      );
      // Prefer the id_token for identity claims (it has been signed for our
      // client_id audience) and bind it to this sign-in through the nonce.
      // Fall back to the access_token only if id_token is missing (Keycloak
      // returns it when the `openid` scope is requested). Neither token is
      // persisted, so the gateway can never act on the user's behalf at the
      // provider after this code exchange.
      claims = tokens.id_token
        ? await this.keycloak.verifyIdToken(tokens.id_token, preAuth.nonce)
        : await this.keycloak.verifyAccessToken(tokens.access_token);
    } catch (err) {
      fail('failed', `token exchange or verification failed: ${(err as Error).message}`);
      return;
    }

    const user = claims.preferred_username ?? claims.sub;
    // Roles and permissions switched on.
    const rbac = this.policy?.enabled === true;
    const admission = await this.admission(claims, user, rbac);
    if (!admission.ok) {
      fail(admission.code, admission.reason, admission.level);
      return;
    }

    // Mint our own session JWT: never expose the provider's access_token.
    // Note: we store the AUTHZ DECISION, not the raw group list, so the
    // session cookie stays under the ~4KB browser limit even for users
    // with hundreds of LDAP-federated group memberships.
    const sessionPayload: Omit<SessionPayload, 'iat' | 'exp'> = {
      sub: claims.sub,
      username: claims.preferred_username,
      name: claims.name,
      givenName: claims.given_name,
      email: claims.email,
      authorized: true,
      // Small, app-relevant group list (requiredGroup + adminGroup, plus the
      // role groups with the flag on) so the RoleGuard and the role
      // resolution work without bloating the cookie.
      groups: admission.groups,
      // Marks a cookie whose groups include role groups; the AuthGuard
      // refuses one without it while the flag is on.
      ...(rbac ? { accessSchema: SESSION_ACCESS_SCHEMA } : {}),
    };
    const bytesOf = (token: string): number =>
      Buffer.byteLength(`${this.cfg.sessionCookieName}=${token}`, 'utf8');
    let sessionToken = await this.sessions.sign(sessionPayload, this.cfg.sessionMaxAgeMs);
    if (
      sessionPayload.givenName !== undefined &&
      bytesOf(sessionToken) > SESSION_COOKIE_MAX_BYTES
    ) {
      // The first name only feeds a greeting: it must not cost anyone the sign-in.
      sessionToken = await this.sessions.sign(
        { ...sessionPayload, givenName: undefined },
        this.cfg.sessionMaxAgeMs,
      );
    }

    // Fail closed on a cookie the browser might drop.
    const cookieBytes = bytesOf(sessionToken);
    if (cookieBytes > SESSION_COOKIE_MAX_BYTES) {
      fail(
        'failed',
        `session cookie of user ${user} would be ${cookieBytes} bytes with ` +
          `${sessionPayload.groups?.length ?? 0} groups (limit ${SESSION_COOKIE_MAX_BYTES}); no groups are dropped`,
        'error',
      );
      return;
    }

    res.cookie(this.cfg.sessionCookieName, sessionToken, {
      httpOnly: true,
      sameSite: 'lax',
      secure: urls.isHttps,
      path: '/',
      maxAge: this.cfg.sessionMaxAgeMs,
    });

    this.logger.log(
      rbac
        ? `user ${user} signed in (admitted via ${admission.via})`
        : `user ${user} signed in (group "${this.cfg.requiredGroup}" satisfied)`,
    );
    // Honor the web app origin that started this flow so network clients
    // land back on their own host instead of bouncing to a loopback URL they
    // can't reach.
    res.redirect(feOrigin + '/');
  }

  /**
   * The sign-in gate and the groups the session cookie carries.
   *
   *   - Gate. Flag off (or no AccessModule): membership of requiredGroup,
   *     exactly as before. Flag on: adminGroup, requiredGroup or the group
   *     of an active role; the role check reads the policy.
   *   - Groups: the claims intersected with requiredGroup + adminGroup, plus
   *     with the flag on every role-bound group.
   *   - Policy unreadable → `failed` with an error log: dropping role groups
   *     could move a user to the broader default role. Break-glass: an admin
   *     still gets in, with requiredGroup/adminGroup only; the admin role
   *     grants everything, so the missing role groups never widen access.
   *   - A role admits only through a group the cookie can carry: a role whose
   *     group no longer matches access.roleGroupPrefixes is not bound, and a
   *     session without that group would resolve to no access at all.
   */
  private async admission(
    claims: KeycloakClaims,
    user: string,
    rbac: boolean,
  ): Promise<
    | { ok: true; via: AccessAdmittedVia; groups: string[] }
    | { ok: false; code: AuthCallbackError; reason: string; level: 'warn' | 'error' }
  > {
    const unreadable = (err: unknown) => ({
      ok: false as const,
      code: 'failed' as const,
      reason: `access policy unreadable at sign-in of user ${user}: ${err instanceof Error ? err.message : String(err)}`,
      level: 'error' as const,
    });
    const refused = {
      ok: false as const,
      code: 'forbidden' as const,
      reason: rbac
        ? `user ${user} is not in required group "${this.cfg.requiredGroup}", the admin group or the group of an active role`
        : `user ${user} is not in required group "${this.cfg.requiredGroup}"`,
      level: 'warn' as const,
    };

    if (!this.policy) {
      if (!this.keycloak.hasRequiredGroup(claims)) return refused;
      return { ok: true, via: 'required_group', groups: this.keycloak.relevantGroups(claims) };
    }

    let via: AccessAdmittedVia | null;
    try {
      via = await this.policy.admit(claims.groups);
    } catch (err) {
      return unreadable(err);
    }
    if (via === null) return refused;

    let bound: string[];
    try {
      bound = await this.policy.boundGroupNames();
    } catch (err) {
      if (via !== 'admin_group') return unreadable(err);
      this.logger.error(
        `${unreadable(err).reason}; admin signed in with requiredGroup and adminGroup only`,
      );
      bound = [this.cfg.requiredGroup, this.cfg.adminGroup].filter(
        (g): g is string => typeof g === 'string' && g.length > 0,
      );
    }
    const groups = this.keycloak.relevantGroups(claims, bound);

    if (rbac && via === 'role') {
      try {
        if ((await this.policy.admit(groups)) === null) {
          return {
            ...refused,
            reason: `user ${user} is in an active role only through a group outside access.roleGroupPrefixes`,
          };
        }
      } catch (err) {
        return unreadable(err);
      }
    }
    return { ok: true, via, groups };
  }

  @Public()
  @Post('logout')
  logout(@Req() req: Request, @Res() res: Response): void {
    const urls = this.resolveUrls(req);
    res.clearCookie(this.cfg.sessionCookieName, { path: '/' });
    const url = this.keycloak.buildLogoutUrl(undefined, urls.feOrigin + '/');
    // Return the end-session URL so the web app can navigate to it. A direct
    // redirect does not work: POST/302 + cross-origin breaks the browser flow.
    res.json({ logoutUrl: url });
  }

  // A 401 here carries `autoLogin` (identity.keycloak.autoLogin) for the web app.
  @UseGuards(AuthGuard)
  @UseFilters(AutoLoginHintFilter)
  @Get('me')
  me(@Req() req: Request): {
    sub: string;
    username?: string;
    name?: string;
    /** First name, only when the identity provider sent a usable `given_name`. */
    givenName?: string;
    email?: string;
    authorized: boolean;
    admin: boolean;
  } {
    const session = (req as Request & { session?: SessionPayload }).session;
    if (!session) {
      // AuthGuard would have thrown 401, so this is paranoia.
      throw new BadRequestException('No session');
    }
    // Admin = member of the configured adminGroup (drives the web app's admin
    // entry point). The RoleGuard remains the authoritative gate.
    const adminGroup = this.cfg.adminGroup;
    const admin = !!adminGroup && (session.groups ?? []).includes(adminGroup);
    return {
      sub: session.sub,
      username: session.username,
      name: session.name,
      givenName: session.givenName,
      email: session.email,
      authorized: session.authorized,
      admin,
    };
  }
}
