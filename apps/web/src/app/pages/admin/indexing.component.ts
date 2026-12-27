/**
 * IndexingPageComponent: Administration → Indexing (issue #225). Shows how far the indexing run
 * is and which folders the shared index covers (IndexStatusComponent). The component keeps
 * checking while nothing runs, so a run started elsewhere (`polder index`) shows up without a
 * reload; the setup wizard starts the first run.
 *
 * "Retry failed files" (issue #402) starts a run that also parses the files whose last parse
 * failed, for example after OCR or LibreOffice was set up: the same as `polder index
 * --retry-failed`, without a terminal. While the agent cannot read scans the hint leaves OCR out
 * (issue #486): turning it on reads those files again by itself. It shows only when the agent reports files to retry
 * (`filesToRetry` > 0), names how many, and is disabled while a run is going. It uses
 * `POST /api/setup/index` with `{retryFailed: true}`, which the gateway answers to an admin in
 * single-user mode only: with sign-in on, the page says to use the command instead.
 */

import { Component, computed, inject, signal } from '@angular/core';
import { TranslocoPipe } from '@jsverse/transloco';
import type { IndexStatusResponse } from '@polder-ai/shared-types';

import { IndexStatusComponent } from '../../components/index-status/index-status.component';
import { I18nTextPipe } from '../../i18n/i18n-text.pipe';
import { type I18nText, i18nText } from '../../i18n/i18n-text';
import { SetupApiError, SetupApiService } from '../setup/setup-api.service';

/** A refusal of the retry as the page shows it. */
interface RetryError {
  text: I18nText;
  /** The server's English reason, as plain text. */
  message: string | null;
}

@Component({
  selector: 'pl-indexing',
  imports: [TranslocoPipe, I18nTextPipe, IndexStatusComponent],
  template: `
    <div class="page">
      <h1>{{ 'admin.indexing.title' | transloco }}</h1>
      <p class="intro">{{ 'admin.indexing.intro' | transloco }}</p>
      <pl-index-status
        [watch]="true"
        [awaitNewRunAfter]="awaitAfter()"
        (statusChange)="latest.set($event)"
      />

      @if (retryCount() > 0) {
        <section class="retry" data-testid="retry-section">
          <p id="retry-hint" class="hint">{{ retryHint() | transloco }}</p>
          <button
            type="button"
            class="pl-btn"
            aria-describedby="retry-hint"
            data-testid="retry-failed"
            [disabled]="busy() || running()"
            (click)="retry()"
          >
            {{ 'admin.indexing.retryButton' | transloco: { count: retryCount() } }}
          </button>
          @if (running()) {
            <p class="hint" data-testid="retry-running">
              {{ 'admin.indexing.retryRunning' | transloco }}
            </p>
          }
          @if (answerKey(); as key) {
            <p role="status" data-testid="retry-answer">
              {{ key | transloco: { count: answer()?.count } }}
            </p>
          }
          @if (error(); as err) {
            <div class="error" role="alert" data-testid="retry-error">
              <p>{{ err.text | plText }}</p>
              @if (err.message) {
                <p class="hint" data-testid="retry-error-message">{{ err.message }}</p>
              }
            </div>
          }
        </section>
      }
    </div>
  `,
  styles: [
    `
      .page {
        max-width: 640px;
      }
      h1 {
        font-size: 1.2rem;
        margin: 0 0 8px;
      }
      .intro {
        margin: 0 0 16px;
        color: var(--pl-fg-muted);
        font-size: 0.88rem;
      }
      .retry {
        margin-top: 20px;
        display: flex;
        flex-direction: column;
        align-items: flex-start;
        gap: 8px;
      }
      .retry p {
        margin: 0;
      }
      .hint {
        color: var(--pl-fg-muted);
        font-size: 0.88rem;
      }
    `,
  ],
})
export class IndexingPageComponent {
  private readonly api = inject(SetupApiService);

  /** The latest answer of the index status route (from IndexStatusComponent). */
  protected readonly latest = signal<IndexStatusResponse | null>(null);
  protected readonly busy = signal(false);
  protected readonly error = signal<RetryError | null>(null);
  protected readonly answer = signal<{
    index: 'started' | 'already-running';
    count: number | null;
  } | null>(null);
  /** The run to wait for after a start (see IndexStatusComponent.awaitNewRunAfter). */
  protected readonly awaitAfter = signal<string | null | undefined>(undefined);

  /** The sentence for the answer: the count when run-all gave one. */
  protected readonly answerKey = computed(() => {
    const a = this.answer();
    if (a === null) return null;
    if (a.index === 'already-running') return 'admin.indexing.retryAlreadyRunning';
    return a.count === null ? 'admin.indexing.retryStarted' : 'admin.indexing.retryStartedCount';
  });

  /** Files whose last parse failed; 0 when the agent does not say. */
  protected readonly retryCount = computed(() => this.latest()?.status?.filesToRetry ?? 0);
  protected readonly retryHint = computed(() =>
    this.latest()?.status?.ocrAvailable === false
      ? 'admin.indexing.retryHintNoOcr'
      : 'admin.indexing.retryHint',
  );
  protected readonly running = computed(() => this.latest()?.status?.lastRun?.state === 'running');

  protected async retry(): Promise<void> {
    if (this.busy()) return;
    this.busy.set(true);
    this.error.set(null);
    this.answer.set(null);
    const before = this.latest()?.status?.lastRun?.id ?? null;
    try {
      const res = await this.api.index(undefined, { retryFailed: true });
      // A run that was going already is the one to show: there is no new run to wait for.
      this.awaitAfter.set(res.index === 'started' ? before : undefined);
      this.answer.set({ index: res.index, count: res.filesToRetry ?? null });
    } catch (err) {
      this.error.set(toRetryError(err));
    } finally {
      this.busy.set(false);
    }
  }
}

function toRetryError(err: unknown): RetryError {
  if (err instanceof SetupApiError) {
    // The setup routes answer 404 with sign-in on: the command line is the way then.
    if (err.signIn) return { text: i18nText('admin.indexing.retryNeedsCommand'), message: null };
    return { text: err.text, message: err.serverMessage };
  }
  return { text: i18nText('errors.unknown'), message: null };
}
