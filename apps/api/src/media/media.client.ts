/**
 * HTTP client for an agent's `GET /v1/media/{mediaId}` endpoint (`?w=` for a
 * thumbnail), contract v1 (ADR 0025), as served by every agent with the `media` capability.
 *
 * Buffers the full response body: the agents' image harvest caps image
 * bytes (10 MB by default), so buffering keeps the magic-byte sniff (media.service.ts) simple and
 * testable — the same pattern DocumentsClient already uses for uploads.
 *
 * Connection failures (ECONNREFUSED / timeout / DNS) and non-2xx upstream
 * responses are surfaced as typed errors; media.service.ts maps them to the
 * final HTTP outcome (404 vs 502).
 */

import { Injectable } from '@nestjs/common';

import { combineSignals } from '../common/abort-signals';
import { withRequestId } from '../common/request-context';

export class MediaUpstreamUnreachableError extends Error {
  constructor(cause?: unknown) {
    super('media agent unreachable');
    this.name = 'MediaUpstreamUnreachableError';
    if (cause !== undefined) {
      (this as Error & { cause?: unknown }).cause = cause;
    }
  }
}

export class MediaUpstreamHttpError extends Error {
  constructor(public readonly status: number) {
    super(`media agent returned HTTP ${status}`);
    this.name = 'MediaUpstreamHttpError';
  }
}

export interface FetchedMedia {
  buffer: Buffer;
  contentType: string;
  /**
   * The agent's own ETag. It is `{mediaId}` for the original and
   * `{mediaId}-w{width}` for a thumbnail, and the agent decides which of the
   * two it serves — a width it cannot use (svg, an already-small source) is
   * answered with the original. Forwarding the upstream value is therefore
   * the only way for the proxy to label the bytes it actually got.
   */
  etag: string;
}

function isNetworkError(err: unknown): boolean {
  // Native fetch surfaces connection refused/DNS/timeout as `TypeError: fetch failed`
  // (with a `cause` of UND_ERR_*). AbortError/TimeoutError wrap timeouts.
  if (err instanceof Error) {
    if (err.name === 'AbortError' || err.name === 'TimeoutError') return true;
    if (err.name === 'TypeError' && /fetch failed/i.test(err.message)) return true;
  }
  return false;
}

@Injectable()
export class MediaClient {
  async fetchMedia(
    endpoint: string,
    mediaId: string,
    timeoutMs: number,
    requestId?: string,
    width?: number,
  ): Promise<FetchedMedia> {
    const headers = withRequestId({ accept: 'image/*' }, requestId);
    const signal = combineSignals(AbortSignal.timeout(timeoutMs));
    const query = width === undefined ? '' : `?w=${width}`;

    let res: Response;
    try {
      res = await fetch(`${endpoint}/v1/media/${encodeURIComponent(mediaId)}${query}`, {
        method: 'GET',
        headers,
        signal,
      });
    } catch (err) {
      if (isNetworkError(err)) throw new MediaUpstreamUnreachableError(err);
      throw err;
    }
    if (!res.ok) {
      throw new MediaUpstreamHttpError(res.status);
    }
    const contentType = res.headers.get('content-type') ?? '';
    const arrayBuffer = await res.arrayBuffer();
    return {
      buffer: Buffer.from(arrayBuffer),
      contentType,
      etag: res.headers.get('etag') ?? mediaId,
    };
  }
}
