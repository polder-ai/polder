/**
 * MediaService — validates and resolves GET /api/media/:source/:mediaId
 * requests, then delegates the upstream fetch to MediaClient.
 *
 * Validation order (fail fast, no upstream call on rejection):
 *   1. `source` is on the configured allow-list (media.allowedSources) —
 *      which is itself validated at boot to always have a matching
 *      `agents.<source>` endpoint (config/configuration.ts).
 *   2. `mediaId` matches the sha256-hex shape `^[a-f0-9]{64}$`.
 *
 * After a successful upstream fetch, the response Content-Type must be
 * `image/*`, and — for raster types — the leading bytes must match the
 * claimed MIME (magic-bytes.ts). SVG carries no magic bytes (it is XML
 * text), so it is only allowed through on a literal `image/svg+xml`
 * Content-Type. Any rejection at this stage is an upstream problem, not a
 * client input problem, so it maps to 502 rather than 4xx.
 */

import { Inject, Injectable } from '@nestjs/common';
import { MEDIA_VARIANT_WIDTHS } from '@polder-ai/shared-types';
import type { AgentSource, MediaVariantWidth } from '@polder-ai/shared-types';

import type { MediaConfig, PolderConfig } from '../config/configuration';

import { MediaClient, MediaUpstreamHttpError } from './media.client';
import { matchesImageMagicBytes } from './magic-bytes';
import { MEDIA_AGENTS_CONFIG, MEDIA_CONFIG } from './media.tokens';

// Re-exported so the controller only needs to import from one place when
// mapping errors to HTTP responses.
export { MediaUpstreamUnreachableError } from './media.client';

const MEDIA_ID_PATTERN = /^[a-f0-9]{64}$/;

export class MediaValidationError extends Error {
  constructor(message: string) {
    super(message);
    this.name = 'MediaValidationError';
  }
}

export class MediaNotFoundError extends Error {
  constructor() {
    super('media not found');
    this.name = 'MediaNotFoundError';
  }
}

/** Upstream responded, but not with something we may forward as an image. */
export class MediaUpstreamRejectedError extends Error {
  constructor(message: string) {
    super(message);
    this.name = 'MediaUpstreamRejectedError';
  }
}

export interface ResolvedMedia {
  buffer: Buffer;
  contentType: string;
  /** The agent's ETag for the bytes actually served (see MediaClient). */
  etag: string;
}

/**
 * Read a `?w=` value, or undefined when it is not a width we forward.
 *
 * Total by design: a missing, malformed or unlisted value means "ask for the
 * original" instead of 400. A thumbnail is an optimization, and an <img> that
 * fails is a visibly broken page — while dropping unlisted widths here also
 * keeps them from reaching the agent's on-disk render cache.
 */
export function parseVariantWidth(value: unknown): MediaVariantWidth | undefined {
  if (typeof value !== 'string' || !/^\d{1,4}$/.test(value)) return undefined;
  const width = Number(value);
  return (MEDIA_VARIANT_WIDTHS as readonly number[]).includes(width)
    ? (width as MediaVariantWidth)
    : undefined;
}

/**
 * The ETag a conditional request revalidates, or undefined when the proxy
 * must fetch.
 *
 * The agent labels the original `{mediaId}` and a thumbnail
 * `{mediaId}-w{width}`, and both are content-addressed: the same id (and
 * width) always yields the same bytes. That lets the proxy answer 304 without
 * asking the agent. For a `?w=` request either label is valid, because the
 * agent may have served the original for it (svg, an already-small source);
 * a request without `?w=` only matches the original, so a cached thumbnail
 * can never stand in for the full image.
 *
 * If-None-Match uses the weak comparison (RFC 9110 §13.1.2): a `W/` prefix and
 * the surrounding quotes are ignored, and any tag in a comma-separated list
 * may match. `*` is left to the normal path — only the agent knows whether the
 * image still exists.
 */
export function revalidatedEtag(
  ifNoneMatch: string | string[] | undefined,
  mediaId: string,
  width?: MediaVariantWidth,
): string | undefined {
  if (ifNoneMatch === undefined) return undefined;
  const header = Array.isArray(ifNoneMatch) ? ifNoneMatch.join(',') : ifNoneMatch;
  const candidates = width === undefined ? [mediaId] : [mediaId, `${mediaId}-w${width}`];
  for (const match of header.matchAll(/(?:W\/)?(?:"([^"]*)"|([^\s,"]+))/g)) {
    const tag = match[1] ?? match[2];
    if (tag !== undefined && candidates.includes(tag)) return tag;
  }
  return undefined;
}

@Injectable()
export class MediaService {
  constructor(
    @Inject(MEDIA_CONFIG) private readonly cfg: MediaConfig,
    @Inject(MEDIA_AGENTS_CONFIG) private readonly agents: PolderConfig['agents'],
    private readonly client: MediaClient,
  ) {}

  /** Internal helper used by both the request path and unit tests. */
  validate(source: string, mediaId: string): void {
    if (!this.cfg.allowedSources.includes(source as AgentSource)) {
      throw new MediaValidationError(`Unknown media source "${source}".`);
    }
    if (!MEDIA_ID_PATTERN.test(mediaId)) {
      throw new MediaValidationError('mediaId must be a sha256 hex string (64 hex characters).');
    }
  }

  async getMedia(
    source: string,
    mediaId: string,
    requestId?: string,
    width?: MediaVariantWidth,
  ): Promise<ResolvedMedia> {
    this.validate(source, mediaId);
    // Safe cast: validate() above already confirmed `source` is one of the
    // configured allowedSources, which is itself checked at boot to only
    // ever contain enabled agents (config/configuration.ts). The check below
    // keeps a disabled agent unreachable should the two ever disagree.
    const agentCfg = this.agents[source as AgentSource];
    if (agentCfg === undefined) {
      throw new MediaValidationError(`Unknown media source "${source}".`);
    }

    let fetched;
    try {
      fetched = await this.client.fetchMedia(
        agentCfg.endpoint,
        mediaId,
        this.cfg.timeoutMs,
        requestId,
        width,
      );
    } catch (err) {
      if (err instanceof MediaUpstreamHttpError) {
        if (err.status === 404) throw new MediaNotFoundError();
        throw new MediaUpstreamRejectedError(
          `The media source returned unexpected status ${err.status}.`,
        );
      }
      throw err;
    }

    if (!fetched.contentType.toLowerCase().startsWith('image/')) {
      throw new MediaUpstreamRejectedError(
        `The media source returned a disallowed Content-Type: "${fetched.contentType}".`,
      );
    }
    if (!matchesImageMagicBytes(fetched.buffer, fetched.contentType)) {
      throw new MediaUpstreamRejectedError('The media content does not match its Content-Type.');
    }
    return fetched;
  }
}
