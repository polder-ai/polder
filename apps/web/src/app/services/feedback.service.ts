/**
 * Ratings of answers (#299, ADR 0031): the user's own, and what users shared for an administrator.
 *
 * Only code that loads lazily uses this service: the rating controls and the administration page.
 */

import { Service } from '@angular/core';
import type {
  FeedbackExport,
  FeedbackExportRequest,
  FeedbackListResponse,
  MessageFeedback,
  MessageFeedbackRequest,
} from '@polder-ai/shared-types';

import { environment } from '../../environments/environment';
import { injectApiFetch } from '../http/api-transport';
import { httpErrorText } from '../i18n/error-texts';
import { type I18nText, i18nText } from '../i18n/i18n-text';
import type { StoredAnswer } from '../models/chat-message.model';

export class FeedbackError extends Error {
  constructor(
    /** The HTTP status; 0 when the gateway could not be reached. */
    readonly status: number,
    /** What to show, as a translation key. */
    readonly text: I18nText,
  ) {
    super(text.key);
    this.name = 'FeedbackError';
  }
}

/** What to show for anything a method of FeedbackService threw. */
export function feedbackErrorText(err: unknown): I18nText {
  return err instanceof FeedbackError ? err.text : i18nText('errors.unknown');
}

@Service()
export class FeedbackService {
  private readonly apiFetch = injectApiFetch();
  private readonly api = `${environment.apiBaseUrl}/api`;

  /** Stores the caller's rating of `answer` in place of an earlier one. */
  rate(answer: StoredAnswer, rating: MessageFeedbackRequest): Promise<MessageFeedback> {
    return this.call('PUT', this.ratingPath(answer), rating);
  }

  /** Removes the caller's rating of `answer`, also for the administrators. */
  async unrate(answer: StoredAnswer): Promise<void> {
    await this.call('DELETE', this.ratingPath(answer));
  }

  /**
   * Administrators: one page of the ratings users shared, the newest first; pass the previous
   * page's `nextCursor` for the next, older one.
   */
  shared(cursor?: string | null): Promise<FeedbackListResponse> {
    return this.call(
      'GET',
      cursor ? `/feedback?cursor=${encodeURIComponent(cursor)}` : '/feedback',
    );
  }

  /** Administrators: the chosen ratings as a question set for `tools/eval_citations.py`. */
  export(request: FeedbackExportRequest): Promise<FeedbackExport> {
    return this.call('POST', '/feedback/export', request);
  }

  /** Administrators: takes one shared rating off the list. */
  async remove(id: string): Promise<void> {
    await this.call('DELETE', `/feedback/${encodeURIComponent(id)}`);
  }

  private ratingPath({ threadId, messageId }: StoredAnswer): string {
    return `/threads/${encodeURIComponent(threadId)}/messages/${encodeURIComponent(messageId)}/feedback`;
  }

  private async call<T>(method: string, path: string, body?: unknown): Promise<T> {
    let res: Response;
    try {
      res = await this.apiFetch(this.api + path, {
        method,
        headers: {
          Accept: 'application/json',
          ...(body === undefined ? {} : { 'Content-Type': 'application/json' }),
        },
        cache: 'no-store',
        ...(body === undefined ? {} : { body: JSON.stringify(body) }),
      });
    } catch {
      throw new FeedbackError(0, i18nText('errors.network'));
    }
    let answer: unknown = null;
    try {
      answer = await res.json();
    } catch {
      // 204, or not JSON: a proxy or error page; the status decides.
    }
    if (!res.ok) throw new FeedbackError(res.status, httpErrorText(res.status, answer));
    return answer as T;
  }
}
