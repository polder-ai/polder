/**
 * Log level of the per-request "request completed" line (pino-http `customLogLevel`).
 *
 * The web app polls GET /healthz every 10 s per visible tab, so successful probes would otherwise
 * make up most of `polder logs`. They log at debug (POLDER_LOG_LEVEL=debug shows them). A probe
 * that does not succeed (a redirect, 403 from the host check, 5xx, a thrown error) and every other
 * request stay at info.
 */

import type { IncomingMessage, ServerResponse } from 'node:http';

/** The health path, with an optional trailing slash, then the end, a query, or a fragment. */
const HEALTH_PATH = /^\/healthz\/?(?:[?#]|$)/i;

/** The level for a finished request: 'debug' for a successful health probe, else 'info'. */
export function httpLogLevel(
  req: IncomingMessage,
  res: ServerResponse,
  err?: Error,
): 'debug' | 'info' {
  const url = (req as IncomingMessage & { originalUrl?: string }).originalUrl ?? req.url ?? '';
  const quiet =
    (req.method === 'GET' || req.method === 'HEAD') &&
    HEALTH_PATH.test(url) &&
    // Only 2xx and 304: a redirect (plain HTTP to a TLS-only gateway) stays visible.
    ((res.statusCode >= 200 && res.statusCode < 300) || res.statusCode === 304) &&
    err === undefined;
  return quiet ? 'debug' : 'info';
}
