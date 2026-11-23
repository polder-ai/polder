/**
 * Log redaction helpers.
 *
 * Hard rules:
 *   - INFO logs MUST NOT contain full prompt content, snippet text, or
 *     assistant answers. Truncate to 80 chars + ellipsis.
 *   - DEBUG logs MAY include longer excerpts for troubleshooting; enable via
 *     POLDER_LOG_LEVEL=debug, never as a default.
 *   - Never log snippet or answer cleartext. Use `truncateForLog` for any
 *     free-text field that reaches a Logger.log/info/warn call site.
 */

export const LOG_TRUNCATION_LIMIT = 80;
export const LOG_TRUNCATION_SUFFIX = '...';

/**
 * Returns a single-line, length-capped version of the value safe to embed in
 * an INFO log line. Newlines collapse to a single space.
 */
export function truncateForLog(
  value: string | undefined | null,
  limit: number = LOG_TRUNCATION_LIMIT,
): string {
  if (value === undefined || value === null) return '';
  const flat = String(value).replace(/\s+/g, ' ').trim();
  if (flat.length <= limit) return flat;
  return flat.slice(0, limit) + LOG_TRUNCATION_SUFFIX;
}

/**
 * `redact` paths for the pino HTTP logger.
 *
 * pino-http's default `req`/`res` serializers emit the FULL header bag. That
 * puts the `cookie` header, which carries the `polder_session` BFF JWT, in
 * cleartext on every request log line, and `set-cookie` does the same on the
 * login response. Anyone who can read the log stream can replay a session for
 * the rest of its `keycloak.sessionMaxAgeMs` lifetime, which makes the log an
 * impersonation primitive.
 *
 * `x-user-id` is the anonymous identity the web app sends on every call (the same value as the
 * `polder_uid` cookie), so it is redacted like the cookie; `proxy-authorization` is a credential.
 *
 * An HTTP client error may carry the outbound request config along with its
 * `x-api-key` / `authorization` header (e.g. an agent's API key), so those
 * paths are covered too.
 *
 * The admin sign-in link (GET /admin/claim?code=…) carries a claim code, and an OIDC callback
 * an authorization code: pino-http logs the parsed query as `req.query`, so `req.query.token`
 * and `req.query.code` are redacted here, and the `url` strings go through redactUrlSecrets()
 * (the `req` and `res` serializers in app.module.ts: the request URL and a redirect's Location).
 *
 * NOTE: `redact` only reaches structured object paths. A secret interpolated
 * into a message STRING is invisible to it, so never interpolate one.
 */
export const LOG_REDACT_CENSOR = '[redacted]';

export const LOG_REDACT_PATHS: readonly string[] = [
  'req.headers.cookie',
  'req.headers.authorization',
  'req.headers["x-api-key"]',
  'req.headers["proxy-authorization"]',
  'req.headers["x-user-id"]',
  'req.query.token',
  'req.query.code',
  'res.headers["set-cookie"]',
  'err.config.headers',
  'err.request.headers',
];

/** Query parameter names whose values never reach a log, compared after decoding, exactly. */
export const SECRET_QUERY_NAMES: ReadonlySet<string> = new Set(['token', 'code']);

/** The admin sign-in path: its whole query is dropped from logs and never echoed. */
export const ADMIN_CLAIM_PATH = '/admin/claim';

/** `value` percent-decoded until it stops changing (at most 3 rounds); the raw value if broken. */
function fullyDecoded(value: string): string {
  let current = value.replace(/\+/g, ' ');
  for (let i = 0; i < 3; i++) {
    let next: string;
    try {
      next = decodeURIComponent(current);
    } catch {
      return current;
    }
    if (next === current) return current;
    current = next;
  }
  return current;
}

/** The path of `url` (absolute or path-only), decoded and lower-cased, without the query. */
function decodedPath(url: string): string {
  const beforeQuery = url.split(/[?#]/, 1)[0] ?? '';
  const path = beforeQuery.replace(/^[a-z][a-z0-9+.-]*:\/\/[^/]*/i, '');
  return fullyDecoded(path).toLowerCase();
}

/** True for the admin sign-in path in any spelling Express would route to it. */
export function isAdminClaimUrl(url: string): boolean {
  const path = decodedPath(url).replace(/\/+$/, '');
  return path === ADMIN_CLAIM_PATH;
}

/** True when `url` has a query parameter whose decoded name is a secret one (SECRET_QUERY_NAMES). */
export function hasSecretQuery(url: string): boolean {
  const query = url.split('#', 1)[0]?.split('?').slice(1).join('?') ?? '';
  return query
    .split('&')
    .some((pair) => SECRET_QUERY_NAMES.has(fullyDecoded(pair.split('=', 1)[0] ?? '')));
}

/**
 * `url` safe for a log line. For the admin sign-in path the whole query is replaced by
 * LOG_REDACT_CENSOR; elsewhere the value of every parameter whose decoded name is in
 * SECRET_QUERY_NAMES is (so `%74oken` and a double-encoded `%2574oken` count as `token`; the
 * comparison is case-sensitive, as Express's is). Works on paths and absolute URLs (Location).
 */
export function redactUrlSecrets(url: string | undefined): string | undefined {
  if (url === undefined) return undefined;
  const queryAt = url.indexOf('?');
  if (queryAt < 0) return url;
  const base = url.slice(0, queryAt);
  if (isAdminClaimUrl(base)) return `${base}?${LOG_REDACT_CENSOR}`;
  const hashAt = url.indexOf('#', queryAt);
  const query = url.slice(queryAt + 1, hashAt < 0 ? undefined : hashAt);
  const fragment = hashAt < 0 ? '' : url.slice(hashAt);
  const cleaned = query
    .split('&')
    .map((pair) => {
      const name = pair.split('=', 1)[0] ?? '';
      return SECRET_QUERY_NAMES.has(fullyDecoded(name)) ? `${name}=${LOG_REDACT_CENSOR}` : pair;
    })
    .join('&');
  return `${base}?${cleaned}${fragment}`;
}

/** The pino-http `req` serializer's input/output: what the logger keeps of a request. */
interface LoggedRequest {
  url?: string;
  query?: unknown;
  [key: string]: unknown;
}

/** The request as logged: secrets out of `url`, and no `query` at all for the sign-in path. */
export function redactRequestForLog(req: LoggedRequest): LoggedRequest {
  const claim = typeof req.url === 'string' && isAdminClaimUrl(req.url);
  return {
    ...req,
    url: redactUrlSecrets(req.url),
    ...(claim ? { query: LOG_REDACT_CENSOR } : {}),
  };
}

/** The response as logged: a redirect's Location with its secrets censored. */
export function redactResponseForLog(res: {
  headers?: Record<string, unknown>;
  [key: string]: unknown;
}): Record<string, unknown> {
  const location = res.headers?.['location'];
  if (typeof location !== 'string') return res;
  return { ...res, headers: { ...res.headers, location: redactUrlSecrets(location) } };
}

/** POLDER_LOG_LEVEL, lower-cased; undefined when unset or empty. It wins over api.logLevel. */
export function logLevelFromEnv(env: NodeJS.ProcessEnv = process.env): string | undefined {
  const raw = (env['POLDER_LOG_LEVEL'] ?? '').trim().toLowerCase();
  return raw.length > 0 ? raw : undefined;
}

/** True when DEBUG logging is enabled via POLDER_LOG_LEVEL. */
export function isDebugEnabled(): boolean {
  const level = logLevelFromEnv();
  return level === 'debug' || level === 'trace';
}
