/**
 * NestJS bootstrap entry point.
 *
 * Binds to api.host:api.port from the platform config (127.0.0.1:3000 by default). The config
 * loader refuses a non-loopback host without api.tls, so the gateway is never reachable from
 * the network in cleartext.
 *
 *   - cookie-parser is registered globally so IdentityMiddleware and the auth routes can read
 *     their cookies via `req.cookies`.
 *   - The gateway serves the built web app itself (api.webRoot, see web-app/), so the app and
 *     the API share one origin and need no CORS.
 *   - CORS: for the web app on another origin, such as the `ng serve` dev server (:4200 next
 *     to :3000), custom headers (X-Request-ID, X-User-Id, Content-Type: application/json)
 *     trigger a preflight. Origins come from api.corsOrigins; credentials:true cannot be
 *     combined with origin '*', so the list is always explicit.
 *   - Logging goes through the pino-backed Nest Logger, so the startup lines land in the
 *     structured log stream.
 *   - Express `trust proxy` is limited to loopback, so req.ip / req.hostname / req.secure
 *     reflect the real client when a local reverse proxy forwards the request.
 *   - In single-user mode the gateway logs where the admin token lives (never the token) on a
 *     loopback bind; `tools/admin-url.py` prints the sign-in link. See admin/admin-token.ts.
 */

import { readFileSync } from 'node:fs';

import { NestFactory } from '@nestjs/core';
import type { NestExpressApplication } from '@nestjs/platform-express';
import { Logger } from 'nestjs-pino';
import cookieParser from 'cookie-parser';

import { ACCESS_ADMIN_IMPORT_PATH, accessImportBodyParser } from './access/access-admin.dto';
import { AccessPolicyService } from './access/access-policy.service';
import { AdminSessionService } from './admin/admin-session.service';
import { AppModule } from './app.module';
import { corsOptions } from './common/cors-options';
import { isLoopbackHost, loadConfig } from './config/configuration';

async function bootstrap(): Promise<void> {
  const cfg = loadConfig();
  const { host, port, tls } = cfg.api;

  // The paths are absolute here: the loader resolves them against the project root.
  const httpsOptions = tls
    ? { cert: readFileSync(tls.certPath), key: readFileSync(tls.keyPath) }
    : undefined;

  const app = await NestFactory.create<NestExpressApplication>(AppModule, {
    bufferLogs: true,
    httpsOptions,
  });
  const logger = app.get(Logger);
  app.useLogger(logger);
  // Behind a local reverse proxy every request arrives from loopback, so without this req.ip
  // is always 127.0.0.1 and the IP fallback of the UserThrottlerGuard would put all anonymous
  // clients in one bucket. Only loopback peers are trusted: X-Forwarded-For/-Host/-Proto sent
  // directly by a network client are ignored, so it cannot spoof its IP, host or scheme.
  app.set('trust proxy', 'loopback');
  app.use(cookieParser());

  // What the browser may send and read (e.g. Retry-After) is in common/cors-options.ts.
  app.enableCors(corsOptions(cfg.api.corsOrigins));

  // Roles and permissions: the policy import may be up to ACCESS_IMPORT_MAX_BYTES, above
  // Express's 100 kB JSON default. Only that route gets its own reader; the global parser
  // (mounted by Nest in listen()/init(), so after this) keeps its limit and skips the consumed
  // request. After CORS, so a 413 still carries the CORS headers.
  app.use(ACCESS_ADMIN_IMPORT_PATH, accessImportBodyParser());

  await app.listen(port, host);

  const scheme = httpsOptions ? 'https' : 'http';
  const where = host.includes(':') ? `[${host}]` : host;
  logger.log(`listening on ${scheme}://${where}:${port}`, 'Bootstrap');
  logger.log(`config ${cfg.configPath ?? '(none)'}, project root ${cfg.root}`, 'Bootstrap');
  // Which identity provider this process signs users in with; dev and prod may differ.
  const keycloak = cfg.identity.keycloak;
  logger.log(
    keycloak?.enabled
      ? `mode ${cfg.mode}: sign-in via ${keycloak.issuer} (client ${keycloak.clientId}, secret from ${keycloak.clientSecretEnv})`
      : `mode ${cfg.mode}: sign-in disabled, anonymous single-user identity on loopback`,
    'Bootstrap',
  );
  // Roles and permissions: switch, admission rule and stored roles, never group names.
  logger.log(app.get(AccessPolicyService).statusLine(), 'Bootstrap');
  // Single-user admin (ADR 0011): where the token lives and how to get the sign-in link, on a
  // loopback bind only. Never the token: tools/admin-url.py prints the link on demand.
  const adminNotice = app.get(AdminSessionService).startupNotice();
  if (adminNotice !== null && isLoopbackHost(host)) logger.log(adminNotice, 'Bootstrap');
}

void bootstrap();
