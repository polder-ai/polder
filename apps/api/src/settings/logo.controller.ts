/**
 * The uploaded logo over HTTP (ADR 0012):
 *
 *   - POST /api/settings/logo: admin only. `multipart/form-data` with exactly one PNG per
 *     LogoVariant, each in the field of that name, nothing else. Answers the settings snapshot
 *     with the new `logoId`; 400 `invalid_logo` (`fieldErrors` per variant), 409 `locked`, 413
 *     above a size cap, 415 for any other body type. Audited (SettingsService).
 *   - DELETE /api/settings/logo: admin only; back to the default logo. Audited when it changes
 *     something.
 *   - GET /api/branding/assets/:id/:variant.png: public, like GET /api/branding (the favicon is
 *     needed before anyone signs in). Only the current set; `image/png` with nosniff, a CSP
 *     that allows nothing and sandboxes the response, and an immutable cache (a new upload gets
 *     a new id). Served from LogoService's memory, never a disk read per request, and rate
 *     limited per client IP (ASSET_RATE_LIMIT): far above what page loads need, but a client
 *     that floods the route gets 429 instead of tying up the gateway. Per IP, not per user id:
 *     the route is public, and a user id is whatever the client sends.
 *   - GET /api/branding/manifest.webmanifest: public; the web app manifest built from the
 *     current branding (name, colors, icons).
 *
 * The admin routes have the guards of PUT /api/settings: TrustedRequestGuard (loopback Host,
 * trusted Origin; 403 `untrusted_request`) and RoleGuard + @RequireAdmin(), and the global rate
 * limit. Instead of JsonBodyGuard the upload has LogoUploadGuard (lock, body type and length),
 * and all guards run before FileFieldsInterceptor, so a refused request is never buffered.
 * Multer keeps the files in memory with caps on the parts, files, fields and bytes per file;
 * the per-variant caps and the PNG check follow in LogoService.
 */

import {
  CanActivate,
  Controller,
  Delete,
  ExecutionContext,
  Get,
  Header,
  HttpException,
  HttpStatus,
  Injectable,
  NotFoundException,
  Param,
  PayloadTooLargeException,
  Post,
  Req,
  Res,
  UnsupportedMediaTypeException,
  UploadedFiles,
  UseGuards,
  UseInterceptors,
} from '@nestjs/common';
import { FileFieldsInterceptor } from '@nestjs/platform-express';
import { SkipThrottle, Throttle } from '@nestjs/throttler';
import { type AppSettingsResponse, LOGO_ID_PATTERN, LOGO_VARIANTS } from '@polder-ai/shared-types';
import type { Request, Response } from 'express';

import { accessActorFrom } from '../access/access.types';
import { JsonBodyGuard } from '../admin/json-body.guard';
import { TrustedRequestGuard } from '../admin/trusted-request.guard';
import { Public } from '../auth/public.decorator';
import { RequireAdmin } from '../auth/required-group.decorator';
import { RoleGuard } from '../auth/role.guard';

import { isLogoVariant, type LogoUploadFiles, LogoService, webManifest } from './logo.service';
import { LOGO_FILE_MAX_BYTES, LOGO_VARIANT_MAX_BYTES } from './png-check';
import { SettingsException } from './settings.errors';
import { SettingsService } from './settings.service';

/** Room for the multipart boundaries and part headers around the files. */
const MULTIPART_OVERHEAD_BYTES = 64 * 1024;

/** The largest upload body: every variant at its cap, plus the multipart framing. */
export const LOGO_UPLOAD_MAX_BYTES =
  LOGO_VARIANTS.reduce((sum, v) => sum + LOGO_VARIANT_MAX_BYTES[v], 0) + MULTIPART_OVERHEAD_BYTES;

/** Headers of an asset answer, besides its type and length. */
export const ASSET_HEADERS: Readonly<Record<string, string>> = {
  'X-Content-Type-Options': 'nosniff',
  'Content-Security-Policy': "default-src 'none'; sandbox",
  'Cache-Control': 'public, max-age=31536000, immutable',
  'Cross-Origin-Resource-Policy': 'same-site',
};

/**
 * The rate limit of the public asset route, per client IP, in the global throttler (named
 * `default`, as AppModule registers it). A page load fetches at most a handful of assets, and
 * the browser caches them for a year.
 */
export const ASSET_RATE_LIMIT = { limit: 600, ttl: 60_000 } as const;

/** The throttler's bucket for an asset request: the client IP (req.ip, proxy-aware). */
export function assetTracker(req: Record<string, unknown>): string {
  const ip = (req as unknown as Request).ip;
  return `ip:${typeof ip === 'string' && ip.length > 0 ? ip : 'unknown'}`;
}

/** `<variant>.png` of an asset URL. */
const ASSET_FILE = /^([a-z0-9-]{1,32})\.png$/;

/**
 * The body checks of the upload, before multer reads a byte: 409 `locked` while the settings
 * are locked, 415 unless the body is `multipart/form-data`, 411 without a Content-Length, 413
 * above LOGO_UPLOAD_MAX_BYTES.
 */
@Injectable()
export class LogoUploadGuard implements CanActivate {
  constructor(private readonly settings: SettingsService) {}

  canActivate(context: ExecutionContext): boolean {
    if (this.settings.locked) throw SettingsException.locked();
    const req = context.switchToHttp().getRequest<Request>();
    const type = (req.headers['content-type'] ?? '').split(';', 1)[0]?.trim().toLowerCase();
    if (type !== 'multipart/form-data') {
      throw new UnsupportedMediaTypeException({
        statusCode: 415,
        error: 'Unsupported Media Type',
        message: 'Send the logo files as multipart/form-data',
      });
    }
    const raw = req.headers['content-length'];
    const length = raw === undefined ? NaN : Number(raw);
    if (!Number.isSafeInteger(length) || length < 0) {
      throw new HttpException(
        {
          statusCode: HttpStatus.LENGTH_REQUIRED,
          error: 'Length Required',
          message: 'The upload needs a Content-Length',
        },
        HttpStatus.LENGTH_REQUIRED,
      );
    }
    if (length > LOGO_UPLOAD_MAX_BYTES) {
      throw new PayloadTooLargeException({
        statusCode: 413,
        error: 'Payload Too Large',
        message: `The upload is larger than ${LOGO_UPLOAD_MAX_BYTES} bytes`,
      });
    }
    return true;
  }
}

@Controller('api')
export class LogoController {
  constructor(
    private readonly logos: LogoService,
    private readonly settings: SettingsService,
  ) {}

  @Post('settings/logo')
  @UseGuards(TrustedRequestGuard, RoleGuard, LogoUploadGuard)
  @RequireAdmin()
  @Header('Cache-Control', 'no-store')
  @UseInterceptors(
    FileFieldsInterceptor(
      LOGO_VARIANTS.map((name) => ({ name, maxCount: 1 })),
      {
        // No `storage`: memory storage, the files never touch the disk before the check.
        limits: {
          fileSize: LOGO_FILE_MAX_BYTES,
          files: LOGO_VARIANTS.length,
          parts: LOGO_VARIANTS.length,
          fields: 0,
          fieldNameSize: 32,
          headerPairs: 8,
        },
      },
    ),
  )
  upload(
    @UploadedFiles() files: LogoUploadFiles | undefined,
    @Req() req: Request,
  ): Promise<AppSettingsResponse> {
    return this.logos.upload(files, accessActorFrom(req));
  }

  @Delete('settings/logo')
  @UseGuards(TrustedRequestGuard, RoleGuard, JsonBodyGuard)
  @RequireAdmin()
  @Header('Cache-Control', 'no-store')
  reset(@Req() req: Request): Promise<AppSettingsResponse> {
    return this.logos.reset(accessActorFrom(req));
  }

  @Public()
  @Throttle({ default: { ...ASSET_RATE_LIMIT, getTracker: assetTracker } })
  @Get('branding/assets/:id/:file')
  async asset(
    @Param('id') id: string,
    @Param('file') file: string,
    @Res() res: Response,
  ): Promise<void> {
    const variant = ASSET_FILE.exec(file)?.[1];
    const body =
      LOGO_ID_PATTERN.test(id) && variant !== undefined && isLogoVariant(variant)
        ? await this.logos.asset(id, variant)
        : null;
    if (body === null) throw new NotFoundException();
    res.set(ASSET_HEADERS);
    res.type('image/png');
    res.send(body);
  }

  @Public()
  @SkipThrottle()
  @Get('branding/manifest.webmanifest')
  manifest(@Res() res: Response): void {
    res.set({
      'Cache-Control': 'no-cache',
      'X-Content-Type-Options': 'nosniff',
    });
    res.type('application/manifest+json');
    res.send(JSON.stringify(webManifest(this.settings.branding())));
  }
}
