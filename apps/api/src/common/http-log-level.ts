/**
 * Log level of the per-request "request completed" line (pino-http `customLogLevel`).
 *
 * The web app polls GET /healthz every 10 s per visible tab, so successful probes would otherwise
 * make up most of `polder logs`. They log at debug (POLDER_LOG_LEVEL=debug shows them). A probe
 * that does not succeed (a redirect, 403 from the host check, 5xx, a thrown error) and every other
 * request stay at info.
 *
 * Giving or taking back a rating is quiet too, for another reason: the line holds the client's
 * address, the time, and the size and ETag of the answer, which together would show who shared a
 * rating in the list that names nobody (ADR 0031).
 */

import type { IncomingMessage, ServerResponse } from 'node:http';

/** The health path, with an optional trailing slash, then the end, a query, or a fragment. */
const HEALTH_PATH = /^\/healthz\/?(?:[?#]|$)/i;

/** The rating of one answer, with the same endings as HEALTH_PATH. */
const RATING_PATH = /^\/api\/threads\/[^/?#]+\/messages\/[^/?#]+\/feedback\/?(?:[?#]|$)/i;

/** The level for a finished request: 'debug' for a successful health probe or rating, else 'info'. */
export function httpLogLevel(
  req: IncomingMessage,
  res: ServerResponse,
  err?: Error,
): 'debug' | 'info' {
  const url = (req as IncomingMessage & { originalUrl?: string }).originalUrl ?? req.url ?? '';
  const probe = (req.method === 'GET' || req.method === 'HEAD') && HEALTH_PATH.test(url);
  const quiet =
    (probe || RATING_PATH.test(url)) &&
    // Only 2xx and 304: a redirect (plain HTTP to a TLS-only gateway) stays visible.
    ((res.statusCode >= 200 && res.statusCode < 300) || res.statusCode === 304) &&
    err === undefined;
  return quiet ? 'debug' : 'info';
}
