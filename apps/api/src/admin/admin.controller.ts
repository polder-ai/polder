/**
 * AdminController: the single-user admin sign-in and sign-out (ADR 0011). Whether a browser
 * holds the admin cookie reaches the web app as `admin` in GET /api/config/capabilities.
 *
 *   - GET /admin/claim?code=… redeems a claim code from `tools/admin-url.py` (valid for
 *     CLAIM_CODE_TTL_S, once; see AdminSessionService), sets the `polder_admin` cookie
 *     (HttpOnly, SameSite=Strict, Path=/, Max-Age from settings.adminSessionMaxAgeMs, Secure on
 *     HTTPS or with identity.requireHttps) and redirects (303) to the web app's start page: `/`
 *     on the gateway's own origin when the gateway serves the built web app (`api.webRoot`),
 *     else the dev server on the same host (`web.port`). `next` picks another page of the web
 *     app, but only one of CLAIM_NEXT_PAGES (`/setup`, for the setup wizard); any other value is
 *     ignored, so the claim is never an open redirect. An invalid, expired or used code is a
 *     403 `admin_required` saying which, and how to get a new link: `tools/admin-url.py` in a
 *     checkout, the launcher in an installed Polder (`bundle.json` in the root). Over plain http
 *     with identity.requireHttps the HttpsEnforceMiddleware answers 400 first, without echoing
 *     the link.
 *   - POST /admin/logout ends every admin session (the revocation epoch goes up) when the
 *     request comes from the admin, and clears the cookie in any case; 204.
 *
 * Both are behind TrustedRequestGuard (loopback Host, trusted Origin) and the global rate limit,
 * and answer 404 in OIDC mode, where the admin group decides. The claim's answers carry
 * `Cache-Control: no-store` and `Referrer-Policy: no-referrer`, so the link is neither cached
 * nor sent on as a Referer.
 */

import {
  Controller,
  Get,
  HttpCode,
  HttpStatus,
  Logger,
  NotFoundException,
  Post,
  Query,
  Req,
  Res,
  UseGuards,
} from '@nestjs/common';
import { ConfigService } from '@nestjs/config';
import type { CookieOptions, Request, Response } from 'express';

import { forbidden } from '../auth/auth-errors';
import { Public } from '../auth/public.decorator';
import type { PolderConfig } from '../config/configuration';
import { isBundleRoot } from '../config/platform-config';
import { servesWebApp } from '../web-app/web-app';

import {
  ADMIN_COOKIE,
  ADMIN_LAUNCHER_HINT,
  ADMIN_URL_TOOL,
  AdminSessionService,
} from './admin-session.service';
import { TrustedRequestGuard } from './trusted-request.guard';

const CLAIM_REFUSED: Record<'invalid' | 'expired' | 'used', string> = {
  invalid: 'Invalid sign-in link',
  expired: 'This sign-in link has expired',
  used: 'This sign-in link was already used',
};

/** The refusal text for a claim code: what went wrong, and how to get a new link here. */
function claimRefusal(result: 'invalid' | 'expired' | 'used', bundle: boolean): string {
  const how = bundle ? ADMIN_LAUNCHER_HINT : `run ${ADMIN_URL_TOOL}`;
  return `${CLAIM_REFUSED[result]}; ${how} for a new one`;
}

/**
 * Pages of the web app the claim may redirect to with `?next=`, besides the start page. Exact
 * matches only: no prefix, query or fragment, so `next` can never name another origin.
 */
export const CLAIM_NEXT_PAGES: readonly string[] = ['/setup'];

/** The page `next` names when it is on the allow-list, else `/`. */
export function claimNextPage(next: unknown): string {
  return typeof next === 'string' && CLAIM_NEXT_PAGES.includes(next) ? next : '/';
}

@Controller()
export class AdminController {
  private readonly logger = new Logger(AdminController.name);
  /** The gateway serves the built web app itself (checked once, like WebAppMiddleware). */
  private readonly servesWebApp: boolean;

  constructor(
    private readonly sessions: AdminSessionService,
    private readonly cfg: ConfigService,
  ) {
    this.servesWebApp = servesWebApp(cfg.get<PolderConfig['api']>('api')?.webRoot);
  }

  @Public()
  @Get('admin/claim')
  @UseGuards(TrustedRequestGuard)
  claim(
    @Query('code') code: unknown,
    @Query('next') next: unknown,
    @Req() req: Request,
    @Res() res: Response,
  ): void {
    // Set by hand: @Header() does not apply to a handler that writes through @Res().
    res.setHeader('Cache-Control', 'no-store');
    res.setHeader('Referrer-Policy', 'no-referrer');
    if (this.sessions.mode !== 'single-user') throw new NotFoundException();
    const result = this.sessions.redeemClaimCode(code);
    if (result !== 'ok') {
      this.logger.warn(`admin sign-in refused: ${result} code`);
      const bundle = isBundleRoot(this.cfg.getOrThrow<PolderConfig['root']>('root'));
      throw forbidden('admin_required', claimRefusal(result, bundle));
    }
    res.cookie(ADMIN_COOKIE, this.sessions.issue(), {
      ...this.cookieOptions(req),
      maxAge: this.sessions.maxAgeMs,
    });
    this.logger.log('admin signed in (single-user)');
    res.redirect(HttpStatus.SEE_OTHER, this.webPage(req, claimNextPage(next)));
  }

  @Public()
  @Post('admin/logout')
  @UseGuards(TrustedRequestGuard)
  @HttpCode(HttpStatus.NO_CONTENT)
  async logout(@Req() req: Request, @Res({ passthrough: true }) res: Response): Promise<void> {
    if (this.sessions.mode !== 'single-user') throw new NotFoundException();
    if (this.sessions.isAdmin(req)) await this.sessions.revokeAll();
    res.clearCookie(ADMIN_COOKIE, this.cookieOptions(req));
  }

  private cookieOptions(req: Request): CookieOptions {
    const identity = this.cfg.get<PolderConfig['identity']>('identity');
    return {
      httpOnly: true,
      sameSite: 'strict',
      secure: req.secure || identity?.requireHttps === true,
      path: '/',
    };
  }

  /**
   * A page of the web app (`/` or an allow-listed `next`): on this origin when the gateway
   * serves the app, else on the dev server on the host the claim came in on.
   * TrustedRequestGuard has already limited that host to loopback, and `page` comes from
   * claimNextPage(), so this is never an open redirect.
   */
  private webPage(req: Request, page: string): string {
    if (this.servesWebApp) return page;
    const web = this.cfg.getOrThrow<PolderConfig['web']>('web');
    const host = (req.headers.host ?? '127.0.0.1').replace(/:\d+$/, '');
    return `${req.secure ? 'https' : 'http'}://${host}:${web.port}${page}`;
  }
}
