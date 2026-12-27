/**
 * OcrSwitchComponent: "Read scanned documents (OCR)" in Administration → Settings (issue #472).
 *
 * OCR makes indexing slower, so an administrator can turn it off and on. The state comes from the
 * documents agent itself, through the index status (`ocrSwitch`, `ocrAvailable`): on, on without a
 * usable Tesseract, off, or off in the agent's own configuration, which the switch cannot
 * overrule (no button then). A change is the `ocr` setup job of the gateway (`POST
 * /api/setup/ocr`, single-user mode only): it stores the choice and restarts the agent. The
 * section lives outside the settings form, like OfficeFilesComponent, whose pattern it follows.
 *
 * After a change the state is read again until the restarted agent reports it, at most
 * REFRESH_TRIES times. Focus moves to the outcome or the error. A change applies at the next
 * indexing run (`_reread_after_ocr_switch` in the agent).
 */

import {
  Component,
  DestroyRef,
  ElementRef,
  Injector,
  afterNextRender,
  computed,
  inject,
  signal,
} from '@angular/core';
import { TranslocoPipe } from '@jsverse/transloco';
import type { IndexOcrSwitch, SetupJob, SetupOcrResult } from '@polder-ai/shared-types';

import { type I18nText, i18nText } from '../../i18n/i18n-text';
import { I18nTextPipe } from '../../i18n/i18n-text.pipe';
import { BrandingService } from '../../services/branding.service';
import { IndexStatusService } from '../../services/index-status.service';
import { SetupApiError, SetupApiService } from '../setup/setup-api.service';
import { SetupJobComponent } from '../setup/setup-job.component';
import { Poller, SETUP_POLL_INTERVALS, pollFailure } from '../setup/setup.state';

/** How often the state is asked for before the page says that it is not known. */
export const REFRESH_TRIES = 20;

/** What the agent last said; `available` is undefined while it has not said it. */
interface OcrState {
  setting: IndexOcrSwitch;
  available?: boolean;
}

function isAbort(err: unknown): boolean {
  return err instanceof DOMException && err.name === 'AbortError';
}

@Component({
  selector: 'pl-ocr-switch',
  imports: [TranslocoPipe, I18nTextPipe, SetupJobComponent],
  template: `
    <section class="ocr" aria-labelledby="ocr-title" data-testid="ocr">
      <h2 id="ocr-title">{{ 'admin.ocr.title' | transloco }}</h2>
      <p class="hint">{{ 'admin.ocr.intro' | transloco: product() }}</p>

      @if (notHere()) {
        <p class="hint" data-testid="ocr-not-here">{{ 'admin.libreoffice.notHere' | transloco }}</p>
      } @else {
        <p class="state" role="status" aria-live="polite" data-testid="ocr-state">
          {{ stateKey() | transloco: product() }}
        </p>
        @if (outcomeKey(); as key) {
          <p role="status" aria-live="polite" tabindex="-1" data-testid="ocr-outcome">
            {{ key | transloco: product() }}
          </p>
        }
        @if (showJob(); as j) {
          <div tabindex="-1" data-testid="ocr-job">
            <pl-setup-job [job]="j" [cancellable]="false" />
          </div>
        }
        @if (error(); as e) {
          <p class="error" role="alert" tabindex="-1" data-testid="ocr-error">{{ e | plText }}</p>
        }

        @switch (state()?.setting) {
          @case ('on') {
            <button
              type="button"
              class="pl-btn"
              aria-describedby="ocr-title"
              data-testid="ocr-off"
              [disabled]="busy()"
              (click)="change(false)"
            >
              {{ 'admin.ocr.turnOff' | transloco }}
            </button>
          }
          @case ('off') {
            <button
              type="button"
              class="pl-btn"
              aria-describedby="ocr-title"
              data-testid="ocr-on"
              [disabled]="busy()"
              (click)="change(true)"
            >
              {{ 'admin.ocr.turnOn' | transloco }}
            </button>
          }
          @case ('config_off') {}
          @default {
            @if (!loading()) {
              <button type="button" class="pl-btn" data-testid="ocr-check" (click)="load()">
                {{ 'admin.ocr.check' | transloco }}
              </button>
            }
          }
        }
        <p class="hint" data-testid="ocr-after">{{ 'admin.ocr.after' | transloco }}</p>
      }
    </section>
  `,
  styles: [
    `
      .ocr {
        border: 1px solid var(--pl-border);
        border-radius: 8px;
        padding: 12px 16px 16px;
        margin: 0 0 16px;
      }
      h2 {
        font-size: 1rem;
        margin: 0 0 8px;
      }
      p {
        margin: 8px 0;
      }
      .hint {
        color: var(--pl-fg-muted);
      }
      .state {
        font-weight: 500;
      }
      .error {
        color: var(--pl-danger);
      }
    `,
  ],
})
export class OcrSwitchComponent {
  private readonly api = inject(SetupApiService);
  private readonly index = inject(IndexStatusService);
  private readonly branding = inject(BrandingService);
  private readonly intervals = inject(SETUP_POLL_INTERVALS);
  private readonly host = inject<ElementRef<HTMLElement>>(ElementRef);
  private readonly injector = inject(Injector);
  private readonly abort = new AbortController();
  private readonly statePoller = new Poller(() => this.readState(), this.intervals.job);
  private readonly jobPoller = new Poller(() => this.readJob(), this.intervals.job);
  private jobId: string | null = null;
  private triesLeft = 0;
  /** The change the agent has to report before the state counts as read; null for none. */
  private expected: IndexOcrSwitch | null = null;

  protected readonly product = computed(() => ({ product: this.branding.name() }));
  protected readonly state = signal<OcrState | null>(null);
  protected readonly loading = signal(false);
  protected readonly busy = signal(false);
  protected readonly job = signal<SetupJob | null>(null);
  protected readonly outcomeKey = signal<string | null>(null);
  protected readonly error = signal<I18nText | null>(null);
  /** The setup routes do not exist here: sign-in is on. */
  protected readonly notHere = signal(false);

  protected readonly stateKey = computed(() => {
    const state = this.state();
    if (state === null) return this.loading() ? 'admin.ocr.stateLoading' : 'admin.ocr.stateUnknown';
    if (state.setting === 'config_off') return 'admin.ocr.stateConfigOff';
    if (state.setting === 'off') return 'admin.ocr.stateOff';
    return state.available === false ? 'admin.ocr.stateNoProgram' : 'admin.ocr.stateOn';
  });

  /** The job to show: while it runs, or when it failed (its error text). */
  protected readonly showJob = computed(() => {
    const job = this.job();
    return job !== null && (job.state === 'running' || job.state === 'failed') ? job : null;
  });

  constructor() {
    inject(DestroyRef).onDestroy(() => {
      this.statePoller.stop();
      this.jobPoller.stop();
      this.abort.abort();
    });
    this.load();
  }

  /** Reads the state from the agent, trying again while it does not answer. */
  protected load(): void {
    this.triesLeft = REFRESH_TRIES;
    this.loading.set(true);
    this.statePoller.start();
  }

  protected async change(enabled: boolean): Promise<void> {
    if (this.busy()) return;
    this.statePoller.stop();
    this.expected = null;
    this.busy.set(true);
    this.loading.set(false);
    this.outcomeKey.set(null);
    this.error.set(null);
    this.job.set(null);
    try {
      this.jobId = (await this.api.ocr({ enabled }, this.abort.signal)).id;
      this.jobPoller.start();
    } catch (err) {
      this.failed(err);
    }
  }

  private async readState(): Promise<boolean> {
    this.triesLeft--;
    let next: OcrState | null = null;
    try {
      const status = (await this.index.status(this.abort.signal)).status;
      if (status?.ocrSwitch !== undefined) {
        next = { setting: status.ocrSwitch, available: status.ocrAvailable };
      }
    } catch (err) {
      if (isAbort(err)) return false;
    }
    // A change began while this request was under way: its answer is out of date.
    if (this.busy()) return false;
    if (next !== null && (this.expected === null || next.setting === this.expected)) {
      this.state.set(next);
    } else if (this.triesLeft > 0) {
      return true;
    }
    this.loading.set(false);
    return false;
  }

  private async readJob(): Promise<boolean | 'backoff'> {
    if (this.jobId === null) return false;
    let job: SetupJob;
    try {
      job = await this.api.job(this.jobId, this.abort.signal);
    } catch (err) {
      if (isAbort(err)) return false;
      if (!(err instanceof SetupApiError)) return true;
      if (!err.signIn && err.code !== 'job_not_found') {
        const next = pollFailure(err.status);
        if (next === 'backoff') return 'backoff';
        if (next === 'retry') return true;
      }
      this.failed(err);
      return false;
    }
    this.job.set(job);
    if (job.state === 'running') return true;
    this.ended(job);
    return false;
  }

  private ended(job: SetupJob): void {
    this.busy.set(false);
    const done =
      job.kind === 'ocr' && job.state === 'succeeded'
        ? (job.result as SetupOcrResult | null)
        : null;
    if (done !== null) {
      const setting = done.enabled ? 'on' : 'off';
      const restarted = (done.restarted?.length ?? 0) > 0;
      this.state.set({ setting });
      this.outcomeKey.set(`admin.ocr.outcome.${setting}${restarted ? 'Restarted' : 'Later'}`);
      // Without a restart no agent reports the new setting yet.
      if (restarted) {
        this.expected = setting;
        this.load();
      }
    } else if (job.state === 'failed' && job.progress?.step === 'restart') {
      // The choice is saved; only the restart failed.
      this.job.set(null);
      this.outcomeKey.set('admin.ocr.outcome.restartFailed');
      this.load();
    } else if (job.state !== 'failed') {
      this.load();
    }
    this.focusResult();
  }

  private failed(err: unknown): void {
    this.busy.set(false);
    if (isAbort(err)) return;
    if (err instanceof SetupApiError && err.signIn) {
      this.notHere.set(true);
      return;
    }
    this.job.set(null);
    this.error.set(err instanceof SetupApiError ? err.text : i18nText('errors.network'));
    this.focusResult();
  }

  /** Moves focus to what the change ended with: the button that had it may be gone. */
  private focusResult(): void {
    afterNextRender(
      () =>
        this.host.nativeElement
          .querySelector<HTMLElement>(
            '[data-testid="ocr-outcome"], [data-testid="ocr-error"], [data-testid="ocr-job"]',
          )
          ?.focus(),
      { injector: this.injector },
    );
  }
}
