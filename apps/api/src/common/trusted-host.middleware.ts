/**
 * TrustedHostMiddleware: the Host and Origin rules of TrustedRequestGuard (ADR 0011) for every
 * request that reaches the gateway's routes, not only the settings routes (#53).
 *
 *   - Host, on every method: the raw `Host` header must name the gateway on loopback
 *     (`127.0.0.1`, `localhost` or `[::1]` with api.port), or, with OIDC sign-in and
 *     api.publicUrl, the public host. That stops DNS rebinding: a page on another name that
 *     resolves to 127.0.0.1 still sends its own name, so it cannot read answers, media or
 *     threads through the user's browser.
 *   - Origin, on anything but GET and HEAD, when the header is present: the gateway's own
 *     origin, api.publicUrl with OIDC, or (only while the gateway serves no web build, as in
 *     `run-all --dev` with `ng serve` on :4200) an origin of api.corsOrigins. A cross-site form
 *     or fetch cannot start work or change data. GET and HEAD are reads, and CORS keeps their
 *     answers from another site.
 *
 * With OIDC sign-in and api.host on a network address the Host rule is skipped: clients use
 * names the gateway cannot know. That bind requires api.tls, so a rebound name fails the
 * certificate check, and the session cookie is never sent to another name.
 *
 * Mounted after WebAppMiddleware, so the web app's static files are served as before, and before
 * IdentityMiddleware, so a refused request mints no identity cookie and touches no database.
 * Answers 403 `untrusted_request` (AuthErrorBody). The warning log line carries the method, the
 * path (no query) and the refused header value, each capped.
 */

import { Injectable, Logger, NestMiddleware } from '@nestjs/common';
import { ConfigService } from '@nestjs/config';
import type { NextFunction, Request, Response } from 'express';

import {
  type TrustedRequestPolicy,
  trustedRequestInput,
  trustedRequestPolicy,
  untrustedReason,
} from '../admin/trusted-request.guard';
import { forbidden } from '../auth/auth-errors';
import { isLoopbackHost, type PolderConfig } from '../config/configuration';
import { servesWebApp } from '../web-app/web-app';

/** Methods that only read: their Origin is not checked (CORS protects the answer). */
const READ_METHODS = new Set(['GET', 'HEAD']);

@Injectable()
export class TrustedHostMiddleware implements NestMiddleware {
  private readonly logger = new Logger(TrustedHostMiddleware.name);

  /** Fixed at boot, like WebAppMiddleware and TrustedRequestGuard. */
  private readonly policy: TrustedRequestPolicy;

  constructor(cfg: ConfigService) {
    const api = cfg.getOrThrow<PolderConfig['api']>('api');
    const policy = trustedRequestPolicy(cfg, servesWebApp(api.webRoot));
    this.policy = { ...policy, anyHost: policy.oidc && !isLoopbackHost(api.host) };
  }

  use(req: Request, _res: Response, next: NextFunction): void {
    const input = trustedRequestInput(req);
    if (READ_METHODS.has(req.method)) input.origin = undefined;
    const reason = untrustedReason(input, this.policy);
    if (reason === null) {
      next();
      return;
    }
    this.logger.warn(`${req.method} ${JSON.stringify(req.path.slice(0, 100))} refused: ${reason}`);
    throw forbidden('untrusted_request', 'Request refused: untrusted Host or Origin');
  }
}
