/**
 * Web client for the index status (`GET /api/index/status`, issue #225): how far the filesystem
 * agent's indexing run is and which folders the shared index covers. The gateway answers admins
 * only (403 for everyone else) and never caches the answer; the pages that show it are a
 * convenience, the gateway is the boundary.
 *
 * Transport is the shared API fetch (`http/api-transport.ts`). A failure becomes an
 * IndexStatusError with the HTTP status (0 for a network failure) and the usual text for it
 * (`errors.*`); a 401 or 403 means this session may not read the status.
 */

import { Service } from '@angular/core';
import type { IndexStatusResponse } from '@polder-ai/shared-types';

import { environment } from '../../environments/environment';
import { injectApiFetch } from '../http/api-transport';
import { httpErrorText } from '../i18n/error-texts';
import { type I18nText, i18nText } from '../i18n/i18n-text';

export class IndexStatusError extends Error {
  constructor(
    /** The HTTP status; 0 when the gateway could not be reached. */
    readonly status: number,
    /** What to show, as a translation key. */
    readonly text: I18nText,
  ) {
    super(text.key);
    this.name = 'IndexStatusError';
  }

  /** This session may not read the index status (not signed in, or not an admin). */
  get forbidden(): boolean {
    return this.status === 401 || this.status === 403;
  }
}

@Service()
export class IndexStatusService {
  private readonly apiFetch = injectApiFetch();
  private readonly url = `${environment.apiBaseUrl}/api/index/status`;

  /** The current index status; rejects with an IndexStatusError (or an AbortError on `signal`). */
  async status(signal?: AbortSignal): Promise<IndexStatusResponse> {
    let res: Response;
    try {
      res = await this.apiFetch(this.url, {
        method: 'GET',
        headers: { Accept: 'application/json' },
        cache: 'no-store',
        signal,
      });
    } catch (err) {
      if (err instanceof DOMException && err.name === 'AbortError') throw err;
      throw new IndexStatusError(0, i18nText('errors.network'));
    }
    let body: unknown = null;
    try {
      body = await res.json();
    } catch {
      // Not JSON: a proxy or error page; the status decides.
    }
    if (!res.ok) throw new IndexStatusError(res.status, httpErrorText(res.status, body));
    if (!isIndexStatusResponse(body)) {
      throw new IndexStatusError(res.status, i18nText('errors.unknown'));
    }
    return body;
  }
}

function isIndexStatusResponse(body: unknown): body is IndexStatusResponse {
  if (body === null || typeof body !== 'object') return false;
  const agent = (body as { agent?: unknown }).agent;
  return agent === 'ok' || agent === 'unavailable' || agent === 'error';
}
