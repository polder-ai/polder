/**
 * MediaController — proxies GET /api/media/:source/:mediaId to the owning
 * agent's `GET /media/{mediaId}` endpoint and returns the image bytes
 * to the caller.
 *
 * Guarded by the same global AuthGuard + UserThrottlerGuard as every other
 * /api/** route (see app.module.ts).
 *
 * Errors are ApiErrorBody objects with a `media_*` code (see shared-types).
 *
 * Roles and permissions: an image is
 * served only when its source is granted to the user — checked here, before
 * MediaService, so a refused source never reaches its agent (403
 * AccessDeniedBody). Admission comes first, whatever the path segment: a
 * user without access gets the same 403 no_access_role for every source, so
 * the answer never tells an enabled agent from a disabled or unknown one. For
 * an admitted user a segment that is not an enabled agent (the registry, ADR
 * 0025) is not a source question: MediaService answers it with its usual 400.
 * With access.enabled false every configured agent is granted.
 *
 * Caching: `Cache-Control: private, no-cache`. The browser keeps the bytes
 * but revalidates every use, so a role that loses a source stops seeing its
 * images at once instead of until a one-year cache expires. Revalidation is
 * cheap: `mediaId` is a content-addressed sha256, so a matching If-None-Match
 * is answered 304 here without calling the agent (see revalidatedEtag) — but
 * only after the access check and the id validation, so a user who lost the
 * source gets 403, never 304.
 *
 * `?w=` asks the agent for a downscaled thumbnail (the UI paints 96 px tiles
 * and has no use for a multi-megabyte original). The agent decides whether it
 * can honor that — svg, animated gif and already-small sources come back
 * unchanged — which is why the ETag is forwarded rather than reconstructed
 * here: it is the only thing that says which of the two we actually got.
 */

import {
  BadGatewayException,
  BadRequestException,
  Controller,
  Get,
  HttpException,
  HttpStatus,
  InternalServerErrorException,
  Logger,
  NotFoundException,
  Param,
  Query,
  Req,
  Res,
} from '@nestjs/common';
import type { Request, Response } from 'express';
import type { ApiErrorBody, ApiErrorCode } from '@polder-ai/shared-types';

import { AccessPolicyService } from '../access/access-policy.service';
import { requestIdFromHeaders } from '../common/request-context';

import { errorSummary } from './error-summary';
import {
  MediaNotFoundError,
  MediaService,
  MediaUpstreamRejectedError,
  MediaUpstreamUnreachableError,
  MediaValidationError,
  parseVariantWidth,
  revalidatedEtag,
} from './media.service';

const logger = new Logger('MediaController');

@Controller('api/media')
export class MediaController {
  constructor(
    private readonly service: MediaService,
    private readonly policy: AccessPolicyService,
  ) {}

  @Get(':source/:mediaId')
  async get(
    @Param('source') source: string,
    @Param('mediaId') mediaId: string,
    @Query('w') requestedWidth: string | undefined,
    @Req() req: Request,
    @Res() res: Response,
  ): Promise<void> {
    // Admission first for any segment, so an unadmitted user cannot tell an
    // enabled agent from a disabled or unknown one. Only an enabled agent's id
    // (the registry) reaches the source check; anything else is
    // MediaService's 400 below.
    const access = await this.policy.forRequest(req);
    if (this.policy.agentIds().includes(source)) {
      this.policy.assertSource(access, source, req);
    } else {
      this.policy.assertAdmitted(access, req);
    }

    const width = parseVariantWidth(requestedWidth);
    let media;
    try {
      // Validate before a 304 as well: a malformed id or an unconfigured
      // source stays a 400, whatever If-None-Match says.
      this.service.validate(source, mediaId);
      const cached = revalidatedEtag(req.headers['if-none-match'], mediaId, width);
      if (cached !== undefined) {
        setCacheHeaders(res, cached);
        res.status(HttpStatus.NOT_MODIFIED).end();
        return;
      }
      media = await this.service.getMedia(source, mediaId, requestIdFromHeaders(req), width);
    } catch (err) {
      throw mapMediaError(err);
    }
    res.setHeader('Content-Type', media.contentType);
    if (isSvg(media.contentType)) {
      // An <img> ignores this; opened on its own, the SVG is downloaded
      // instead of rendered as a document on the gateway's origin.
      res.setHeader('Content-Disposition', 'attachment');
    }
    // The agent's ETag, not the bare mediaId: it decides whether we got the
    // original or a thumbnail, and both share the id. Reusing the id would let
    // a cache answer a request for the full image with a 256 px render.
    setCacheHeaders(res, media.etag);
    res.status(HttpStatus.OK).send(media.buffer);
  }
}

/**
 * Security headers of every media answer (200 and 304). The bytes come from
 * the indexed sources, so an SVG may carry script: the CSP sandbox gives a
 * document opened from this URL an opaque origin without script, plugins or
 * forms (inline styles stay, so an SVG still draws), whatever the browser
 * does with Content-Disposition. CORP limits embedding to the web app's site,
 * as for the logo assets (settings/logo.controller.ts ASSET_HEADERS).
 */
export const MEDIA_SECURITY_HEADERS: Readonly<Record<string, string>> = {
  'X-Content-Type-Options': 'nosniff',
  'Content-Security-Policy': "default-src 'none'; style-src 'unsafe-inline'; sandbox",
  'Cross-Origin-Resource-Policy': 'same-site',
};

function isSvg(contentType: string): boolean {
  return contentType.split(';', 1)[0]?.trim().toLowerCase() === 'image/svg+xml';
}

/** Headers a 200 and its 304 share (RFC 9110 §15.4.5). */
function setCacheHeaders(res: Response, etag: string): void {
  for (const [name, value] of Object.entries(MEDIA_SECURITY_HEADERS)) {
    res.setHeader(name, value);
  }
  // private: the response depends on the caller's roles, so no shared cache
  // may keep it. no-cache: revalidate on every use, so a revoked source
  // turns into a 403 on the next page view.
  res.setHeader('Cache-Control', 'private, no-cache');
  res.setHeader('ETag', etag);
}

function errorBody(statusCode: number, code: ApiErrorCode, message: string): ApiErrorBody {
  return { statusCode, code, message };
}

/**
 * Map service/client errors to HTTP exceptions. Centralized so the handler
 * above stays readable.
 */
function mapMediaError(err: unknown): HttpException {
  if (err instanceof MediaValidationError) {
    return new BadRequestException(errorBody(400, 'media_invalid_request', err.message));
  }
  if (err instanceof MediaNotFoundError) {
    return new NotFoundException(errorBody(404, 'media_not_found', 'Media not found.'));
  }
  if (err instanceof MediaUpstreamUnreachableError) {
    return new BadGatewayException(
      errorBody(502, 'media_source_unavailable', 'The media source is temporarily unreachable.'),
    );
  }
  if (err instanceof MediaUpstreamRejectedError) {
    // The reason names what the agent sent (its Content-Type): for the log only.
    logger.warn(`media source rejected: ${errorSummary(err)}`);
    return new BadGatewayException(
      errorBody(
        502,
        'media_source_rejected',
        'The media source did not answer with a valid image.',
      ),
    );
  }
  if (err instanceof HttpException) return err;
  // Never echo an unexpected error to the client; a summary goes to the log.
  logger.error(`media request failed unexpectedly: ${errorSummary(err)}`);
  return new InternalServerErrorException('The media request failed unexpectedly.');
}
