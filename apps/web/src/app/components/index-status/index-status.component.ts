/**
 * IndexStatusComponent (issue #225): how far the indexing run is and which folders the shared
 * index covers, from `GET /api/index/status` (admins only). It sits on the setup wizard and on
 * Administration → Indexing, both admin pages; it has no start button (the pages around it
 * have: they get each answer from `statusChange`).
 *
 * Polling is a `setTimeout` chain of 2 s: the next timer starts only after the previous answer
 * is in, so requests never overlap. It pauses while the tab is hidden (and fetches again when
 * the tab is visible), stops with the component, and stops once nothing runs, unless `watch` is
 * set: then it checks every 10 s while nothing runs, so a run started elsewhere (`polder index`)
 * shows up. There is always one fetch on init.
 *
 * `awaitNewRunAfter` is for a caller that has just asked for a run: the id of the last run it saw
 * before (null when there was none). While the latest run still has that id the component says
 * "Starting…" and keeps polling, for at most 60 s; after that it says calmly that indexing did
 * not appear to start, and stops. `undefined` (the default) does not wait for a run. A new value
 * starts a new wait.
 *
 * Below the state it counts the files that could not be processed and, while nothing runs, the
 * files that wait for the classifier (`filesUnclassified`, issue #401).
 *
 * When the agent says it cannot read scans (`ocrAvailable` false, issue #486) a note says so; an
 * agent that does not say gets no note.
 *
 * Accessibility: the sentence about the state sits in a polite live region; the moving counter
 * and the progress bar stay outside it, so a screen reader does not read them out every 2 s.
 * Every text from the server (a failure's reason, a folder path) is shown with interpolation,
 * as plain text, never as HTML.
 */

import {
  Component,
  DOCUMENT,
  DestroyRef,
  computed,
  effect,
  inject,
  input,
  output,
  signal,
  untracked,
} from '@angular/core';
import { TranslocoPipe } from '@jsverse/transloco';
import type { IndexRoot, IndexStatus, IndexStatusResponse } from '@polder-ai/shared-types';

import { LanguageService } from '../../i18n/language.service';
import { formatDateTime } from '../../pages/setup/setup.state';
import { IndexStatusError, IndexStatusService } from '../../services/index-status.service';

/** Wait between the end of one request and the next. */
const POLL_MS = 2000;
/** Wait between requests while nothing runs, with `watch` set. */
const IDLE_POLL_MS = 10_000;
/** How long to wait for a new run before saying that indexing did not appear to start. */
const START_WAIT_MS = 60_000;

const KEY = 'admin.indexStatus.';

/** A translation key with its parameters. */
interface Sentence {
  key: string;
  params?: Record<string, string | number>;
}

function sentenceOf(key: string, params: Record<string, string | number>): Sentence {
  return { key, params };
}

@Component({
  selector: 'pl-index-status',
  imports: [TranslocoPipe],
  template: `
    @if (forbidden()) {
      <p class="muted" data-testid="index-forbidden">{{ KEY + 'adminsOnly' | transloco }}</p>
    } @else {
      <div class="index-status" data-testid="index-status">
        <p class="sentence" role="status" aria-live="polite" data-testid="index-state">
          @if (sentence(); as s) {
            {{ s.key | transloco: s.params }}
          }
        </p>

        @if (running()) {
          <div class="counter" data-testid="index-counter">
            <progress
              [attr.max]="progressMax()"
              [attr.value]="progressValue()"
              [attr.aria-label]="KEY + 'progressLabel' | transloco"
              data-testid="index-progress"
            ></progress>
            @if (counterText(); as c) {
              <p class="numbers" data-testid="index-files">{{ c.key | transloco: c.params }}</p>
            }
          </div>
        }

        @if (status(); as st) {
          @if (st.failed > 0) {
            <p class="numbers" data-testid="index-failed-files">
              {{ KEY + 'failedFiles' | transloco: { count: st.failed } }}
            </p>
          }
          @if (unclassified() > 0) {
            <p class="numbers" data-testid="index-unclassified-files">
              {{ KEY + 'unclassifiedFiles' | transloco: { count: unclassified() } }}
            </p>
          }
          @if (st.ocrAvailable === false) {
            <p class="muted" data-testid="index-no-ocr">
              {{ KEY + (st.ocrSwitch === 'off' ? 'noOcrSwitchedOff' : 'noOcr') | transloco }}
            </p>
          }
          <div class="folders" data-testid="index-roots">
            <p class="label">{{ KEY + 'folders' | transloco }}</p>
            @if (roots().length > 0) {
              <ul>
                @for (root of roots(); track root.key) {
                  <li>
                    <code>{{ root.path }}</code>
                  </li>
                }
              </ul>
            } @else {
              <p class="muted">{{ KEY + 'noFolders' | transloco }}</p>
            }
          </div>
        }
      </div>
    }
  `,
  styles: [
    `
      .index-status {
        display: flex;
        flex-direction: column;
        gap: 8px;
      }
      p {
        margin: 0;
      }
      .sentence:empty {
        display: none;
      }
      .counter {
        display: flex;
        flex-direction: column;
        gap: 4px;
      }
      progress {
        width: 100%;
        max-width: 480px;
        accent-color: var(--pl-accent);
      }
      .numbers,
      .muted,
      .label {
        color: var(--pl-fg-muted);
        font-size: 0.88rem;
      }
      .folders ul {
        margin: 4px 0 0;
        padding-left: 18px;
      }
      code {
        font-family: var(--pl-font-mono);
        font-size: 0.82rem;
        overflow-wrap: anywhere;
      }
    `,
  ],
})
export class IndexStatusComponent {
  private readonly service = inject(IndexStatusService);
  private readonly language = inject(LanguageService);
  private readonly doc = inject(DOCUMENT);

  /**
   * The id of the last run the caller saw before it asked for a new one (null: there was none);
   * `undefined` does not wait for a run.
   */
  readonly awaitNewRunAfter = input<string | null | undefined>(undefined);

  /** Keep checking, every 10 s, while nothing runs (a page that is only about indexing). */
  readonly watch = input(false);

  /**
   * Each answer of the status route, as it comes in: null after a failed request. For a page
   * that acts on it (Administration → Indexing offers "Retry failed files").
   */
  readonly statusChange = output<IndexStatusResponse | null>();

  protected readonly KEY = KEY;

  /** The latest answer; null before the first one and after a failed request. */
  private readonly response = signal<IndexStatusResponse | null>(null);
  protected readonly forbidden = signal(false);
  private readonly failed = signal(false);
  private readonly gaveUp = signal(false);

  protected readonly status = computed<IndexStatus | null>(() => this.response()?.status ?? null);
  protected readonly roots = computed<IndexRoot[]>(() => this.status()?.roots ?? []);
  protected readonly running = computed(() => this.status()?.lastRun?.state === 'running');
  /**
   * Files that wait for the classifier (issue #401), shown when no run is going: during a run the
   * files parsed but not yet classified would count too.
   */
  protected readonly unclassified = computed(() =>
    this.running() ? 0 : (this.status()?.filesUnclassified ?? 0),
  );

  /** Still waiting for the run the caller asked for: the latest run has not changed yet. */
  private readonly awaiting = computed(() => {
    const after = this.awaitNewRunAfter();
    if (after === undefined || this.gaveUp()) return false;
    const status = this.status();
    // Without a status the agent's run cannot be seen: keep waiting until the time is up.
    return status === null || (status.lastRun?.id ?? null) === after;
  });

  protected readonly sentence = computed<Sentence | null>(() => {
    const response = this.response();
    if (this.gaveUp()) return { key: `${KEY}noStart` };
    if (response?.agent === 'unavailable') return { key: `${KEY}unavailable` };
    if (response?.agent === 'error') return { key: `${KEY}agentError` };
    if (this.awaiting()) return { key: `${KEY}starting` };
    if (this.failed()) return { key: `${KEY}loadFailed` };
    const status = this.status();
    if (status === null) return null;
    const run = status.lastRun;
    if (run === null) return { key: `${KEY}never` };
    switch (run.state) {
      case 'running':
        return { key: status.phase ? `${KEY}phase.${status.phase}` : `${KEY}running` };
      case 'finished':
        return sentenceOf(`${KEY}finished`, {
          time: formatDateTime(run.endedAt ?? run.startedAt, this.language.lang()),
        });
      case 'failed':
        return run.error
          ? sentenceOf(`${KEY}failed`, { reason: run.error })
          : { key: `${KEY}failedNoReason` };
      case 'interrupted':
        return { key: `${KEY}interrupted` };
    }
  });

  /** The counter has a total to measure against: a bar that fills, else an indeterminate one. */
  private readonly determinate = computed(() => {
    const st = this.status();
    return (
      st !== null &&
      st.phase !== 'embed' &&
      st.filesDone !== null &&
      st.filesTotal !== null &&
      st.filesTotal > 0
    );
  });
  protected readonly progressMax = computed(() =>
    this.determinate() ? this.status()!.filesTotal : null,
  );
  protected readonly progressValue = computed(() =>
    this.determinate() ? this.status()!.filesDone : null,
  );
  protected readonly counterText = computed<Sentence | null>(() => {
    const st = this.status();
    if (st === null || st.phase === 'embed' || st.filesDone === null) return null;
    return st.filesTotal === null
      ? sentenceOf(`${KEY}files`, { done: st.filesDone })
      : sentenceOf(`${KEY}filesOf`, { done: st.filesDone, total: st.filesTotal });
  });

  private readonly abort = new AbortController();
  private timer: ReturnType<typeof setTimeout> | null = null;
  private inFlight = false;
  /** A restart came while a request was under way: fetch again as soon as it is answered. */
  private rerun = false;
  /** Nothing is left to poll for; a restart or a new run to wait for starts it again. */
  private stopped = false;
  private destroyed = false;
  /** The last answer said a run is running (kept over a failed request). */
  private wasRunning = false;
  private waitStartedAt = 0;

  constructor() {
    const onVisibility = (): void => this.visibilityChanged();
    this.doc.addEventListener('visibilitychange', onVisibility);
    inject(DestroyRef).onDestroy(() => {
      this.destroyed = true;
      this.clearTimer();
      this.abort.abort();
      this.doc.removeEventListener('visibilitychange', onVisibility);
    });

    // The first fetch, and a new wait whenever the caller asks for another run.
    effect(() => {
      this.awaitNewRunAfter();
      untracked(() => this.restart());
    });
  }

  private restart(): void {
    this.waitStartedAt = Date.now();
    this.gaveUp.set(false);
    this.stopped = false;
    this.clearTimer();
    if (this.inFlight) {
      this.rerun = true;
    } else {
      void this.fetchOnce();
    }
  }

  private async fetchOnce(): Promise<void> {
    if (this.inFlight || this.destroyed) return;
    this.inFlight = true;
    try {
      const response = await this.service.status(this.abort.signal);
      this.forbidden.set(false);
      this.failed.set(false);
      this.response.set(response);
      this.statusChange.emit(response);
      this.wasRunning = response.status?.lastRun?.state === 'running';
      if (this.awaiting() && Date.now() - this.waitStartedAt >= START_WAIT_MS) {
        this.gaveUp.set(true);
      }
    } catch (err) {
      if (this.destroyed || (err instanceof DOMException && err.name === 'AbortError')) return;
      this.response.set(null);
      this.statusChange.emit(null);
      if (err instanceof IndexStatusError && err.forbidden) {
        this.forbidden.set(true);
      } else {
        this.forbidden.set(false);
        this.failed.set(true);
      }
    } finally {
      this.inFlight = false;
    }
    this.scheduleNext();
  }

  private scheduleNext(): void {
    if (this.destroyed) return;
    if (this.rerun) {
      this.rerun = false;
      void this.fetchOnce();
      return;
    }
    // A failed request goes on only for a run that was running or one that is awaited, or
    // slowly when watching.
    const active = this.wasRunning || this.awaiting();
    if (this.forbidden() || !(active || this.watch())) {
      this.stopped = true;
      return;
    }
    // A hidden tab waits; the visibility listener fetches again.
    if (this.doc.hidden) return;
    this.timer = setTimeout(
      () => {
        this.timer = null;
        void this.fetchOnce();
      },
      active ? POLL_MS : IDLE_POLL_MS,
    );
  }

  private visibilityChanged(): void {
    if (this.doc.hidden) {
      this.clearTimer();
    } else if (!this.stopped && this.timer === null && !this.inFlight && !this.destroyed) {
      void this.fetchOnce();
    }
  }

  private clearTimer(): void {
    if (this.timer !== null) {
      clearTimeout(this.timer);
      this.timer = null;
    }
  }
}
