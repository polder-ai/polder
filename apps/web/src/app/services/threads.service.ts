/**
 * Signal-based store for the user's chat threads.
 *
 * Wraps the thread CRUD endpoints from {@link ApiService} and exposes a
 * deterministic, sorted-by-`updatedAt`-desc view to the sidebar.
 *
 * Lifecycle:
 *   - `loadThreads()` is called once on bootstrap and then re-called by
 *     {@link ChatService} whenever a streaming `done` event carries a
 *     `thread` payload (a new message was persisted, the BE may have created
 *     a thread + bumped `updatedAt`).
 *   - `selectThread(id)` only updates the `activeThreadId` signal. Loading
 *     the message history into the chat surface is owned by `ChatService`,
 *     whose resource follows `activeThreadId` (via `loadDetail(id)`).
 *   - A list load that failed is repeated once when the gateway comes back
 *     after an outage the connectivity poll saw.
 *
 * Errors are surfaced via the `error` signal but never crash the FE — the
 * sidebar gracefully falls back to whatever list it last managed to load.
 *
 * Deleting a thread takes its row away at once, but leaves the conversation on
 * screen (the active thread) until the gateway confirmed the delete: a chat
 * with files (#413) cannot be deleted while the filesystem agent is down (503
 * `project_agent_unavailable`, 502 `project_agent_error`). A failed delete
 * puts the row back and says why in `deleteNotice`.
 */

import { HttpErrorResponse } from '@angular/common/http';
import { Service, computed, inject, signal } from '@angular/core';
import { TranslocoService } from '@jsverse/transloco';
import { Observable, catchError, tap, throwError } from 'rxjs';
import type {
  CreateThreadResponse,
  ListThreadsResponse,
  Thread,
  ThreadDetailResponse,
} from '@polder-ai/shared-types';

import { bodyCode } from '../i18n/error-texts';
import { type I18nText, i18nText } from '../i18n/i18n-text';
import { ApiService } from './api.service';
import { onGatewayReconnect } from './gateway-reconnect.util';

@Service()
export class ThreadsService {
  private readonly api = inject(ApiService);
  private readonly transloco = inject(TranslocoService);

  private readonly _threads = signal<Thread[]>([]);
  private readonly _activeThreadId = signal<string | null>(null);
  private readonly _loading = signal<boolean>(false);
  private readonly _error = signal<string | null>(null);
  private readonly _deleteNotice = signal<I18nText | null>(null);
  /** True when the last list load failed; a gateway comeback loads it again. */
  private listFailed = false;

  /** Threads sorted by `updatedAt` desc (most recent first). */
  readonly threads = computed(() => [...this._threads()].sort((a, b) => b.updatedAt - a.updatedAt));
  readonly activeThreadId = this._activeThreadId.asReadonly();
  readonly loading = this._loading.asReadonly();
  readonly error = this._error.asReadonly();
  /** Why the last delete failed (the chat stayed), until the next delete or dismissal. */
  readonly deleteNotice = this._deleteNotice.asReadonly();

  constructor() {
    // Loaded while the gateway was down: once it is back, load the list
    // again, so the sidebar fills without a page reload.
    onGatewayReconnect(() => {
      if (this.listFailed && !this._loading()) {
        this.loadThreads();
      }
    });
  }

  /* -------------------------------------------------------------- store ops */

  /**
   * Fetches the current thread list and replaces the in-memory store with
   * it. A failed load (the gateway is down, or throttles a refresh after an
   * answer) keeps the list as it was and reports the failure via `error`.
   */
  loadThreads(): void {
    this._loading.set(true);
    this._error.set(null);
    this.api.listThreads().subscribe({
      next: (res: ListThreadsResponse) => {
        this.listFailed = false;
        this._threads.set(res.threads ?? []);
        this._loading.set(false);
      },
      error: (err: unknown) => {
        this.listFailed = true;
        this._error.set(this.describe(err));
        this._loading.set(false);
      },
    });
  }

  /** Alias for ChatService side-effects after a `done` event. */
  refresh(): void {
    this.loadThreads();
  }

  /** Selects a thread (FE-only state — does not load detail). */
  selectThread(id: string | null): void {
    this._activeThreadId.set(id);
  }

  /** Creates a new thread on the BE; selects it on success. */
  createThread(title?: string): Observable<Thread> {
    return new Observable<Thread>((subscriber) => {
      this.api
        .createThread(title ? { title } : {})
        .pipe(
          catchError((err: unknown) => {
            const msg = this.describe(err);
            this._error.set(msg);
            return throwError(() => new Error(msg));
          }),
        )
        .subscribe({
          next: (res: CreateThreadResponse) => {
            const t = res.thread;
            this.adoptThread(t);
            subscriber.next(t);
            subscriber.complete();
          },
          error: (err) => subscriber.error(err),
        });
    });
  }

  /**
   * Puts `thread`, created elsewhere, at the top of the list and makes it the active one.
   * ChatService.startThread uses it for an empty chat that gets a file (#413), after it bound
   * the surface to the thread, so the surface is not reloaded.
   */
  adoptThread(thread: Thread): void {
    this._threads.update((arr) => [thread, ...arr.filter((x) => x.id !== thread.id)]);
    this._activeThreadId.set(thread.id);
  }

  /** Renames a thread; optimistic local update, rolls back on failure. */
  renameThread(id: string, title: string): Observable<void> {
    const prev = this._threads();
    this._threads.update((arr) =>
      arr.map((t) => (t.id === id ? { ...t, title, updatedAt: Date.now() } : t)),
    );
    return new Observable<void>((subscriber) => {
      this.api
        .renameThread(id, { title })
        .pipe(
          catchError((err: unknown) => {
            this._threads.set(prev);
            const msg = this.describe(err);
            this._error.set(msg);
            return throwError(() => new Error(msg));
          }),
        )
        .subscribe({
          next: () => {
            subscriber.next();
            subscriber.complete();
          },
          error: (err) => subscriber.error(err),
        });
    });
  }

  /**
   * Deletes a thread: its row goes at once (and comes back on failure, with `deleteNotice`);
   * the active thread is let go only once the gateway confirmed the delete.
   */
  deleteThread(id: string): Observable<void> {
    const prev = this._threads();
    this._threads.update((arr) => arr.filter((t) => t.id !== id));
    this._deleteNotice.set(null);
    return new Observable<void>((subscriber) => {
      this.api
        .deleteThread(id)
        .pipe(
          catchError((err: unknown) => {
            this._threads.set(prev);
            const msg = this.describe(err);
            this._error.set(msg);
            this._deleteNotice.set(deleteFailedText(err));
            return throwError(() => new Error(msg));
          }),
        )
        .subscribe({
          next: () => {
            if (this._activeThreadId() === id) {
              this._activeThreadId.set(null);
            }
            subscriber.next();
            subscriber.complete();
          },
          error: (err) => subscriber.error(err),
        });
    });
  }

  /** Closes the notice of a failed delete. */
  dismissDeleteNotice(): void {
    this._deleteNotice.set(null);
  }

  /** Loads full detail for a thread (used by ChatService when switching). */
  loadDetail(id: string): Observable<ThreadDetailResponse> {
    return this.api.getThread(id).pipe(
      tap({
        next: (res) => {
          // The detail call also returns the canonical thread metadata; keep
          // the local cache in sync so e.g. messageCount stays accurate.
          this._threads.update((arr) => {
            const next = arr.filter((t) => t.id !== res.thread.id);
            return [res.thread, ...next];
          });
        },
        error: (err: unknown) => this._error.set(this.describe(err)),
      }),
    );
  }

  /**
   * Called by ChatService when a streaming `done` event arrives with a
   * `thread` payload. Selects the thread (no-op if already selected) and
   * refreshes the list so titles + updatedAt reflect the new turn.
   */
  onChatDoneWithThread(threadId: string): void {
    this._activeThreadId.set(threadId);
    this.refresh();
  }

  private describe(err: unknown): string {
    if (err && typeof err === 'object' && 'message' in err) {
      const msg = (err as { message?: unknown }).message;
      if (typeof msg === 'string') {
        return msg;
      }
    }
    return this.transloco.translate('errors.unknown');
  }
}

/**
 * Why a delete failed: the chat's files could not be deleted (the filesystem agent, #413),
 * or the chat itself could not be.
 */
function deleteFailedText(err: unknown): I18nText {
  const code = err instanceof HttpErrorResponse ? bodyCode(err.error) : null;
  return code === 'project_agent_unavailable' || code === 'project_agent_error'
    ? i18nText('chat.sidebar.deleteFilesFailed')
    : i18nText('chat.sidebar.deleteFailed');
}
