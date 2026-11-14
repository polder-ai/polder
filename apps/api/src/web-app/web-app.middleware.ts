/**
 * WebAppMiddleware: serves the built web app (`api.webRoot`) from the gateway, so the browser
 * loads the app and calls `/api` on one origin, `http://127.0.0.1:3000/` by default.
 *
 * It runs in the AppModule chain after HttpsEnforceMiddleware (so `identity.requireHttps`
 * covers the app too) and before IdentityMiddleware (a static file needs no identity cookie).
 * Static files never reach the guards, so loading the app does not count against the per-user
 * rate limit.
 *
 * The directory is checked once at boot. Without an `index.html` in it the middleware passes
 * every request on and logs one INFO line: the gateway then behaves as before, an API only, and
 * the web app runs elsewhere (the `ng serve` dev server or a reverse proxy).
 */

import { Injectable, Logger, NestMiddleware } from '@nestjs/common';
import { ConfigService } from '@nestjs/config';
import type { NextFunction, Request, Response } from 'express';

import type { ApiConfig } from '../config/configuration';

import { createWebAppHandler, type WebAppHandler, webRootProblem } from './web-app';

@Injectable()
export class WebAppMiddleware implements NestMiddleware {
  private readonly logger = new Logger('WebApp');
  private readonly handler: WebAppHandler | null;

  constructor(cfg: ConfigService) {
    const root = cfg.get<ApiConfig>('api')?.webRoot ?? '';
    const problem = root ? webRootProblem(root) : 'api.webRoot is not set';
    if (problem === null) {
      this.handler = createWebAppHandler(root);
      this.logger.log(`serving the web app from ${root}`);
    } else {
      this.handler = null;
      this.logger.log(
        `not serving the web app: ${problem}. Build it with ` +
          '`pnpm --filter @polder-ai/web build`, or use the dev server.',
      );
    }
  }

  use(req: Request, res: Response, next: NextFunction): void {
    if (this.handler === null) return next();
    this.handler(req, res, next);
  }
}
