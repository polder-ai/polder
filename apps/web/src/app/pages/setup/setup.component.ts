/**
 * SetupPageComponent: the setup wizard at `/setup` (issue #48), for the administrator of a
 * single-user install (adminGuard; the gateway's admin check is authoritative). It takes a
 * fresh install from `polder start` to the first cited answer without a typed command:
 *
 *   1. hardware   POST /api/setup/hardware; the recommendation, or another serving candidate
 *   2. models     download (only after a confirmation that names the network hosts) or import
 *                 a model pack from a path on this computer, typed or chosen from the packs
 *                 the step finds by itself (POST /api/setup/models/find-packs, read-only; an
 *                 older Polder that cannot search shows the path field only, without an
 *                 error); the job's progress and errors. Also in a running Polder whose
 *                 recorded profile misses a model after an update (#422): then for that
 *                 profile only, and run-all restarts the services by itself afterwards
 *   3. branding   optional: names, colors through the contrast gate, the logo
 *   4. folder     POST /api/setup/folder, or keep the sample documents; its warnings
 *   5. finish     the answer language (PUT /api/settings, #431), POST /api/setup/finish, then
 *                 the reload and the services in the status
 *   6. index      POST /api/setup/index; then on to the chat
 *
 * The step is derived from the status every time (setup.state.ts), so a reload of the page
 * or a restart of Polder resumes where setup stands; a running job is followed by its id. The
 * status is polled every 2.5 s and a running job every 1.5 s; both stop when the page goes,
 * when the admin session ended (401/403: the page says how to sign in again) and on a refused
 * request (400), and wait longer and longer (up to 30 s) while the gateway throttles or fails.
 *
 * Every text from the server (a job's step, file and error, a path, run-all's reasons) is
 * shown with interpolation, as plain text, never as HTML.
 */

import {
  Component,
  DestroyRef,
  type ElementRef,
  afterRenderEffect,
  computed,
  effect,
  inject,
  signal,
  untracked,
  viewChild,
} from '@angular/core';
import { NgTemplateOutlet } from '@angular/common';
import { RouterLink } from '@angular/router';
import { TranslocoPipe } from '@jsverse/transloco';
import type {
  FoundPack,
  SetupBenchmarkResult,
  SetupJob,
  SetupJobRef,
  SetupStatus,
} from '@polder-ai/shared-types';

import { IndexStatusComponent } from '../../components/index-status/index-status.component';
import { LanguageSwitchComponent } from '../../components/language-switch.component';
import { ThemeToggleComponent } from '../../components/theme-toggle.component';
import { I18nTextPipe } from '../../i18n/i18n-text.pipe';
import { type I18nText, i18nText } from '../../i18n/i18n-text';
import { LanguageService } from '../../i18n/language.service';
import { BrandingService } from '../../services/branding.service';
import { IndexStatusService } from '../../services/index-status.service';
import { CodeTextComponent } from '../admin/code-text.component';
import { SetupApiError, SetupApiService, type SetupRefusalReason } from './setup-api.service';
import { SetupBrandingComponent } from './setup-branding.component';
import { SetupJobComponent } from './setup-job.component';
import { SetupLanguageComponent } from './setup-language.component';
import {
  benchmarkNumbers,
  englishText,
  jobErrorText,
  recommendationText,
  refusalText,
  selectionNoticeTexts,
  selectionWarningTexts,
} from './setup-texts';
import {
  PACK_SEARCH_IDLE,
  PACK_SEARCH_MAX_MS,
  type PackSearch,
  Poller,
  SETUP_FLOW,
  SETUP_POLL_INTERVALS,
  STATUS_POLL_STOPS,
  type SetupStep,
  type WizardMemory,
  deriveStep,
  downloadFigures,
  type DownloadFigures,
  folderWarnings,
  formatDateTime,
  formatGigabytes,
  foundPacks,
  hardwareResult,
  initialMemory,
  modelProfile,
  notRecommended,
  packSearchFailure,
  pastedPath,
  pathProblem,
  pathReason,
  type PollResult,
  pollFailure,
  profileChoices,
  readJobId,
  repairingModels,
  requiredServices,
  serviceFailures,
  splitPath,
  storeJobId,
} from './setup.state';

/** An action's failure as the page shows it. */
interface ActionError {
  text: I18nText;
  /** The server's English reason, as plain text. */
  message: string | null;
  code: string | null;
  fieldErrors: Readonly<Record<string, string>>;
  /** Why run-all refused the request, as a code (#261); null without one. */
  reason: SetupRefusalReason | null;
}

/** How often the finish step asks for the Start menu shortcut job before it gives up waiting. */
const SHORTCUT_MAX_POLLS = 200;
/** How run-all's text starts when it refuses a job because another one runs (tools/setup_jobs.py). */
const BUSY_REASON_PREFIX = 'another setup job runs';

/** Whether run-all refused the job because another job runs (not because Polder is stopping). */
function isBusyRefusal(err: SetupApiError): boolean {
  return err.serverMessage?.startsWith(BUSY_REASON_PREFIX) ?? false;
}
/** How often the finish step asks for the computer test (#313); run-all ends it within minutes. */
const BENCHMARK_MAX_POLLS = 600;

function isAbort(err: unknown): boolean {
  return err instanceof DOMException && err.name === 'AbortError';
}

function toActionError(err: unknown): ActionError {
  if (err instanceof SetupApiError) {
    // "Invalid setup request: path" only names the field; the page shows the reason at the field.
    const fields = Object.keys(err.fieldErrors);
    const namesPathOnly =
      err.code === 'invalid' && fields.length > 0 && fields.every((k) => k === 'path');
    return {
      text: err.text,
      message: namesPathOnly ? null : err.serverMessage,
      code: err.code,
      fieldErrors: err.fieldErrors,
      reason: err.reason,
    };
  }
  return {
    text: i18nText('errors.unknown'),
    message: null,
    code: null,
    fieldErrors: {},
    reason: null,
  };
}

/** A started job as a SetupJob without progress yet. */
function asJob(ref: SetupJobRef | SetupJob): SetupJob {
  return 'progress' in ref
    ? ref
    : { ...ref, progress: null, result: null, error: null, startedAt: null, endedAt: null };
}

/** The services run-all restarted after a `filesystem-root` job (`restarted`), else []. */
function restartedServices(job: SetupJob): string[] {
  const restarted = (job.result as { restarted?: unknown } | null)?.restarted;
  return Array.isArray(restarted)
    ? restarted.filter((s): s is string => typeof s === 'string')
    : [];
}

@Component({
  selector: 'pl-setup',
  imports: [
    NgTemplateOutlet,
    RouterLink,
    TranslocoPipe,
    I18nTextPipe,
    CodeTextComponent,
    LanguageSwitchComponent,
    ThemeToggleComponent,
    SetupBrandingComponent,
    SetupJobComponent,
    SetupLanguageComponent,
    IndexStatusComponent,
  ],
  template: `
    <div class="setup">
      <header class="setup-header">
        <span class="setup-title">{{ 'setup.title' | transloco }}</span>
        <div class="setup-actions">
          <pl-language-switch />
          <pl-theme-toggle />
        </div>
      </header>

      <main class="setup-body">
        @if (inFlow()) {
          <ol class="flow" [attr.aria-label]="'setup.flow.label' | transloco">
            @for (s of flow; track s; let i = $index) {
              <li
                [class.current]="s === step()"
                [class.past]="i < flowIndex()"
                [attr.aria-current]="s === step() ? 'step' : null"
              >
                {{ 'setup.flow.' + s | transloco }}
              </li>
            }
          </ol>
        }

        @if (pollStopped() && status()) {
          <div class="banner error" role="alert" data-testid="poll-stopped">
            <p>{{ 'setup.pollStopped' | transloco: params() }}</p>
            <p>{{ statusError() | plText }}</p>
            <button class="pl-btn" type="button" data-testid="poll-retry" (click)="retryStatus()">
              {{ 'setup.retry' | transloco }}
            </button>
          </div>
        }

        @if (status()?.problem; as problem) {
          <div class="banner warn" data-testid="status-problem">
            {{ 'setup.statusProblem' | transloco: params() }}
            <span class="server-text">{{ problem }}</span>
          </div>
        }

        <section class="step" [attr.data-step]="step()" aria-labelledby="setup-step-heading">
          <h1 id="setup-step-heading" tabindex="-1" #stepHeading>
            {{ 'setup.steps.' + step() + '.title' | transloco: params() }}
          </h1>

          @switch (step()) {
            @case ('loading') {
              <p role="status">{{ 'setup.steps.loading.body' | transloco: params() }}</p>
            }

            @case ('unreachable') {
              <div class="banner error" role="alert" data-testid="status-error">
                {{ statusError() | plText }}
              </div>
              <p>{{ 'setup.steps.unreachable.body' | transloco: params() }}</p>
            }

            @case ('sign-in') {
              <p data-testid="sign-in">{{ 'setup.steps.sign-in.body' | transloco }}</p>
              <p>{{ 'setup.steps.sign-in.next' | transloco }}</p>
              <a routerLink="/" class="pl-btn pl-btn--primary">{{ 'setup.toChat' | transloco }}</a>
            }

            @case ('session-ended') {
              <p data-testid="session-ended">
                {{ 'setup.steps.session-ended.body' | transloco }}
              </p>
              <ul>
                <li>
                  <pl-code-text
                    [text]="'setup.steps.session-ended.launcher' | transloco: params()"
                  />
                </li>
                <li>
                  <pl-code-text [text]="'setup.steps.session-ended.checkout' | transloco" />
                </li>
              </ul>
              <p>{{ 'setup.steps.session-ended.resume' | transloco }}</p>
              @if (statusError(); as err) {
                <p class="muted" data-testid="session-ended-reason">{{ err | plText }}</p>
              }
            }

            @case ('no-channel') {
              <p data-testid="no-channel">
                {{ 'setup.steps.no-channel.body' | transloco: params() }}
              </p>
              <ul>
                <li><pl-code-text [text]="'setup.steps.no-channel.windows' | transloco" /></li>
                <li><pl-code-text [text]="'setup.steps.no-channel.macos' | transloco" /></li>
                <li><pl-code-text [text]="'setup.steps.no-channel.checkout' | transloco" /></li>
              </ul>
              <p>{{ 'setup.steps.no-channel.after' | transloco: params() }}</p>
            }

            @case ('hardware') {
              <p>{{ 'setup.steps.hardware.body' | transloco: params() }}</p>
              @let hw = hardwareJob();
              @if (hw && hw.state !== 'succeeded') {
                <pl-setup-job [job]="hw" />
              }
              @if (hardware(); as result) {
                <div class="recommendation" data-testid="recommendation">
                  @if (result.profile_id) {
                    <p>
                      {{ 'setup.steps.hardware.recommended' | transloco }}
                      <code data-testid="recommended-profile">{{ result.profile_id }}</code>
                    </p>
                  }
                  <p class="server-text" data-testid="recommendation-reason">
                    {{ recommendation() | plText }}
                  </p>
                  @if (hardwareSummary(); as summary) {
                    <p class="muted" data-testid="hardware-summary">{{ summary }}</p>
                  }
                  @for (warning of hardwareWarnings(); track $index) {
                    <p class="warn-text server-text" data-testid="hardware-warning">
                      {{ warning | plText }}
                    </p>
                  }
                  @for (notice of hardwareNotices(); track $index) {
                    <p class="muted server-text" data-testid="hardware-notice">
                      {{ notice | plText }}
                    </p>
                  }
                </div>
                @if (choices().length > 0) {
                  <fieldset class="choices">
                    <legend>{{ 'setup.steps.hardware.choose' | transloco }}</legend>
                    @for (id of choices(); track id) {
                      <label class="choice">
                        <input
                          type="radio"
                          name="profile"
                          [value]="id"
                          [checked]="choice() === id"
                          [attr.data-testid]="'profile-' + id"
                          (change)="choice.set(id)"
                        />
                        <code>{{ id }}</code>
                        @if (id === result.profile_id) {
                          <span class="muted">{{
                            'setup.steps.hardware.recommendedTag' | transloco
                          }}</span>
                        }
                        @if (isNotRecommended(id)) {
                          <span class="muted" data-testid="not-recommended-tag">{{
                            'setup.steps.hardware.notRecommendedTag' | transloco
                          }}</span>
                        }
                        @if (downloadFor(id); as figures) {
                          <span class="muted" [attr.data-testid]="'profile-download-' + id">{{
                            'setup.steps.hardware.download' | transloco: figures
                          }}</span>
                        }
                      </label>
                    }
                  </fieldset>
                  <div class="actions">
                    <button
                      type="button"
                      class="pl-btn pl-btn--primary"
                      data-testid="confirm-profile"
                      [disabled]="!choice()"
                      (click)="confirmProfile()"
                    >
                      {{ 'setup.steps.hardware.confirm' | transloco }}
                    </button>
                  </div>
                } @else {
                  <p class="error-text" role="alert">
                    {{ 'setup.steps.hardware.none' | transloco }}
                  </p>
                }
              }
              @if (hw?.state === 'failed' || hw?.state === 'cancelled' || actionError()) {
                <button
                  class="pl-btn"
                  type="button"
                  data-testid="hardware-retry"
                  (click)="retryHardware()"
                >
                  {{ 'setup.retry' | transloco }}
                </button>
              }
            }

            @case ('models') {
              @if (profile(); as id) {
                <p>
                  {{ 'setup.steps.models.body' | transloco }}
                  <code data-testid="models-profile">{{ id }}</code>
                </p>
              }
              @if (repairing()) {
                <p data-testid="models-repair">
                  {{ 'setup.steps.models.repair' | transloco: params() }}
                  @for (name of missingModels(); track $index) {
                    <code data-testid="models-missing">{{ name }}</code>
                  }
                </p>
              }
              @if (status()?.state === 'configs-missing') {
                <p class="muted">{{ 'setup.steps.models.configsMissing' | transloco }}</p>
              }
              @let mj = modelJob();
              @if (mj) {
                <pl-setup-job [job]="mj" [cancellable]="true" (cancel)="cancelJob()" />
              }
              @if (!jobRunning()) {
                <div class="options">
                  <section class="option" aria-labelledby="download-title">
                    <h2 id="download-title">{{ 'setup.steps.models.download' | transloco }}</h2>
                    <p>{{ 'setup.steps.models.downloadBody' | transloco: params() }}</p>
                    @if (!confirmingDownload()) {
                      <button
                        class="pl-btn"
                        type="button"
                        data-testid="download"
                        [disabled]="!profile() || acting()"
                        (click)="confirmingDownload.set(true)"
                      >
                        {{ 'setup.steps.models.downloadStart' | transloco }}
                      </button>
                    } @else {
                      <div
                        class="confirm"
                        role="group"
                        aria-labelledby="network-title"
                        data-testid="network-confirm"
                      >
                        <h3 id="network-title">
                          {{ 'setup.steps.models.network.title' | transloco }}
                        </h3>
                        <p>{{ 'setup.steps.models.network.body' | transloco }}</p>
                        <ul data-testid="network-hosts">
                          <li><code>huggingface.co</code></li>
                          <li>
                            <pl-code-text [text]="'setup.steps.models.network.cdn' | transloco" />
                          </li>
                        </ul>
                        <p>{{ 'setup.steps.models.network.nothingElse' | transloco: params() }}</p>
                        <p data-testid="size-note">
                          @if (downloadFor(profile()); as figures) {
                            {{ 'setup.steps.models.network.size' | transloco: figures }}
                          } @else {
                            {{ 'setup.steps.models.network.sizeUnknown' | transloco }}
                          }
                        </p>
                        <div class="actions">
                          <button
                            type="button"
                            class="pl-btn pl-btn--primary"
                            data-testid="download-confirm"
                            [disabled]="acting()"
                            (click)="download()"
                          >
                            {{ 'setup.steps.models.network.confirm' | transloco }}
                          </button>
                          <button
                            class="pl-btn"
                            type="button"
                            data-testid="download-cancel"
                            (click)="confirmingDownload.set(false)"
                          >
                            {{ 'setup.cancel' | transloco }}
                          </button>
                        </div>
                      </div>
                    }
                  </section>

                  <section class="option" aria-labelledby="pack-title">
                    <h2 id="pack-title">{{ 'setup.steps.models.pack' | transloco }}</h2>
                    <p>{{ 'setup.steps.models.packBody' | transloco: params() }}</p>
                    @let ps = packSearch();
                    @if (ps.state !== 'idle' && ps.state !== 'unsupported') {
                      <div class="found" data-testid="pack-search" [attr.data-state]="ps.state">
                        @if (foundPackChoices().length > 0) {
                          <fieldset class="choices" data-testid="found-packs">
                            <legend>{{ 'setup.steps.models.found.title' | transloco }}</legend>
                            @for (c of foundPackChoices(); track $index) {
                              <label class="choice pack">
                                <input
                                  type="radio"
                                  name="foundPack"
                                  [value]="c.pack.path"
                                  [checked]="packPath() === c.pack.path"
                                  [attr.data-testid]="'found-pack-' + $index"
                                  (change)="choosePack(c.pack)"
                                />
                                <span class="pack-text">
                                  <code data-testid="found-pack-name">{{ c.name }}</code>
                                  <span class="muted" data-testid="found-pack-details"
                                    >{{ c.folder }} · {{ c.size }} · {{ c.date }}</span
                                  >
                                  @if (c.pack.profile; as packProfile) {
                                    <span class="muted" data-testid="found-pack-profile">
                                      {{ 'setup.steps.models.found.profile' | transloco }}
                                      <code>{{ packProfile }}</code>
                                      @if (c.match) {
                                        <strong class="match" data-testid="found-pack-match">{{
                                          'setup.steps.models.found.match' | transloco
                                        }}</strong>
                                      }
                                    </span>
                                  }
                                </span>
                              </label>
                            }
                          </fieldset>
                        }
                        <p class="muted" role="status" data-testid="pack-search-status">
                          @if (ps.state === 'searching') {
                            {{ 'setup.steps.models.found.searching' | transloco }}
                          } @else if (ps.state === 'done' && ps.packs.length === 0) {
                            <span data-testid="pack-none">{{
                              'setup.steps.models.found.none' | transloco
                            }}</span>
                          }
                        </p>
                        <button
                          type="button"
                          class="link"
                          data-testid="pack-search-again"
                          [disabled]="ps.state === 'searching'"
                          (click)="searchPacks()"
                        >
                          {{ 'setup.steps.models.found.again' | transloco }}
                        </button>
                      </div>
                    }
                    <form (submit)="$event.preventDefault(); importPack()" novalidate>
                      <label class="field">
                        <span>{{ 'setup.steps.models.packPath' | transloco }}</span>
                        <input
                          type="text"
                          class="pl-input"
                          name="packPath"
                          autocomplete="off"
                          spellcheck="false"
                          data-testid="pack-path"
                          aria-describedby="pack-hint"
                          [attr.aria-invalid]="packProblem() || pathFieldError() ? 'true' : null"
                          [value]="packPath()"
                          (input)="packPath.set(inputValue($event))"
                        />
                        <small class="hint" id="pack-hint">
                          {{ 'setup.steps.models.packHint' | transloco }}
                        </small>
                        @if (packProblem(); as problem) {
                          <small class="field-error" data-testid="pack-error">{{
                            problem | plText
                          }}</small>
                        } @else if (pathFieldError(); as e) {
                          <small class="field-error" data-testid="pack-error">{{
                            e | plText
                          }}</small>
                        }
                      </label>
                      <button
                        class="pl-btn"
                        type="submit"
                        data-testid="pack-import"
                        [disabled]="!profile() || acting()"
                      >
                        {{ 'setup.steps.models.packImport' | transloco }}
                      </button>
                    </form>
                  </section>
                </div>
                @if (status()?.state !== 'configs-missing' && !repairing()) {
                  <button type="button" class="link" data-testid="models-back" (click)="back()">
                    {{ 'setup.steps.models.back' | transloco }}
                  </button>
                }
              }
            }

            @case ('branding') {
              <p>{{ 'setup.steps.branding.body' | transloco }}</p>
              <pl-setup-branding (done)="brandingDone()" />
            }

            @case ('folder') {
              <p>{{ 'setup.steps.folder.body' | transloco: params() }}</p>
              <ng-container [ngTemplateOutlet]="folderForm" />
              <p class="muted" data-testid="folder-office">
                {{ 'setup.steps.folder.office' | transloco: params() }}
              </p>
              <p class="muted" data-testid="folder-ocr">
                {{ 'setup.steps.folder.ocr' | transloco: params() }}
              </p>
              @if (status()?.folder?.state === 'set' && !jobRunning()) {
                <div class="actions">
                  <button
                    type="button"
                    class="pl-btn pl-btn--primary"
                    data-testid="folder-continue"
                    (click)="folderDone()"
                  >
                    {{ 'setup.next' | transloco }}
                  </button>
                </div>
              } @else if (!jobRunning()) {
                <div class="actions">
                  <button
                    class="pl-btn"
                    type="button"
                    data-testid="folder-keep"
                    (click)="folderDone()"
                  >
                    {{ 'setup.steps.folder.keep' | transloco }}
                  </button>
                </div>
              }
            }

            @case ('finish') {
              @let reload = status()?.reload;
              @if (status()?.channel?.mode === 'running') {
                @if (reload?.state === 'failed') {
                  <div class="banner error" role="alert" data-testid="reload-failed">
                    {{ 'setup.steps.finish.failed' | transloco }}
                    @if (reload?.error; as error) {
                      <span class="server-text">{{ error }}</span>
                    }
                    <pl-code-text
                      [text]="'setup.steps.finish.restartAfterModels' | transloco: params()"
                    />
                  </div>
                }
                <p>{{ 'setup.steps.finish.waiting' | transloco }}</p>
                <ul class="services" data-testid="services">
                  @for (entry of services(); track entry.name) {
                    <li [attr.data-service]="entry.name">
                      <code>{{ entry.name }}</code>:
                      @if (entry.service?.health === 'ok') {
                        {{ 'setup.steps.finish.serviceOk' | transloco }}
                      } @else if (failures().includes(entry.name)) {
                        <span class="error-text">{{
                          'setup.steps.finish.serviceFailed' | transloco
                        }}</span>
                      } @else {
                        {{ 'setup.steps.finish.serviceWaiting' | transloco }}
                      }
                    </li>
                  }
                </ul>
                <p class="sr-only" role="status" aria-live="polite">
                  {{
                    'setup.steps.finish.readyCount'
                      | transloco: { ready: readyCount(), total: services().length }
                  }}
                </p>
                @if (failures().length > 0) {
                  <div class="banner error" role="alert" data-testid="service-failures">
                    <pl-code-text [text]="'setup.steps.finish.failures' | transloco" />
                  </div>
                }
                <button class="pl-btn" type="button" data-testid="skip-wait" (click)="skipWait()">
                  {{ 'setup.steps.finish.skipWait' | transloco }}
                </button>
              } @else if (reload?.state === 'running') {
                <p role="status" aria-live="polite" data-testid="reloading">
                  {{ 'setup.steps.finish.reloading' | transloco: params() }}
                </p>
              } @else {
                @if (reload?.state === 'failed') {
                  <div class="banner error" role="alert" data-testid="reload-failed">
                    {{ 'setup.steps.finish.failed' | transloco }}
                    @if (reload?.error; as error) {
                      <span class="server-text">{{ error }}</span>
                    }
                  </div>
                }
                <p>{{ 'setup.steps.finish.body' | transloco: params() }}</p>
                <dl class="summary">
                  <dt>{{ 'setup.steps.finish.profile' | transloco }}</dt>
                  <dd>
                    <code data-testid="summary-profile">{{ status()?.profile?.id }}</code>
                  </dd>
                  <dt>{{ 'setup.steps.finish.folder' | transloco }}</dt>
                  <dd>
                    @if (status()?.folder?.path || status()?.folder?.state !== 'sample') {
                      <code data-testid="summary-folder">{{ status()?.folder?.path }}</code>
                      @if (status()?.folder?.state === 'sample') {
                        <span class="muted">{{ folderLabelKey() | transloco }}</span>
                      }
                    } @else {
                      <span data-testid="summary-folder">{{ folderWordsKey() | transloco }}</span>
                    }
                  </dd>
                </dl>
                <pl-setup-language />
                <section class="benchmark" data-testid="benchmark">
                  <p>{{ 'setup.steps.finish.benchmark.body' | transloco }}</p>
                  @if (benchJob(); as bj) {
                    @if (bj.state !== 'succeeded') {
                      <pl-setup-job
                        [job]="bj"
                        [cancellable]="bj.state === 'running'"
                        (cancel)="cancelBenchmark()"
                      />
                    }
                  }
                  @if (benchResult(); as r) {
                    <p data-testid="benchmark-numbers">
                      {{ 'setup.steps.finish.benchmark.numbers' | transloco: benchNumbers()! }}
                    </p>
                    <p data-testid="benchmark-advice" [attr.data-verdict]="r.verdict">
                      @switch (r.verdict) {
                        @case ('smaller') {
                          {{
                            'setup.steps.finish.benchmark.smaller'
                              | transloco: { profile: r.recommended_profile }
                          }}
                        }
                        @case ('larger') {
                          {{
                            'setup.steps.finish.benchmark.larger'
                              | transloco: { profile: r.recommended_profile }
                          }}
                        }
                        @default {
                          {{
                            'setup.steps.finish.benchmark.keep' | transloco: { profile: r.profile }
                          }}
                        }
                      }
                    </p>
                  }
                  @if (benchError(); as error) {
                    <div class="banner error" role="alert" data-testid="benchmark-failed">
                      {{ 'setup.steps.finish.benchmark.failed' | transloco }}
                      <span class="server-text">{{ error | plText }}</span>
                    </div>
                  }
                  <button
                    class="pl-btn"
                    type="button"
                    data-testid="benchmark-start"
                    [disabled]="acting() || benchRunning()"
                    (click)="testComputer()"
                  >
                    {{ 'setup.steps.finish.benchmark.start' | transloco }}
                  </button>
                </section>
                @if (status()?.startMenuShortcut && !shortcutDone()) {
                  <label class="check">
                    <input
                      type="checkbox"
                      data-testid="start-menu-shortcut"
                      [checked]="shortcutWanted()"
                      (change)="setShortcutWanted($any($event.target).checked)"
                    />
                    <span>{{ 'setup.steps.finish.startMenu' | transloco: params() }}</span>
                  </label>
                }
                @if (shortcutBusy()) {
                  <div class="banner error" role="alert" data-testid="start-menu-busy">
                    {{ 'setup.steps.finish.startMenuBusy' | transloco }}
                  </div>
                }
                @if (shortcutError(); as error) {
                  <div class="banner error" role="alert" data-testid="start-menu-failed">
                    {{ 'setup.steps.finish.startMenuFailed' | transloco: params() }}
                    <span class="server-text">{{ error | plText }}</span>
                  </div>
                }
                <div class="actions">
                  <button
                    type="button"
                    class="pl-btn pl-btn--primary"
                    data-testid="finish"
                    [disabled]="acting() || benchRunning()"
                    (click)="finish()"
                  >
                    {{
                      (reload?.state === 'failed' ? 'setup.retry' : 'setup.steps.finish.start')
                        | transloco
                    }}
                  </button>
                  <button
                    class="pl-btn"
                    type="button"
                    data-testid="reopen-branding"
                    (click)="reopen('branding')"
                  >
                    {{ 'setup.steps.finish.changeBranding' | transloco }}
                  </button>
                  <button
                    class="pl-btn"
                    type="button"
                    data-testid="reopen-folder"
                    (click)="reopen('folder')"
                  >
                    {{ 'setup.steps.finish.changeFolder' | transloco }}
                  </button>
                </div>
              }
            }

            @case ('index') {
              <p>{{ 'setup.steps.index.body' | transloco: params() }}</p>
              <div class="actions">
                <button
                  type="button"
                  class="pl-btn pl-btn--primary"
                  data-testid="index"
                  [disabled]="acting()"
                  (click)="index()"
                >
                  {{ 'setup.steps.index.start' | transloco }}
                </button>
                <a routerLink="/" class="pl-btn" data-testid="index-skip">
                  {{ 'setup.toChat' | transloco }}
                </a>
              </div>
            }

            @case ('done') {
              <p data-testid="done">
                {{
                  (indexAnswer() === 'already-running'
                    ? 'setup.steps.done.alreadyRunning'
                    : 'setup.steps.done.started'
                  ) | transloco
                }}
              </p>
              <p>{{ 'setup.steps.done.grow' | transloco }}</p>
              <pl-index-status [awaitNewRunAfter]="indexAwaitAfter()" />
              <div class="actions">
                <a routerLink="/" class="pl-btn pl-btn--primary" data-testid="to-chat">
                  {{ 'setup.toChat' | transloco }}
                </a>
                <a routerLink="/admin" class="pl-btn">{{ 'setup.toAdmin' | transloco }}</a>
              </div>
            }

            @case ('finished') {
              <p data-testid="finished">{{ 'setup.steps.finished.body' | transloco: params() }}</p>
              <div class="actions">
                <a routerLink="/" class="pl-btn pl-btn--primary" data-testid="to-chat">
                  {{ 'setup.toChat' | transloco }}
                </a>
                <a routerLink="/admin/settings" class="pl-btn" data-testid="to-admin">
                  {{ 'setup.toAdmin' | transloco }}
                </a>
              </div>
              <h2>{{ 'setup.steps.finished.changeTitle' | transloco }}</h2>
              <ul class="later" data-testid="change-later">
                <li>{{ 'setup.steps.finished.changeBranding' | transloco }}</li>
                <li>{{ 'setup.steps.finished.changeFolder' | transloco: params() }}</li>
                <li>
                  <pl-code-text
                    [text]="'setup.steps.finished.changeModels' | transloco: params()"
                  />
                </li>
              </ul>

              <h2>{{ 'setup.steps.finished.folderTitle' | transloco }}</h2>
              <ng-container [ngTemplateOutlet]="folderForm" />
              @if (agentRestarted()) {
                <p class="banner" role="status" data-testid="applied-note">
                  {{ 'setup.steps.finished.applied' | transloco: params() }}
                </p>
              } @else if (restartNeeded()) {
                <p class="banner warn" role="status" data-testid="restart-note">
                  <pl-code-text [text]="'setup.steps.finished.restart' | transloco: params()" />
                </p>
              }

              <h2>{{ 'setup.steps.finished.indexTitle' | transloco }}</h2>
              @if (!restartNeeded() && status()?.folder?.path; as path) {
                <p data-testid="index-reads">
                  {{ 'setup.steps.finished.indexReads' | transloco }} <code>{{ path }}</code>
                </p>
              }
              <button
                class="pl-btn"
                type="button"
                data-testid="index"
                [disabled]="acting() || jobRunning() || restartNeeded()"
                (click)="index()"
              >
                {{ 'setup.steps.index.start' | transloco }}
              </button>
              @if (restartNeeded()) {
                <p class="muted" data-testid="restart-first">
                  {{ 'setup.steps.finished.restartFirst' | transloco: params() }}
                </p>
              }
              @if (indexAnswer(); as answer) {
                <p role="status" data-testid="index-answer">
                  {{
                    (answer === 'already-running'
                      ? 'setup.steps.done.alreadyRunning'
                      : 'setup.steps.done.started'
                    ) | transloco
                  }}
                </p>
              }
              <pl-index-status [awaitNewRunAfter]="indexAwaitAfter()" />
            }
          }

          @if (actionError(); as err) {
            <div class="banner error" role="alert" data-testid="action-error">
              <p>{{ err.text | plText }}</p>
              @if (refusal(err); as why) {
                <p class="server-text" data-testid="action-error-message">{{ why | plText }}</p>
              }
              @if (err.code === 'busy' && status()?.channel?.mode === 'running') {
                <p data-testid="set-up-already">
                  <pl-code-text [text]="'setup.setUpAlready' | transloco: params()" />
                </p>
              }
            </div>
          }
        </section>
      </main>
    </div>

    <ng-template #folderForm>
      @if (status()?.folder; as folder) {
        @if (folder.path || folder.state === 'sample') {
          <p data-testid="folder-current">
            {{ 'setup.steps.folder.current' | transloco }}
            @if (folder.path) {
              <code>{{ folder.path }}</code>
              @if (folder.state === 'sample') {
                <span class="muted">{{ folderLabelKey() | transloco }}</span>
              }
            } @else {
              {{ folderWordsKey() | transloco }}
            }
          </p>
        }
        @if (folder.state === 'edited') {
          <p class="muted" data-testid="folder-edited">
            {{ 'setup.steps.folder.edited' | transloco }}
          </p>
        }
      }
      @let fj = folderJob();
      @if (fj) {
        <pl-setup-job [job]="fj" />
        @for (warning of warnings(); track $index) {
          <p class="banner warn" role="status" data-testid="folder-warning">
            <span class="server-text">{{ warning | plText }}</span>
          </p>
        }
      }
      @if (!jobRunning()) {
        <form (submit)="$event.preventDefault(); setFolder()" novalidate>
          <label class="field">
            <span>{{ 'setup.steps.folder.path' | transloco }}</span>
            <input
              type="text"
              class="pl-input"
              name="folderPath"
              autocomplete="off"
              spellcheck="false"
              data-testid="folder-path"
              aria-describedby="folder-hint folder-copy-hint"
              [attr.aria-invalid]="folderProblem() || pathFieldError() ? 'true' : null"
              [value]="folderPath()"
              (input)="folderPath.set(inputValue($event))"
            />
            <small class="hint" id="folder-hint">
              {{ 'setup.steps.folder.hint' | transloco }}
            </small>
            <small class="hint" id="folder-copy-hint" data-testid="folder-copy-hint">
              {{ 'setup.steps.folder.copyHint' | transloco }}
            </small>
            @if (folderProblem(); as problem) {
              <small class="field-error" data-testid="folder-error">{{ problem | plText }}</small>
            } @else if (pathFieldError(); as e) {
              <small class="field-error" data-testid="folder-error">{{ e | plText }}</small>
            }
          </label>
          <button class="pl-btn" type="submit" data-testid="folder-set" [disabled]="acting()">
            {{ 'setup.steps.folder.use' | transloco }}
          </button>
        </form>
      }
    </ng-template>
  `,
  styles: [
    `
      .setup {
        min-height: 100dvh;
        background: var(--pl-bg);
        color: var(--pl-fg);
      }
      .setup-header {
        display: flex;
        align-items: center;
        gap: 16px;
        padding: 12px 20px;
        border-bottom: 1px solid var(--pl-border);
      }
      .setup-title {
        font-weight: 600;
        flex: 1;
      }
      .setup-actions {
        display: flex;
        align-items: center;
        gap: 8px;
      }
      .setup-body {
        max-width: 760px;
        margin: 0 auto;
        padding: 20px;
      }
      .flow {
        display: flex;
        flex-wrap: wrap;
        gap: 4px 16px;
        padding: 0;
        margin: 0 0 20px;
        list-style: none;
        counter-reset: flow;
        color: var(--pl-fg-muted);
        font-size: 0.88rem;
      }
      .flow li {
        counter-increment: flow;
      }
      .flow li::before {
        content: counter(flow) '. ';
      }
      .flow li.current {
        color: var(--pl-fg);
        font-weight: 600;
      }
      .flow li.past {
        color: var(--pl-fg);
      }
      h1 {
        font-size: 1.3rem;
        margin: 0 0 12px;
      }
      h1:focus {
        outline: none;
      }
      h2 {
        font-size: 1.05rem;
        margin: 20px 0 8px;
      }
      h3 {
        font-size: 1rem;
        margin: 0 0 6px;
      }
      .options {
        display: grid;
        grid-template-columns: repeat(auto-fit, minmax(280px, 1fr));
        gap: 16px;
        margin: 16px 0;
      }
      .option,
      .recommendation,
      .confirm {
        border: 1px solid var(--pl-border);
        border-radius: var(--pl-radius);
        padding: 12px 16px;
      }
      .option h2 {
        margin-top: 0;
      }
      .confirm {
        background: var(--pl-bg-muted);
      }
      .recommendation {
        margin: 12px 0;
      }
      .choices {
        border: none;
        padding: 0;
        margin: 12px 0;
      }
      .choice {
        display: flex;
        align-items: center;
        gap: 8px;
        margin: 6px 0;
      }
      .choice.pack {
        align-items: flex-start;
      }
      .pack-text {
        display: flex;
        flex-direction: column;
        gap: 2px;
        min-width: 0;
        overflow-wrap: anywhere;
      }
      .match {
        color: var(--pl-fg);
        font-weight: 600;
      }
      .found {
        margin: 12px 0;
      }
      .found p {
        margin: 4px 0;
      }
      .field {
        display: flex;
        flex-direction: column;
        gap: 4px;
        margin: 12px 0;
      }
      .field input {
        max-width: 100%;
      }
      .actions {
        display: flex;
        flex-wrap: wrap;
        gap: 12px;
        margin-top: 12px;
      }
      .summary {
        display: grid;
        grid-template-columns: max-content 1fr;
        gap: 4px 16px;
      }
      .summary dd {
        margin: 0;
      }
      code {
        font-family: var(--pl-font-mono);
        font-size: 0.85rem;
        overflow-wrap: anywhere;
      }
      .server-text {
        white-space: pre-wrap;
        overflow-wrap: anywhere;
      }
      .muted,
      .hint {
        color: var(--pl-fg-muted);
      }
      .field-error,
      .error-text {
        color: var(--pl-danger);
      }
      .warn-text {
        color: var(--pl-accent-special-text);
      }
      .banner {
        padding: 10px 12px;
        border-radius: 6px;
        margin: 12px 0;
      }
      .banner p {
        margin: 0 0 4px;
      }
      .banner.warn {
        background: var(--pl-accent-special-bg);
        border: 1px solid var(--pl-accent-special-border);
      }
      .banner.error {
        border: 1px solid var(--pl-danger);
        color: var(--pl-danger);
      }
      button.link {
        background: none;
        border: none;
        padding: 0;
        color: var(--pl-accent);
        text-decoration: underline;
        cursor: pointer;
      }
      .sr-only {
        position: absolute;
        width: 1px;
        height: 1px;
        overflow: hidden;
        clip-path: inset(50%);
        white-space: nowrap;
      }
    `,
  ],
})
export class SetupPageComponent {
  private readonly api = inject(SetupApiService);
  private readonly indexStatus = inject(IndexStatusService);
  private readonly intervals = inject(SETUP_POLL_INTERVALS);
  private readonly language = inject(LanguageService);
  private readonly branding = inject(BrandingService);
  private readonly abort = new AbortController();

  protected readonly flow = SETUP_FLOW;

  /**
   * The parameters of every text that names the running product (`{{ product }}`): the
   * configured product name, else the default one until the branding step saves a name. Texts
   * that name a file, a command or the folder (`Polder.cmd`) keep "Polder" in the catalog.
   */
  protected readonly params = computed(() => ({ product: this.branding.name() }));

  protected readonly status = signal<SetupStatus | null>(null);
  private readonly signIn = signal(false);
  private readonly sessionEnded = signal(false);
  private readonly statusFailed = signal(false);
  /** Status polling stopped on a refused request (400); "Try again" starts it again. */
  protected readonly pollStopped = signal(false);
  protected readonly statusError = signal<I18nText | null>(null);
  protected readonly memory = signal<WizardMemory>(initialMemory());

  protected readonly step = computed<SetupStep>(() =>
    deriveStep(
      {
        status: this.status(),
        signIn: this.signIn(),
        sessionEnded: this.sessionEnded(),
        failed: this.statusFailed(),
      },
      this.memory(),
    ),
  );
  protected readonly flowIndex = computed(() => SETUP_FLOW.indexOf(this.step()));
  protected readonly inFlow = computed(() => this.flowIndex() >= 0 || this.step() === 'done');

  /** The last job of each step, so a step still shows why its job failed. */
  protected readonly hardwareJob = signal<SetupJob | null>(null);
  protected readonly modelJob = signal<SetupJob | null>(null);
  protected readonly folderJob = signal<SetupJob | null>(null);
  protected readonly hardware = computed(() => hardwareResult(this.hardwareJob()));
  protected readonly choices = computed(() => {
    const result = this.hardware();
    return result ? profileChoices(result) : [];
  });
  protected readonly choice = signal<string | null>(null);
  /** Whether a choice can run here but is not recommended for this computer. */
  protected isNotRecommended(id: string): boolean {
    const result = this.hardware();
    return result !== null && notRecommended(result, id);
  }
  /** Why run-all refused the last request, in the page language where its code is known (#261). */
  protected refusal(err: ActionError): I18nText | null {
    return refusalText(err.reason, err.message, this.language.lang());
  }
  /** Download size, disk space and rough time of a profile, when the hardware step gave them. */
  protected downloadFor(id: string | null): DownloadFigures | null {
    return downloadFigures(this.hardware(), id, this.language.lang());
  }
  /** The recommendation sentence in the page language (#391); the SDK's English one as fallback. */
  protected readonly recommendation = computed(() => {
    const result = this.hardware();
    return result ? recommendationText(result, this.language.lang()) : null;
  });
  /** The selection warnings in the page language where their codes are known (#391). */
  protected readonly hardwareWarnings = computed(() => {
    const result = this.hardware();
    return result ? selectionWarningTexts(result, this.language.lang()) : [];
  });
  /** The selection notices (the profile stays) in the page language where their codes are known. */
  protected readonly hardwareNotices = computed(() => {
    const result = this.hardware();
    return result ? selectionNoticeTexts(result, this.language.lang()) : [];
  });
  protected readonly hardwareSummary = computed(() => {
    const hw = this.hardware()?.hardware;
    if (!hw) return null;
    const memory = hw.memory.installed_bytes ?? hw.memory.visible_bytes;
    const parts = [hw.cpu.name];
    if (memory) parts.push(`${Math.round(memory / 1024 ** 3)} GB RAM`);
    for (const gpu of hw.gpus) if (gpu.name) parts.push(gpu.name);
    return parts.filter(Boolean).join(' · ');
  });

  protected readonly profile = computed(() => modelProfile(this.status(), this.memory()));
  /** The model step installs what the recorded profile misses in a running Polder (#422). */
  protected readonly repairing = computed(() => repairingModels(this.status()));
  /** The recorded profile's models that are not on disk, as run-all names them. */
  protected readonly missingModels = computed(() => this.status()?.models.missing ?? []);
  /** A job runs that this page follows: its step hides the forms that would start another. */
  protected readonly jobRunning = computed(() => this.memory().runningJob !== null);
  protected readonly warnings = computed(() =>
    folderWarnings(this.folderJob(), this.language.lang()),
  );
  /** The label after a sample-state folder path: the user's own folder when the environment sets it. */
  protected readonly folderLabelKey = computed(() =>
    this.status()?.folder?.fromEnv ? 'setup.folderFromEnv' : 'setup.folderSample',
  );
  /** Words for a sample-state folder that run-all could not show as a path. */
  protected readonly folderWordsKey = computed(() =>
    this.status()?.folder?.fromEnv ? 'setup.folderFromEnvOnly' : 'setup.folderSampleOnly',
  );

  protected readonly services = computed(() => {
    const status = this.status();
    return status ? requiredServices(status) : [];
  });
  protected readonly failures = computed(() => {
    const status = this.status();
    return status ? serviceFailures(status) : [];
  });
  protected readonly readyCount = computed(
    () => this.services().filter((s) => s.service?.health === 'ok').length,
  );

  protected readonly acting = signal(false);
  protected readonly actionError = signal<ActionError | null>(null);
  protected readonly confirmingDownload = signal(false);
  protected readonly packPath = signal('');
  protected readonly packProblem = signal<I18nText | null>(null);
  protected readonly folderPath = signal('');
  protected readonly folderProblem = signal<I18nText | null>(null);
  protected readonly folderChangedAfterSetup = signal(false);
  /** The finish step's "add to the Start menu" checkbox (#234), on by default. */
  protected readonly shortcutWanted = signal(true);
  /** The shortcut was written in this visit: the checkbox is not offered again. */
  protected readonly shortcutDone = signal(false);
  /** The "Test this computer" job of this visit (#313); optional, never needed to finish. */
  protected readonly benchJob = signal<SetupJob | null>(null);
  /** Why the computer test failed; a cancelled test is not a failure. */
  protected readonly benchError = signal<I18nText | null>(null);
  protected readonly benchRunning = computed(() => this.benchJob()?.state === 'running');
  protected readonly benchResult = computed<SetupBenchmarkResult | null>(() => {
    const job = this.benchJob();
    return job?.state === 'succeeded' && job.kind === 'benchmark' && job.result
      ? (job.result as SetupBenchmarkResult)
      : null;
  });
  /** The test's numbers as the page language writes them (`8,19 s` in Dutch). */
  protected readonly benchNumbers = computed(() => {
    const result = this.benchResult();
    return result ? benchmarkNumbers(result, this.language.lang()) : null;
  });
  /** Why the Start menu shortcut job failed; setup is not finished then. */
  protected readonly shortcutError = signal<I18nText | null>(null);
  /** run-all refused the Start menu shortcut job (409): another setup job still runs. */
  protected readonly shortcutBusy = signal(false);
  /** run-all restarted the documents agent after the folder change: it reads the new folder. */
  protected readonly agentRestarted = signal(false);
  /** The folder changed but the agent still reads the previous one: indexing waits (#224). */
  protected readonly restartNeeded = computed(
    () => this.folderChangedAfterSetup() && !this.agentRestarted(),
  );
  protected readonly indexAnswer = signal<'started' | 'already-running' | null>(null);
  /**
   * The id of the last index run seen before "Index the documents" was pressed (null: none), for
   * the status to tell the run just started from an older one; undefined: not waiting for a run.
   */
  protected readonly indexAwaitAfter = signal<string | null | undefined>(undefined);

  /** The model packs found on this computer, and whether the search runs. */
  protected readonly packSearch = signal<PackSearch>(PACK_SEARCH_IDLE);
  /** The found packs as the list shows them; `match`: made for the profile being installed. */
  protected readonly foundPackChoices = computed(() => {
    const lang = this.language.lang();
    const profile = this.profile();
    return this.packSearch().packs.map((pack) => ({
      pack,
      ...splitPath(pack.path),
      size: formatGigabytes(pack.size, lang),
      date: formatDateTime(pack.modified, lang),
      match: pack.profile !== null && pack.profile === profile,
    }));
  });

  /** The gateway's reason for the path of the last request, in the page language. */
  protected readonly pathFieldError = computed(() => {
    const reason = this.actionError()?.fieldErrors['path'];
    return reason === undefined ? null : pathReason(reason);
  });

  private readonly heading = viewChild<ElementRef<HTMLElement>>('stepHeading');
  /** The finish step's answer language (#431), saved before setup finishes. */
  private readonly answerLanguage = viewChild(SetupLanguageComponent);

  private readonly statusPoller: Poller;
  private readonly jobPoller: Poller;
  private readonly packPoller: Poller;
  private followedJobId: string | null = null;
  private hardwareRequested = false;
  /** The search for model packs: its job while it runs, and which search is the latest. */
  private packJobId: string | null = null;
  private packSearchRun = 0;
  private packSearchDeadline = 0;

  constructor() {
    this.statusPoller = new Poller(() => this.pollStatus(), this.intervals.status);
    this.jobPoller = new Poller(() => this.pollJob(), this.intervals.job);
    this.packPoller = new Poller(() => this.pollPackSearch(), this.intervals.job);
    inject(DestroyRef).onDestroy(() => {
      this.statusPoller.stop();
      this.jobPoller.stop();
      this.stopPackSearch();
      this.abort.abort();
    });

    // Resume a job a reload interrupted.
    const resumed = readJobId();
    if (resumed !== null) {
      this.followedJobId = resumed;
      this.jobPoller.start();
    }
    this.statusPoller.start();

    // The hardware step starts the detection by itself: it reads this computer only.
    effect(() => {
      if (this.step() === 'hardware') untracked(() => this.maybeStartHardware());
    });

    // The model step looks for model packs by itself once its forms appear: the search reads
    // this computer only. run-all runs one setup job at a time, so not while one runs, and a
    // search still under way when the step goes is cancelled.
    effect(() => {
      const step = this.step();
      const formsShown = step === 'models' && !this.jobRunning();
      untracked(() => {
        if (formsShown) this.maybeSearchPacks();
        else if (step !== 'models') this.stopPackSearch();
      });
    });

    // Focus the step's heading when the step changes, so keyboard and screen reader users
    // start at the new step.
    let shown: SetupStep | null = null;
    afterRenderEffect(() => {
      const step = this.step();
      const heading = this.heading()?.nativeElement;
      if (!heading || step === shown) return;
      if (shown !== null) heading.focus();
      shown = step;
    });
  }

  protected inputValue(event: Event): string {
    return (event.target as HTMLInputElement).value;
  }

  /* ---- polling ------------------------------------------------------------------------ */

  private async pollStatus(): Promise<PollResult> {
    try {
      const status = await this.api.status(this.abort.signal);
      this.status.set(status);
      this.statusFailed.set(false);
      this.statusError.set(null);
      this.pollStopped.set(false);
    } catch (err) {
      if (isAbort(err)) return false;
      if (err instanceof SetupApiError && err.signIn) {
        this.signIn.set(true);
        return false;
      }
      this.statusFailed.set(true);
      this.statusError.set(err instanceof SetupApiError ? err.text : i18nText('errors.unknown'));
      const failure = err instanceof SetupApiError ? pollFailure(err.status) : 'retry';
      if (failure === 'session') {
        this.endSession();
        return false;
      }
      if (failure === 'refused') {
        this.pollStopped.set(true);
        return false;
      }
      if (failure === 'backoff') return 'backoff';
    }
    return !STATUS_POLL_STOPS.has(this.step());
  }

  protected retryStatus(): void {
    this.pollStopped.set(false);
    this.statusPoller.start();
  }

  /** 401/403: this browser is no longer the administrator; every poll stops. */
  private endSession(): void {
    this.sessionEnded.set(true);
    this.statusPoller.stop();
    this.jobPoller.stop();
    this.packPoller.stop();
  }

  private async pollJob(): Promise<PollResult> {
    const id = this.followedJobId;
    if (id === null) return false;
    let job: SetupJob;
    try {
      job = await this.api.job(id, this.abort.signal);
    } catch (err) {
      if (isAbort(err)) return false;
      if (!(err instanceof SetupApiError)) return true;
      if (err.code === 'job_not_found' || err.signIn) {
        // run-all restarted and forgot it: the status tells where setup stands.
        this.forgetJob();
        return false;
      }
      switch (pollFailure(err.status)) {
        case 'session':
          // The job id stays stored: after a new sign-in the page follows the job again.
          this.endSession();
          return false;
        case 'refused':
          this.forgetJob();
          this.actionError.set(toActionError(err));
          return false;
        case 'backoff':
          return 'backoff';
        default:
          return true;
      }
    }
    if (id !== this.followedJobId) return false;
    this.showJob(job);
    if (job.state === 'running') {
      if (this.memory().runningJob !== job.kind) {
        this.memory.update((m) => ({ ...m, runningJob: job.kind }));
      }
      return true;
    }
    this.jobEnded(job);
    return false;
  }

  private showJob(job: SetupJob): void {
    if (job.kind === 'hardware') this.showHardware(job);
    else if (job.kind === 'filesystem-root') this.folderJob.set(job);
    else this.modelJob.set(job);
  }

  private follow(ref: SetupJobRef | SetupJob): void {
    const job = asJob(ref);
    this.showJob(job);
    if (job.state !== 'running') {
      this.jobEnded(job);
      return;
    }
    this.followedJobId = job.id;
    storeJobId(job.id);
    this.memory.update((m) => ({ ...m, runningJob: job.kind }));
    this.jobPoller.start();
  }

  private forgetJob(): void {
    this.followedJobId = null;
    storeJobId(null);
    this.memory.update((m) => ({ ...m, runningJob: null }));
  }

  private jobEnded(job: SetupJob): void {
    const runningMode = this.status()?.channel.mode === 'running';
    this.forgetJob();
    this.maybeStartHardware();
    this.maybeSearchPacks();
    if (job.kind === 'filesystem-root' && runningMode && job.progress?.step === 'restart') {
      // The folder is saved. Applied when run-all restarted the agent; when that failed, or no
      // agent ran, only a restart of Polder makes an agent read it.
      this.folderChangedAfterSetup.set(true);
      this.agentRestarted.set(job.state === 'succeeded' && restartedServices(job).length > 0);
    } else if (job.kind === 'filesystem-root' && job.state === 'succeeded') {
      if (runningMode) {
        // An older run-all without the restart step: a restart by hand applies the folder.
        this.folderChangedAfterSetup.set(true);
        this.agentRestarted.set(false);
      } else {
        // Keep the folder step on screen while it has warnings to read.
        const keep = folderWarnings(job).length > 0;
        this.memory.update((m) => ({ ...m, folderDone: !keep, reopen: keep ? 'folder' : null }));
      }
    }
    // Read the status now: it says what the job changed. It stops again on its own where
    // the status no longer matters.
    this.statusPoller.start();
  }

  /* ---- hardware ----------------------------------------------------------------------- */

  private showHardware(job: SetupJob): void {
    this.hardwareJob.set(job);
    const result = hardwareResult(job);
    if (result && this.choice() === null) {
      this.choice.set(profileChoices(result)[0] ?? null);
    }
  }

  /** Starts the detection once per page, in the hardware step, unless a job is followed. */
  private maybeStartHardware(): void {
    if (this.step() === 'hardware' && !this.hardwareRequested && this.followedJobId === null) {
      void this.startHardware();
    }
  }

  private async startHardware(): Promise<void> {
    this.hardwareRequested = true;
    this.actionError.set(null);
    try {
      this.follow(await this.api.hardware(this.abort.signal));
    } catch (err) {
      if (!isAbort(err)) this.showError(err);
    }
  }

  protected retryHardware(): void {
    this.hardwareJob.set(null);
    this.choice.set(null);
    void this.startHardware();
  }

  protected confirmProfile(): void {
    const id = this.choice();
    if (!id) return;
    this.actionError.set(null);
    this.memory.update((m) => ({ ...m, profileId: id }));
  }

  protected back(): void {
    this.actionError.set(null);
    this.confirmingDownload.set(false);
    this.memory.update((m) => ({ ...m, profileId: null }));
  }

  /* ---- models ------------------------------------------------------------------------- */

  /** Starts the download; the button only exists once the admin saw the network hosts. */
  protected async download(): Promise<void> {
    const profile = this.profile();
    if (!profile || !this.confirmingDownload()) return;
    this.modelJob.set(null);
    await this.act(async () => {
      this.follow(await this.api.download(profile, this.abort.signal));
      this.confirmingDownload.set(false);
    });
  }

  protected async importPack(): Promise<void> {
    const profile = this.profile();
    const path = pastedPath(this.packPath());
    const problem = pathProblem(path);
    this.packProblem.set(problem ? i18nText(problem) : null);
    if (!profile || problem) return;
    // A new attempt: the last job's failure no longer applies (#261).
    this.modelJob.set(null);
    await this.act(async () => {
      this.follow(await this.api.importPack(profile, path, this.abort.signal));
    });
  }

  /** Fills the path field with a found pack; the import itself stays the admin's click. */
  protected choosePack(pack: FoundPack): void {
    this.packPath.set(pack.path);
    this.packProblem.set(null);
  }

  /**
   * Searches for model packs in the model step while no setup job runs (run-all would refuse
   * it: 409), unless a search runs or answered already, or this Polder cannot search. So a
   * search refused while a job ran is made again once that job ended.
   */
  private maybeSearchPacks(): void {
    const state = this.packSearch().state;
    if (
      this.step() === 'models' &&
      !this.jobRunning() &&
      this.followedJobId === null &&
      (state === 'idle' || state === 'failed')
    ) {
      void this.searchPacks();
    }
  }

  /**
   * Looks for model packs on this computer (read-only), quietly: a failure (a 409 while
   * another setup job runs, a failed job, the gateway) never shows an error; it leaves the
   * path field and "Search again". Only the latest search's answer counts.
   */
  protected async searchPacks(): Promise<void> {
    const run = ++this.packSearchRun;
    this.packJobId = null;
    this.packPoller.stop();
    this.packSearchDeadline = Date.now() + (this.intervals.packSearchMax ?? PACK_SEARCH_MAX_MS);
    this.packSearch.update((s) => ({ state: 'searching', packs: s.packs }));
    try {
      const job = await this.api.findPacks(this.abort.signal);
      if (run !== this.packSearchRun) {
        // Stopped meanwhile (the step or the page went): it must not hold run-all's job slot.
        if (job.state === 'running') this.cancelPackJob(job.id);
        return;
      }
      if (this.packSearchAnswered(job)) {
        this.packJobId = job.id;
        this.packPoller.start();
      }
    } catch (err) {
      if (run === this.packSearchRun) this.packSearchFailed(err);
    }
  }

  private async pollPackSearch(): Promise<PollResult> {
    const id = this.packJobId;
    const run = this.packSearchRun;
    if (id === null) return false;
    try {
      const job = await this.api.job(id, this.abort.signal);
      if (run !== this.packSearchRun) return false;
      if (!this.packSearchAnswered(job)) return false;
      if (Date.now() < this.packSearchDeadline) return true;
      // Too long: give up quietly, and free run-all's job slot.
      this.cancelPackJob(id);
      this.packSearch.set({ state: 'failed', packs: [] });
    } catch (err) {
      if (run === this.packSearchRun) this.packSearchFailed(err);
    }
    this.packJobId = null;
    return false;
  }

  /**
   * Ends a search under way, if any: its answers no longer count and its job is cancelled,
   * quietly. A later visit to the step searches again.
   */
  private stopPackSearch(): void {
    if (this.packSearch().state !== 'searching') return;
    this.packSearchRun++;
    this.packPoller.stop();
    this.cancelPackJob(this.packJobId);
    this.packJobId = null;
    this.packSearch.set({ state: 'failed', packs: [] });
  }

  /**
   * Cancels a search's job in run-all, quietly. Without the page's abort signal: it must also
   * reach run-all when the page goes.
   */
  private cancelPackJob(id: string | null): void {
    if (id === null) return;
    this.api.cancel(id).catch(() => undefined);
  }

  /** Shows a search's answer; true while it still runs. */
  private packSearchAnswered(job: SetupJob): boolean {
    if (job.state === 'running') return true;
    const packs = foundPacks(job);
    this.packSearch.set(packs === null ? { state: 'failed', packs: [] } : { state: 'done', packs });
    return false;
  }

  private packSearchFailed(err: unknown): void {
    if (isAbort(err)) return;
    const failure =
      err instanceof SetupApiError ? packSearchFailure(err.status, err.code) : 'failed';
    this.packSearch.set({ state: failure === 'unsupported' ? 'unsupported' : 'failed', packs: [] });
    // As any request: a lost admin session ends the wizard's polling and says so.
    if (failure === 'session') this.showError(err);
  }

  protected async cancelJob(): Promise<void> {
    const id = this.followedJobId;
    if (id === null) return;
    try {
      const job = await this.api.cancel(id, this.abort.signal);
      this.showJob(job);
      if (job.state !== 'running') {
        this.jobPoller.stop();
        this.jobEnded(job);
      }
    } catch (err) {
      if (!isAbort(err)) this.showError(err);
    }
  }

  /* ---- branding and folder ------------------------------------------------------------ */

  protected brandingDone(): void {
    this.memory.update((m) => ({ ...m, brandingDone: true, reopen: null }));
  }

  protected async setFolder(): Promise<void> {
    const path = pastedPath(this.folderPath());
    const problem = pathProblem(path);
    this.folderProblem.set(problem ? i18nText(problem) : null);
    if (problem) return;
    this.folderChangedAfterSetup.set(false);
    this.agentRestarted.set(false);
    // A new attempt: the last job's failure no longer applies (#261).
    this.folderJob.set(null);
    await this.act(async () => {
      this.follow(await this.api.folder(path, this.abort.signal));
    });
  }

  protected folderDone(): void {
    this.actionError.set(null);
    this.memory.update((m) => ({ ...m, folderDone: true, reopen: null }));
  }

  protected reopen(step: 'branding' | 'folder'): void {
    this.actionError.set(null);
    this.memory.update((m) => ({ ...m, reopen: step, finishRequested: false }));
  }

  /* ---- finish and index --------------------------------------------------------------- */

  protected async finish(): Promise<void> {
    await this.act(async () => {
      const language = this.answerLanguage();
      if (language && !(await language.save())) return;
      if (!(await this.addStartMenuShortcut())) return;
      await this.api.finish(this.abort.signal);
      this.memory.update((m) => ({ ...m, finishRequested: true }));
    });
  }

  protected setShortcutWanted(wanted: boolean): void {
    this.shortcutWanted.set(wanted);
    this.shortcutBusy.set(false);
  }

  /**
   * Runs the Start menu shortcut job when run-all offers it and the box is ticked, and waits for
   * it: run-all runs one job at a time, so the reload would be refused while it runs. False when
   * it failed; the reason is shown and the admin may untick the box and finish without it.
   */
  private async addStartMenuShortcut(): Promise<boolean> {
    this.shortcutError.set(null);
    this.shortcutBusy.set(false);
    if (!this.status()?.startMenuShortcut || !this.shortcutWanted() || this.shortcutDone()) {
      return true;
    }
    let ref: SetupJobRef;
    try {
      ref = await this.api.startMenuShortcut(this.abort.signal);
    } catch (err) {
      // 409 because another setup job runs: the hint says to retry or to untick the box. Any other
      // refusal (run-all is stopping) goes the normal way.
      if (err instanceof SetupApiError && err.status === 409 && isBusyRefusal(err)) {
        this.shortcutBusy.set(true);
        return false;
      }
      throw err;
    }
    let job = await this.api.job(ref.id, this.abort.signal);
    for (let polls = 0; job.state === 'running' && polls < SHORTCUT_MAX_POLLS; polls++) {
      await new Promise((resolve) => setTimeout(resolve, this.intervals.job));
      job = await this.api.job(ref.id, this.abort.signal);
    }
    if (job.state === 'succeeded') {
      this.shortcutDone.set(true);
      return true;
    }
    this.shortcutError.set(this.failureText(job));
    return false;
  }

  /**
   * Starts "Test this computer" (#313) and follows it until it ends. Run-all bounds the job's
   * time itself; the finish button waits meanwhile, because run-all runs one job at a time.
   */
  protected async testComputer(): Promise<void> {
    this.benchError.set(null);
    this.benchJob.set(null);
    try {
      const ref = await this.api.benchmark(this.abort.signal);
      let job = await this.api.job(ref.id, this.abort.signal);
      this.benchJob.set(job);
      for (let polls = 0; job.state === 'running' && polls < BENCHMARK_MAX_POLLS; polls++) {
        await new Promise((resolve) => setTimeout(resolve, this.intervals.job));
        job = await this.api.job(ref.id, this.abort.signal);
        this.benchJob.set(job);
      }
      if (job.state === 'failed') {
        this.benchError.set(this.failureText(job));
      }
    } catch (err) {
      if (isAbort(err)) return;
      this.benchJob.set(null);
      this.benchError.set(englishText(err instanceof Error ? err.message : String(err)));
    }
  }

  /** Why `job` ended without success: its error in the page language where its code is known. */
  private failureText(job: SetupJob): I18nText {
    return jobErrorText(job, this.language.lang()) ?? englishText(job.state);
  }

  protected cancelBenchmark(): void {
    const id = this.benchJob()?.id;
    if (id) this.api.cancel(id, this.abort.signal).catch(() => undefined);
  }

  protected skipWait(): void {
    this.memory.update((m) => ({ ...m, waitSkipped: true }));
  }

  protected async index(): Promise<void> {
    await this.act(async () => {
      const before = await this.lastIndexRunId();
      const answer = await this.api.index(this.abort.signal);
      // A run that was running already is the one to show: there is no new run to wait for.
      this.indexAwaitAfter.set(answer.index === 'started' ? before : undefined);
      this.indexAnswer.set(answer.index);
      this.memory.update((m) => ({ ...m, indexRequested: true }));
    });
  }

  /**
   * The id of the latest index run, null when there is none or it cannot be read (the status is
   * for admins and needs the filesystem agent; indexing starts regardless).
   */
  private async lastIndexRunId(): Promise<string | null> {
    try {
      const res = await this.indexStatus.status(this.abort.signal);
      return res.status?.lastRun?.id ?? null;
    } catch {
      return null;
    }
  }

  /**
   * Runs one action: clears the last error, shows a refusal with the server's reason, and
   * reads the status again (a refusal often means the setup moved on elsewhere).
   */
  private async act(action: () => Promise<void>): Promise<void> {
    this.acting.set(true);
    this.actionError.set(null);
    try {
      await action();
    } catch (err) {
      if (isAbort(err)) return;
      this.showError(err);
    } finally {
      this.acting.set(false);
    }
    if (!this.sessionEnded()) this.statusPoller.start();
  }

  /** Shows an action's failure; a 401/403 means the admin session ended. */
  private showError(err: unknown): void {
    if (err instanceof SetupApiError && pollFailure(err.status) === 'session') {
      this.statusError.set(err.text);
      this.endSession();
      return;
    }
    this.actionError.set(toActionError(err));
  }
}
