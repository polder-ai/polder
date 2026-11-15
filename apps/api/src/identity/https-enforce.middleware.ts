/**
 * HttpsEnforceMiddleware: opt-in HTTPS redirect.
 *
 * Default off: loopback keeps working over plain HTTP. When
 * `identity.requireHttps` is true and the incoming request looks
 * like plaintext HTTP (req.protocol === 'http' AND X-Forwarded-Proto is
 * not 'https'), we issue a 301 redirect to the equivalent https:// URL.
 *
 * The Secure cookie flag is set in IdentityMiddleware based on the same
 * config switch; together these two pieces guarantee that an HTTPS
 * deployment never ships an identity cookie over plaintext.
 *
 * A request that carries a secret in its URL (the admin sign-in path, or a
 * `token`/`code` query parameter, see log-redact.ts) is not redirected: the
 * Location would repeat the secret, and the secret already crossed the
 * network in plaintext. It gets a 400 that does not echo the URL.
 */

import { Injectable, NestMiddleware } from '@nestjs/common';
import { ConfigService } from '@nestjs/config';
import type { NextFunction, Request, Response } from 'express';

import { hasSecretQuery, isAdminClaimUrl } from '../common/log-redact';
import type { IdentityConfig } from '../config/configuration';

@Injectable()
export class HttpsEnforceMiddleware implements NestMiddleware {
  constructor(private readonly cfg: ConfigService) {}

  use(req: Request, res: Response, next: NextFunction): void {
    const identity = this.cfg.get<IdentityConfig>('identity');
    if (!identity?.requireHttps) {
      return next();
    }
    const fwd = req.headers['x-forwarded-proto'];
    const fwdProto = Array.isArray(fwd) ? fwd[0] : fwd;
    const isHttps = req.protocol === 'https' || fwdProto === 'https';
    if (isHttps) {
      return next();
    }
    const url = req.originalUrl ?? req.url;
    if (isAdminClaimUrl(url) || hasSecretQuery(url)) {
      res.status(400).json({
        statusCode: 400,
        error: 'Bad Request',
        message: 'This link only works over https: open it with https://',
      });
      return;
    }
    const host = req.headers.host ?? '127.0.0.1';
    const target = `https://${host}${req.originalUrl ?? req.url}`;
    res.redirect(301, target);
    return;
  }
}
