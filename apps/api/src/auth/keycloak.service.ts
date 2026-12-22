/**
 * KeycloakService: OIDC code exchange and ID-token verification.
 *
 * Performs three things:
 *   1. exchangeCode(): swaps the authorization code from the callback for an
 *      access_token + id_token at the token endpoint, using the confidential
 *      client secret read from the environment variable named by
 *      `clientSecretEnv` (POLDER_KEYCLOAK_CLIENT_SECRET by default).
 *   2. verifyIdToken(): validates the id_token signature against the JWKS
 *      fetched from `jwksUri`, checking the algorithm (`tokenAlgorithms`), iss,
 *      aud, a required exp and the nonce of this sign-in.
 *   3. extractGroups(): flattens the group claims into a clean string array
 *      for the requiredGroup membership check.
 *
 * exp and nbf allow `clockToleranceSeconds` of clock skew.
 * JWKS is cached by jose's createRemoteJWKSet (10-minute default cache age).
 * Written against Keycloak's claims; other OIDC providers work when they
 * put group names in `groups`.
 */

import { Inject, Injectable, Logger } from '@nestjs/common';
import {
  createRemoteJWKSet,
  decodeProtectedHeader,
  errors,
  jwtVerify,
  type JWTPayload,
  type JWTVerifyOptions,
} from 'jose';

import { normaliseGroup } from '../access/access-resolver';
import { hasTemplateDelimiter } from '../common/branding';
import type { KeycloakConfig } from '../config/configuration';

import { KEYCLOAK_CONFIG } from './auth.tokens';

export interface KeycloakTokenResponse {
  access_token: string;
  id_token?: string;
  refresh_token?: string;
  expires_in: number;
  token_type: string;
  scope?: string;
}

export interface KeycloakClaims {
  sub: string;
  preferred_username?: string;
  name?: string;
  /** Normalized with normalizeGivenName(); absent when the claim is missing or not usable. */
  given_name?: string;
  email?: string;
  groups: string[];
}

/** Longest first name, in code points after NFC normalization and trimming. */
export const GIVEN_NAME_MAX_LENGTH = 40;

/** Control, format (bidi, zero-width), surrogate and unassigned characters, line separators. */
const NOT_PRINTABLE = /[\p{C}\p{Zl}\p{Zp}]/u;

/**
 * The `given_name` claim as the session carries it: one printable line of 1 to
 * GIVEN_NAME_MAX_LENGTH characters. Anything else is left out, never cut: half a name is a wrong
 * name. `{{` and `}}` are refused as in a product name (common/branding.ts, #268).
 */
export function normalizeGivenName(raw: unknown): string | undefined {
  if (typeof raw !== 'string') return undefined;
  const name = raw.normalize('NFC').trim();
  const length = [...name].length;
  if (length < 1 || length > GIVEN_NAME_MAX_LENGTH) return undefined;
  return NOT_PRINTABLE.test(name) || hasTemplateDelimiter(name) ? undefined : name;
}

@Injectable()
export class KeycloakService {
  private readonly logger = new Logger(KeycloakService.name);
  private readonly jwks: ReturnType<typeof createRemoteJWKSet>;
  private readonly clientSecret: string;

  constructor(@Inject(KEYCLOAK_CONFIG) private readonly cfg: KeycloakConfig) {
    this.jwks = createRemoteJWKSet(new URL(cfg.jwksUri));
    const fromEnv = process.env[cfg.clientSecretEnv];
    if (typeof fromEnv !== 'string' || fromEnv.length === 0) {
      throw new Error(
        `environment variable ${cfg.clientSecretEnv} is required when identity.keycloak.enabled is true`,
      );
    }
    this.clientSecret = fromEnv;
  }

  /**
   * Exchange the authorization code from /api/auth/callback for tokens. Uses
   * client_secret_post (form body) + PKCE code_verifier per the OIDC spec.
   */
  async exchangeCode(
    code: string,
    codeVerifier: string,
    redirectUri?: string,
  ): Promise<KeycloakTokenResponse> {
    const body = new URLSearchParams({
      grant_type: 'authorization_code',
      code,
      // OAuth2 spec: the redirect_uri sent to /token MUST match the one
      // used in /authorize. The caller passes the value computed from the
      // inbound request's host, so access by another host name works.
      redirect_uri: redirectUri ?? this.cfg.redirectUri,
      client_id: this.cfg.clientId,
      client_secret: this.clientSecret,
      code_verifier: codeVerifier,
    });
    const res = await fetch(this.cfg.tokenEndpoint, {
      method: 'POST',
      headers: { 'content-type': 'application/x-www-form-urlencoded' },
      body: body.toString(),
    });
    if (!res.ok) {
      const detail = await res.text().catch(() => '');
      const truncated = detail.length > 400 ? `${detail.slice(0, 400)}…` : detail;
      throw new Error(`token exchange failed: HTTP ${res.status} ${truncated}`);
    }
    return (await res.json()) as KeycloakTokenResponse;
  }

  /**
   * Verify the id_token signature against JWKS with one of the configured
   * algorithms, validate iss + aud and require exp (jose checks exp only when
   * the claim is present),
   * and, when the sign-in sent one, that its `nonce` claim is that nonce
   * (OIDC Core 3.1.3.7: a replayed id_token from another sign-in fails).
   * Returns the parsed claims; throws on any failure.
   */
  async verifyIdToken(idToken: string, expectedNonce?: string): Promise<KeycloakClaims> {
    const payload = await this.verify(idToken, {
      issuer: this.cfg.issuer,
      audience: this.cfg.clientId,
    });
    if (expectedNonce !== undefined && payload['nonce'] !== expectedNonce) {
      throw new Error('id_token nonce does not match this sign-in');
    }
    return this.shapeClaims(payload);
  }

  /**
   * Verify an access_token: the fallback of the callback when the token
   * response carries no id_token. Only ever called on a token this gateway
   * just received from the token endpoint itself; incoming Bearer headers
   * are not accepted.
   *
   * NOTE: Keycloak access_tokens carry the `aud` of the resource server,
   * which for a confidential client may differ from the clientId, so jose's
   * audience check is not used. The token must instead be issued to this
   * client: `azp` (authorized party) is the clientId, or, without `azp`, the
   * clientId is in `aud`. An `azp` that is not a string is refused. Issuer, algorithm, signature and a required expiry
   * are checked as for the id_token.
   */
  async verifyAccessToken(accessToken: string): Promise<KeycloakClaims> {
    const payload = await this.verify(accessToken, { issuer: this.cfg.issuer });
    const azp = payload['azp'];
    const aud = payload.aud;
    const issuedToUs =
      azp !== undefined
        ? azp === this.cfg.clientId
        : Array.isArray(aud)
          ? aud.includes(this.cfg.clientId)
          : aud === this.cfg.clientId;
    if (!issuedToUs) {
      throw new Error('access_token was not issued to this client (azp or aud)');
    }
    return this.shapeClaims(payload);
  }

  /**
   * jwtVerify with the configured algorithms and a required exp (jose checks exp only when the
   * claim is present). A token signed with an algorithm outside tokenAlgorithms fails with a
   * message that names its algorithm and the key to set, since a realm on another algorithm
   * otherwise only shows jose's generic "alg not allowed".
   */
  private async verify(token: string, options: JWTVerifyOptions): Promise<JWTPayload> {
    try {
      const { payload } = await jwtVerify(token, this.jwks, {
        ...options,
        algorithms: this.cfg.tokenAlgorithms,
        requiredClaims: ['exp'],
        clockTolerance: this.cfg.clockToleranceSeconds,
      });
      return payload;
    } catch (err) {
      if (err instanceof errors.JOSEAlgNotAllowed) {
        let alg = 'unknown';
        try {
          const header = decodeProtectedHeader(token);
          if (typeof header.alg === 'string') alg = header.alg;
        } catch {
          // Leave alg as unknown; the original error is still the cause.
        }
        throw new Error(
          `token is signed with ${JSON.stringify(alg).slice(0, 40)}, which ` +
            `identity.keycloak.tokenAlgorithms (${this.cfg.tokenAlgorithms.join(', ')}) does not ` +
            `allow; add the realm's algorithm to that list`,
          { cause: err },
        );
      }
      throw err;
    }
  }

  hasRequiredGroup(claims: KeycloakClaims): boolean {
    if (!this.cfg.requiredGroup) return true;
    return claims.groups.includes(this.cfg.requiredGroup);
  }

  /**
   * Intersection of the user's groups with the app-relevant set, for the
   * session cookie. `boundGroups` is that set: requiredGroup + adminGroup,
   * plus (with access.enabled) the groups bound to a role
   * (AccessPolicyService.boundGroupNames()); omitted, it is requiredGroup +
   * adminGroup, the pre-RBAC cookie.
   *
   * Compared case-insensitively, as directory services and the access
   * resolver do.
   * Each match is stored in its bound spelling, so the cookie never holds a
   * string outside the bound set and exact comparisons against config agree.
   * Claim order, no duplicates. Kept small so it fits inside the cookie.
   */
  relevantGroups(claims: KeycloakClaims, boundGroups?: readonly string[]): string[] {
    const bound = boundGroups ?? [this.cfg.requiredGroup, this.cfg.adminGroup];
    const spelling = new Map<string, string>();
    for (const g of bound) {
      if (typeof g !== 'string' || g.trim().length === 0) continue;
      const key = normaliseGroup(g);
      if (!spelling.has(key)) spelling.set(key, g);
    }
    const out: string[] = [];
    for (const g of claims.groups) {
      const match = spelling.get(normaliseGroup(g));
      if (match !== undefined && !out.includes(match)) out.push(match);
    }
    return out;
  }

  buildAuthorizationUrl(params: {
    state: string;
    nonce: string;
    codeChallenge: string;
    redirectUri?: string;
  }): string {
    const url = new URL(this.cfg.authorizationEndpoint);
    url.searchParams.set('response_type', 'code');
    url.searchParams.set('client_id', this.cfg.clientId);
    url.searchParams.set('redirect_uri', params.redirectUri ?? this.cfg.redirectUri);
    url.searchParams.set('scope', 'openid profile email');
    url.searchParams.set('state', params.state);
    url.searchParams.set('nonce', params.nonce);
    url.searchParams.set('code_challenge', params.codeChallenge);
    url.searchParams.set('code_challenge_method', 'S256');
    return url.toString();
  }

  buildLogoutUrl(idTokenHint?: string, postLogoutRedirectUri?: string): string {
    const url = new URL(this.cfg.endSessionEndpoint);
    url.searchParams.set(
      'post_logout_redirect_uri',
      postLogoutRedirectUri ?? this.cfg.postLoginRedirect,
    );
    url.searchParams.set('client_id', this.cfg.clientId);
    if (idTokenHint) url.searchParams.set('id_token_hint', idTokenHint);
    return url.toString();
  }

  private shapeClaims(payload: JWTPayload): KeycloakClaims {
    if (typeof payload['sub'] !== 'string') {
      throw new Error('token claims are missing the required `sub`');
    }
    return {
      sub: payload['sub'],
      preferred_username:
        typeof payload['preferred_username'] === 'string'
          ? payload['preferred_username']
          : undefined,
      name: typeof payload['name'] === 'string' ? payload['name'] : undefined,
      // Never derived from `name`: which part is the first name differs per culture.
      given_name: normalizeGivenName(payload['given_name']),
      email: typeof payload['email'] === 'string' ? payload['email'] : undefined,
      groups: extractGroups(payload),
    };
  }
}

/**
 * Pulls group memberships out of a token. Keycloak with LDAP federation can
 * surface groups in several claim locations depending on which mapper is
 * enabled: `groups` covers the common case, but `realm_access.roles` and
 * `resource_access.<client>.roles` are checked too, so a slight mapper
 * misconfiguration doesn't silently break authorization.
 *
 * Names beginning with `/` (full-path enabled in mapper config) get the
 * leading slash stripped so the requiredGroup match is consistent.
 */
function extractGroups(payload: JWTPayload): string[] {
  const collected: string[] = [];
  const pushString = (v: unknown): void => {
    if (typeof v === 'string') {
      collected.push(v.startsWith('/') ? v.slice(1) : v);
    }
  };

  // 1. Standard "Group Membership" mapper → claim name "groups".
  const groupsRaw = payload['groups'];
  if (Array.isArray(groupsRaw)) groupsRaw.forEach(pushString);

  // 2. Realm-role mapping → realm_access.roles.
  const realmAccess = payload['realm_access'];
  if (realmAccess && typeof realmAccess === 'object') {
    const roles = (realmAccess as { roles?: unknown }).roles;
    if (Array.isArray(roles)) roles.forEach(pushString);
  }

  // 3. Client-role mapping → resource_access.<any>.roles.
  const resourceAccess = payload['resource_access'];
  if (resourceAccess && typeof resourceAccess === 'object') {
    for (const entry of Object.values(resourceAccess as Record<string, unknown>)) {
      if (entry && typeof entry === 'object') {
        const roles = (entry as { roles?: unknown }).roles;
        if (Array.isArray(roles)) roles.forEach(pushString);
      }
    }
  }

  // De-dup while preserving first-seen order.
  return Array.from(new Set(collected));
}
