/**
 * SetupJobComponent: one setup job's progress in the wizard (issue #48): the step it is at
 * ("step 2 of 3" and run-all's text for it), the model and file of a download or a pack
 * import, the bytes so far against the total as a progress bar, the rate and the time left,
 * and why it failed.
 *
 * Every text from the server (the step, the file, the error) is rendered with interpolation,
 * as plain text. A step id the page knows (`setup.job.steps.<id>`) shows its translated name;
 * an unknown one (a newer server) shows as it is. So does the error: a code the page knows
 * (`errorCode`, `setup.job.errors.<code>`, #261) shows in the page language, any other error as
 * run-all wrote it. The step line is a polite live region, so a
 * screen reader hears each new step without hearing every byte count; the bar carries its value
 * itself.
 */

import { Component, computed, inject, input, output } from '@angular/core';
import { TranslocoPipe } from '@jsverse/transloco';
import type { SetupJob } from '@polder-ai/shared-types';

import { I18nTextPipe } from '../../i18n/i18n-text.pipe';
import { LanguageService } from '../../i18n/language.service';
import { jobErrorText } from './setup-texts';
import { formatBytes, formatDuration, percentDone, stepNameKey } from './setup.state';

@Component({
  selector: 'pl-setup-job',
  imports: [TranslocoPipe, I18nTextPipe],
  template: `
    @let j = job();
    @let p = j.progress;
    <div class="job" [attr.data-testid]="'job-' + j.kind" [attr.data-state]="j.state">
      <p class="step" role="status" aria-live="polite" data-testid="job-step">
        @if (p) {
          {{ 'setup.job.step' | transloco: { index: p.step_index, steps: p.steps } }}
          <span class="server-text" data-testid="job-step-text">{{
            stepKey() ? (stepKey()! | transloco) : p.step
          }}</span>
        } @else if (j.state === 'running') {
          {{ 'setup.job.starting' | transloco }}
        }
        @if (j.state === 'succeeded') {
          {{ 'setup.job.succeeded' | transloco }}
        } @else if (j.state === 'cancelled') {
          {{ 'setup.job.cancelled' | transloco }}
        }
      </p>

      @if (p?.file; as file) {
        <p class="file">
          {{ 'setup.job.file' | transloco }}
          <code data-testid="job-file">{{ file }}</code>
          @if (p?.model; as model) {
            <span class="muted">({{ model }})</span>
          }
        </p>
      }

      @if (bytes(); as b) {
        @let pct = percent();
        @if (pct !== null) {
          <progress
            max="100"
            [value]="pct"
            [attr.aria-label]="'setup.job.progressLabel' | transloco"
            data-testid="job-bar"
          ></progress>
        }
        <p class="numbers" data-testid="job-bytes">
          @if (b.total) {
            {{ 'setup.job.bytesOf' | transloco: { done: b.done, total: b.total } }}
          } @else {
            {{ 'setup.job.bytes' | transloco: { done: b.done } }}
          }
          @if (rate(); as r) {
            · {{ 'setup.job.rate' | transloco: { rate: r } }}
          }
          @if (eta(); as e) {
            · {{ 'setup.job.eta' | transloco: { eta: e } }}
          }
        </p>
      }

      @if (j.state === 'failed') {
        <div class="error" role="alert" data-testid="job-error">
          <p>{{ 'setup.job.failed' | transloco }}</p>
          @if (errorText(); as error) {
            <p class="server-text" data-testid="job-error-text">{{ error | plText }}</p>
          }
        </div>
      }

      @if (j.state === 'running' && cancellable()) {
        <button type="button" class="pl-btn" data-testid="job-cancel" (click)="cancel.emit()">
          {{ 'setup.job.cancel' | transloco }}
        </button>
      }
    </div>
  `,
  styles: [
    `
      .job {
        display: flex;
        flex-direction: column;
        gap: 6px;
        padding: 12px;
        border: 1px solid var(--pl-border);
        border-radius: var(--pl-radius);
        background: var(--pl-bg-muted);
      }
      p {
        margin: 0;
      }
      .server-text {
        white-space: pre-wrap;
        overflow-wrap: anywhere;
      }
      code {
        font-family: var(--pl-font-mono);
        font-size: 0.82rem;
        overflow-wrap: anywhere;
      }
      progress {
        width: 100%;
        accent-color: var(--pl-accent);
      }
      .numbers,
      .muted {
        color: var(--pl-fg-muted);
        font-size: 0.88rem;
      }
      .error {
        color: var(--pl-danger);
      }
      button {
        align-self: flex-start;
      }
    `,
  ],
})
export class SetupJobComponent {
  private readonly language = inject(LanguageService);

  readonly job = input.required<SetupJob>();
  /** Offer "Cancel" while it runs. */
  readonly cancellable = input(false);
  readonly cancel = output<void>();

  /** The translation key of the step's name; null for a step id this page does not know. */
  protected readonly stepKey = computed(() => {
    const step = this.job().progress?.step;
    return step === undefined ? null : stepNameKey(step);
  });

  /** Why the job failed, in the page language when its code is known (#261). */
  protected readonly errorText = computed(() => jobErrorText(this.job(), this.language.lang()));

  protected readonly percent = computed(() => {
    const p = this.job().progress;
    return p ? percentDone(p.bytes, p.total) : null;
  });

  protected readonly bytes = computed(() => {
    const p = this.job().progress;
    if (p?.bytes === null || p?.bytes === undefined) return null;
    const lang = this.language.lang();
    return {
      done: formatBytes(p.bytes, lang),
      total: p.total ? formatBytes(p.total, lang) : null,
    };
  });

  protected readonly rate = computed(() => {
    const rate = this.job().progress?.rate;
    return rate ? `${formatBytes(rate, this.language.lang())}/s` : null;
  });

  protected readonly eta = computed(() => {
    const eta = this.job().progress?.eta;
    return eta !== null && eta !== undefined && this.job().state === 'running'
      ? formatDuration(eta)
      : null;
  });
}
