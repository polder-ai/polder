/**
 * TrustedRequestGuard: Host and Origin checks for the settings routes and the admin claim
 * (ADR 0011). Answers 403 `untrusted_request` (AuthErrorBody) on a failure.
 *
 *   - Host: the raw `Host` header must name the gateway on loopback, `127.0.0.1`, `localhost`
 *     or `[::1]` with api.port (the bare name too when that port is 80 or 443). That stops DNS
 *     rebinding: a page on another name that resolves to 127.0.0.1 still sends its own name.
 *     In OIDC mode with api.publicUrl set, the public host is accepted as well (the gateway
 *     sits behind a reverse proxy that keeps the Host). The raw header is read on purpose, not
 *     Express's X-Forwarded-Host-aware `req.hostname`.
 *   - Origin, when present: the gateway's own origin (scheme + the accepted Host) or, in OIDC
 *     mode, api.publicUrl. Only while the gateway does not serve the web app itself (dev mode:
 *     `ng serve` on another port, `run-all --dev`) are the origins of api.corsOrigins accepted
 *     too. `null` and anything else are refused, so a cross-site form or fetch cannot change
 *     settings even when the browser would send the cookie.
 *
 * Header values reach the warning log capped at 100 characters; they are not secret.
 *
 * TrustedHostMiddleware (common/trusted-host.middleware.ts) applies the same rules to every
 * request that reaches the gateway's routes (#53), through the helpers exported here.
 */

import { CanActivate, ExecutionContext, Injectable, Logger } from '@nestjs/common';
import { ConfigService } from '@nestjs/config';
import type { Request } from 'express';

import { forbidden } from '../auth/auth-errors';
import type { PolderConfig } from '../config/configuration';
import { servesWebApp } from '../web-app/web-app';

export interface TrustedRequestInput {
  host: string | undefined;
  origin: string | undefined;
  /** req.secure: TLS, or X-Forwarded-Proto https from a loopback proxy. */
  secure: boolean;
}

export interface TrustedRequestPolicy {
  port: number;
  oidc: boolean;
  publicUrl?: string;
  corsOrigins: readonly string[];
  /** The gateway serves the built web app (api.webRoot): then api.corsOrigins do not count. */
  servesWebApp: boolean;
  /**
   * Accept any Host; the Origin rule still applies. Only for OIDC sign-in with the gateway on a
   * network address (TrustedHostMiddleware), where clients use names the gateway cannot know.
   */
  anyHost?: boolean;
}

const LOOPBACK_NAMES = ['127.0.0.1', 'localhost', '[::1]'];

/** Why the request is not trusted, or null when it is. */
export function untrustedReason(
  input: TrustedRequestInput,
  policy: TrustedRequestPolicy,
): string | null {
  const host = (input.host ?? '').trim().toLowerCase();
  if (host.length === 0) return 'no Host header';

  const hosts = new Set(LOOPBACK_NAMES.map((name) => `${name}:${policy.port}`));
  if (policy.port === 80 || policy.port === 443) {
    for (const name of LOOPBACK_NAMES) hosts.add(name);
  }
  const publicOrigin = policy.oidc && policy.publicUrl ? policy.publicUrl.toLowerCase() : null;
  if (publicOrigin) hosts.add(new URL(publicOrigin).host);
  if (!policy.anyHost && !hosts.has(host)) return `Host ${cap(host)} is not the gateway's`;

  if (input.origin === undefined) return null;
  const origin = input.origin.trim().toLowerCase().replace(/\/+$/, '');
  const origins = new Set(
    policy.servesWebApp
      ? []
      : policy.corsOrigins.map((o) => o.trim().toLowerCase().replace(/\/+$/, '')),
  );
  origins.add(`${input.secure ? 'https' : 'http'}://${host}`);
  if (publicOrigin) origins.add(publicOrigin);
  return origins.has(origin) ? null : `Origin ${cap(origin)} is not trusted`;
}

function cap(value: string): string {
  return JSON.stringify(value.slice(0, 100));
}

/** The parts of a request the rules look at: the raw Host and Origin headers, and req.secure. */
export function trustedRequestInput(req: Request): TrustedRequestInput {
  const origin = req.headers.origin;
  return {
    host: req.headers.host,
    origin: typeof origin === 'string' ? origin : undefined,
    secure: req.secure,
  };
}

/** The policy from the gateway's config (api, identity) and whether it serves the web app. */
export function trustedRequestPolicy(
  cfg: ConfigService,
  servesWebApp: boolean,
): TrustedRequestPolicy {
  const api = cfg.getOrThrow<PolderConfig['api']>('api');
  const identity = cfg.get<PolderConfig['identity']>('identity');
  return {
    port: api.port,
    oidc: identity?.keycloak?.enabled === true,
    publicUrl: api.publicUrl,
    corsOrigins: api.corsOrigins,
    servesWebApp,
  };
}

@Injectable()
export class TrustedRequestGuard implements CanActivate {
  private readonly logger = new Logger(TrustedRequestGuard.name);

  /** Checked once, like WebAppMiddleware. */
  private readonly servesWebApp: boolean;

  constructor(private readonly cfg: ConfigService) {
    this.servesWebApp = servesWebApp(cfg.get<PolderConfig['api']>('api')?.webRoot);
  }

  canActivate(context: ExecutionContext): boolean {
    const req = context.switchToHttp().getRequest<Request>();
    const reason = untrustedReason(
      trustedRequestInput(req),
      trustedRequestPolicy(this.cfg, this.servesWebApp),
    );
    if (reason === null) return true;
    this.logger.warn(`${req.method} ${req.path} refused: ${reason}`);
    throw forbidden('untrusted_request', 'Request refused: untrusted Host or Origin');
  }
}
