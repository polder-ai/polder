/**
 * Shape of the BFF session: payload of the signed session JWT we set as an
 * HTTP-only cookie after a successful OIDC code exchange. This is OUR cookie,
 * not the identity provider's; we never expose access/refresh tokens to the
 * browser.
 */

/**
 * `accessSchema` of a session minted under roles and permissions: its
 * `groups` were filtered against the full bound set, role groups included.
 */
export const SESSION_ACCESS_SCHEMA = 1;

/**
 * Largest signed session cookie (`name=value`) the callback will set.
 * Browsers drop a cookie above ~4 KB without a word, which would loop the
 * sign-in; the margin leaves room for the attributes. Above it the sign-in
 * fails closed instead of silently dropping groups.
 */
export const SESSION_COOKIE_MAX_BYTES = 3800;

export interface SessionPayload {
  /** OIDC `sub` claim: stable user id. */
  sub: string;
  /** preferred_username claim, useful for log lines and UI. */
  username?: string;
  /** Display name as returned by the identity provider. */
  name?: string;
  /**
   * First name (`given_name`), for the greeting on the start screen. Absent when the provider sends
   * none, when it breaks the rule of normalizeGivenName(), when the cookie would not fit with it,
   * and on sessions minted before this field: the web app then greets without a name.
   */
  givenName?: string;
  /** Email, when present in the access token. */
  email?: string;
  /**
   * Pre-computed authorization decision: true when the user passed the
   * sign-in gate (`keycloak.requiredGroup`, or with access.enabled also
   * adminGroup or the group of an active role). We store the decision instead
   * of the full group list because realms with LDAP federation can easily
   * yield 200+ memberships per user, which blows past the ~4KB
   * per-cookie browser limit and causes the session cookie to be silently
   * dropped at storage time. Trade-off: a user removed from the group
   * mid-session keeps access until the session JWT expires (or until
   * access.sessionsNotBefore forces a new login).
   */
  authorized: boolean;
  /**
   * App-relevant group memberships at login: the user's groups intersected,
   * case-insensitively, with `requiredGroup` + `adminGroup` and — with
   * access.enabled — the groups bound to a role, each stored in its
   * configured spelling. Keeps the cookie small even with hundreds of
   * LDAP-federated memberships. Drives the RoleGuard for admin-only routes
   * (e.g. the access-admin API) and the role resolution. Absent on sessions
   * minted before this feature → treated as "no admin access" until the user
   * signs in again.
   */
  groups?: string[];
  /**
   * SESSION_ACCESS_SCHEMA when minted while access.enabled was true, so
   * `groups` also carries role groups; absent otherwise. With the flag on,
   * the AuthGuard answers a session without it with a 401 (a pre-RBAC
   * cookie would resolve to the broader default role) and auto-login mints a
   * new one.
   */
  accessSchema?: number;
  /** Issued-at (epoch seconds). */
  iat: number;
  /** Expiry (epoch seconds): drives both the JWT exp and the cookie Max-Age. */
  exp: number;
}
