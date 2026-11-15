/**
 * CORS options of the gateway.
 *
 * The web app and the API are different origins for the browser (e.g. :4200
 * and :3000), so custom headers (X-Request-ID, X-User-Id, Content-Type:
 * application/json) trigger a preflight, and the web app may only read the
 * response headers listed in `exposedHeaders`.
 *
 * Shared by main.ts and the CORS contract test (test/cors.spec.ts), so the
 * test checks the configuration the gateway really runs with.
 */

import type { CorsOptions } from '@nestjs/common/interfaces/external/cors-options.interface';

/**
 * The CORS options for an origin allow-list (api.corsOrigins).
 * credentials:true cannot be combined with origin '*', so the origins are
 * always an explicit list.
 *
 * Exposed to the web app:
 *   - X-Request-ID — the correlation id, to trace a request end-to-end.
 *   - Retry-After — how long a throttled (429) answer asks the client to
 *     wait; the web client's retry backoff honors it.
 */
export function corsOptions(origins: string[]): CorsOptions {
  return {
    origin: origins,
    credentials: true,
    // PUT: the settings and role edits of the admin pages (PUT /api/settings,
    // PUT /api/access-admin/roles/:id).
    methods: ['GET', 'POST', 'PUT', 'PATCH', 'DELETE', 'OPTIONS'],
    allowedHeaders: ['Content-Type', 'X-Request-ID', 'X-User-Id', 'Accept'],
    exposedHeaders: ['X-Request-ID', 'Retry-After'],
    maxAge: 86400,
  };
}
