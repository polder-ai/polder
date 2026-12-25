/**
 * OfficeFilesComponent — "Older Office files" in Administration → Settings (issue #239, ADR
 * 0021): switches an installed LibreOffice on or off for `.doc` and `.xls` files.
 *
 * Polder never ships or downloads LibreOffice; this section only finds a copy that is already
 * installed on the computer Polder runs on, shows what it found (with its version), and stores
 * the choice. Everything goes through the setup jobs of the gateway (`/api/setup/libreoffice/find`
 * and `/api/setup/libreoffice`, single-user mode only; they answer 404 under sign-in, where the
 * page shows a note instead). The section lives outside the settings form: each action is a job
 * that runs at once, apart from Save.
 *
 *   - On load, and on "Search for LibreOffice": the read-only `find-libreoffice` job lists the
 *     installations (path, version or the reason it cannot be used) and the stored choice.
 *   - "Turn on" with a typed path, or with a found installation: the `libreoffice` job checks
 *     the program, runs `soffice --version` once, stores the choice and restarts the documents
 *     agent. A typed path the gateway refuses shows its reason under the field; the reason for a
 *     found program shows in the general error area.
 *   - While the search runs it can be cancelled, and a path can be typed meanwhile. When it ends
 *     without a result the state says the setting is not known; a setting the gateway could not
 *     read is shown as such, never as "Off".
 *   - "Turn off": the built-in readers apply again.
 *   - When the search says Polder cannot block LibreOffice's network access on this computer
 *     (`confinement.enforced` false, ADR 0022), it cannot be switched on: the turn-on controls
 *     are disabled and a note says why; a choice that is on is said to be unused. "Turn off"
 *     stays available.
 *   - The outcome says whether the documents agent restarted. When the restart failed, the
 *     setting is saved and Polder must restart; the job's own error text is shown as plain text.
 *     When a change ends, focus moves to its outcome or error.
 *
 * A change applies at the next indexing run: the documents agent reads the stored `.doc` and
 * `.xls` files again then (it remembers how it read them, and the files whose way changed count
 * as never parsed; #356), also those that could not be read before.
 * Texts from the server (versions, paths, errors) are rendered with interpolation, never as HTML.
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
import {
  SETUP_LIBREOFFICE_BINARY_NAMES,
  type LibreOfficeChoice,
  type LibreOfficeInstallation,
  type SetupFindLibreOfficeResult,
  type SetupJob,
  type SetupLibreOfficeRequest,
  type SetupLibreOfficeResult,
} from '@polder-ai/shared-types';

import { I18nTextPipe } from '../../i18n/i18n-text.pipe';
import { type I18nText, i18nText } from '../../i18n/i18n-text';
import { LanguageService } from '../../i18n/language.service';
import { BrandingService } from '../../services/branding.service';
import {
  confinementProblemText,
  installationErrorText,
  isEnglishFallback,
  libreOfficeProblemText,
  refusalText,
} from '../setup/setup-texts';
import { SetupApiError, SetupApiService, serverText } from '../setup/setup-api.service';
import { SetupJobComponent } from '../setup/setup-job.component';
import {
  Poller,
  SETUP_POLL_INTERVALS,
  pastedPath,
  pathProblem,
  pathReason,
  pollFailure,
} from '../setup/setup.state';

/** Which job the section follows. */
type Action = 'search' | 'change';

/** How the last change ended. */
export type OfficeOutcome =
  | { kind: 'on' | 'off'; restarted: boolean | null }
  | { kind: 'restart-failed'; server: string | null };

/** True when the file name of `path` (either separator) is a name of LibreOffice's program. */
export function hasProgramName(path: string): boolean {
  const name = path.slice(Math.max(path.lastIndexOf('/'), path.lastIndexOf('\\')) + 1);
  return SETUP_LIBREOFFICE_BINARY_NAMES.includes(name.toLowerCase());
}

/** Why a typed path cannot be sent, as an I18nText, or null; the gateway checks the rest. */
export function officePathProblem(path: string): I18nText | null {
  const key = pathProblem(path);
  if (key !== null) return i18nText(key);
  return hasProgramName(path) ? null : i18nText('admin.libreoffice.pathName');
}

/** The gateway's reason for a refused program path, in the page language. */
export function officeReason(reason: string): I18nText {
  return /^must be named /.test(reason)
    ? i18nText('admin.libreoffice.pathName')
    : pathReason(reason);
}

function isAbort(err: unknown): boolean {
  return err instanceof DOMException && err.name === 'AbortError';
}

function result<T>(job: SetupJob, kind: SetupJob['kind']): Partial<T> | null {
  return job.kind === kind && job.state === 'succeeded' && job.result !== null
    ? (job.result as unknown as Partial<T>)
    : null;
}

@Component({
  selector: 'pl-office-files',
  imports: [TranslocoPipe, I18nTextPipe, SetupJobComponent],
  template: `
    <section class="office" aria-labelledby="office-title" data-testid="office">
      <h2 id="office-title">{{ 'admin.libreoffice.title' | transloco }}</h2>
      <p class="hint">{{ 'admin.libreoffice.intro' | transloco: product() }}</p>
      <details class="why" data-testid="office-why">
        <summary>{{ 'admin.libreoffice.why.title' | transloco }}</summary>
        <p>{{ 'admin.libreoffice.why.body' | transloco: product() }}</p>
        <ul>
          <li>{{ 'admin.libreoffice.why.parts' | transloco }}</li>
          <li>{{ 'admin.libreoffice.why.images' | transloco }}</li>
          <li>{{ 'admin.libreoffice.why.old' | transloco }}</li>
        </ul>
        <p>{{ 'admin.libreoffice.why.notNeeded' | transloco }}</p>
      </details>

      @if (notHere()) {
        <p class="hint" data-testid="office-not-here">
          {{ 'admin.libreoffice.notHere' | transloco }}
        </p>
      } @else {
        <p class="state" role="status" aria-live="polite" data-testid="office-state">
          @let c = current();
          @if (c === undefined) {
            {{
              (searched() ? 'admin.libreoffice.stateUnreadable' : 'admin.libreoffice.stateUnknown')
                | transloco
            }}
          } @else if (unreadable()) {
            {{ 'admin.libreoffice.stateDamaged' | transloco }}
          } @else if (c?.enabled && noNetworkBlock()) {
            <span data-testid="office-not-used">{{
              'admin.libreoffice.notUsed' | transloco: product()
            }}</span>
            <code data-testid="office-current-path">{{ c?.path }}</code>
          } @else if (c?.enabled) {
            {{
              'admin.libreoffice.stateOn'
                | transloco: { version: c?.version || '?', product: branding.name() }
            }}
            <code data-testid="office-current-path">{{ c?.path }}</code>
          } @else {
            {{ 'admin.libreoffice.stateOff' | transloco: product() }}
          }
        </p>
        @if (noNetworkBlock(); as block) {
          <p class="note" data-testid="office-no-network-block">
            {{ 'admin.libreoffice.noNetworkBlock' | transloco: product() }}
            @if (blockProblem(); as why) {
              <span class="muted server-text" data-testid="office-block-problem"
                >({{ why | plText }})</span
              >
            }
          </p>
        }
        @if (problem(); as p) {
          <p class="error" role="alert" data-testid="office-problem">
            {{ 'admin.libreoffice.problem' | transloco }}
            <span class="server-text">{{ p | plText }}</span>
          </p>
        }

        @if (outcomeKey(); as key) {
          <p
            class="outcome"
            role="status"
            aria-live="polite"
            tabindex="-1"
            data-testid="office-outcome"
          >
            {{ key | transloco: product() }}
            @if (outcomeServer(); as server) {
              <span class="server-text" data-testid="office-outcome-server">{{ server }}</span>
            }
          </p>
        }

        <div class="actions">
          <button
            type="button"
            class="pl-btn"
            data-testid="office-search"
            [disabled]="busy() !== null"
            (click)="search()"
          >
            {{
              (busy() === 'search'
                ? 'admin.libreoffice.searching'
                : found()
                  ? 'admin.libreoffice.searchAgain'
                  : 'admin.libreoffice.search'
              ) | transloco
            }}
          </button>
          @if (current()?.enabled || unreadable()) {
            <button
              type="button"
              class="pl-btn"
              data-testid="office-off"
              [disabled]="busy() !== null"
              (click)="turnOff()"
            >
              {{ 'admin.libreoffice.turnOff' | transloco }}
            </button>
          }
        </div>

        @if (found(); as f) {
          @if (f.installations.length === 0) {
            <p class="hint" data-testid="office-none">
              {{ 'admin.libreoffice.foundNone' | transloco }}
            </p>
          } @else {
            <p class="found-title">{{ 'admin.libreoffice.found' | transloco }}</p>
            <ul class="found" data-testid="office-found">
              @for (item of f.installations; track item.path; let i = $index) {
                <li [attr.data-testid]="'office-found-item'">
                  <code [id]="'office-found-path-' + i">{{ item.path }}</code>
                  <span class="muted">
                    @if (item.version) {
                      {{ 'admin.libreoffice.foundVersion' | transloco: { version: item.version } }}
                    } @else {
                      {{ 'admin.libreoffice.foundUnusable' | transloco }}
                      <span class="server-text" data-testid="office-found-error">{{
                        unusableText(item) | plText
                      }}</span>
                    }
                  </span>
                  @if (item.version) {
                    <button
                      type="button"
                      class="pl-btn"
                      data-testid="office-use"
                      [attr.aria-describedby]="'office-found-path-' + i"
                      [disabled]="busy() !== null || noNetworkBlock() !== null"
                      (click)="turnOn(item)"
                    >
                      {{ 'admin.libreoffice.useThis' | transloco }}
                    </button>
                  }
                </li>
              }
            </ul>
          }
        }

        <form class="typed" (submit)="$event.preventDefault(); turnOnTyped()" novalidate>
          <label class="field">
            <span>{{ 'admin.libreoffice.pathLabel' | transloco }}</span>
            <input
              type="text"
              class="pl-input"
              name="libreofficePath"
              autocomplete="off"
              spellcheck="false"
              data-testid="office-path"
              [attr.aria-describedby]="
                pathError() ? 'office-path-hint office-path-error' : 'office-path-hint'
              "
              [attr.aria-invalid]="pathError() ? 'true' : null"
              [value]="typed()"
              [disabled]="busy() === 'change' || noNetworkBlock() !== null"
              (input)="typePath($event)"
            />
            <small class="hint" id="office-path-hint">{{
              'admin.libreoffice.pathHint' | transloco: product()
            }}</small>
            @if (pathError(); as e) {
              <small class="field-error" id="office-path-error" data-testid="office-path-error">{{
                e | plText
              }}</small>
            }
          </label>
          <button
            type="submit"
            class="pl-btn pl-btn--primary"
            data-testid="office-on"
            [disabled]="busy() !== null || noNetworkBlock() !== null"
          >
            {{ 'admin.libreoffice.turnOn' | transloco }}
          </button>
        </form>

        @if (showJob(); as j) {
          <div tabindex="-1" data-testid="office-job">
            <pl-setup-job [job]="j" [cancellable]="busy() === 'search'" (cancel)="cancelSearch()" />
          </div>
        }
        @if (error(); as e) {
          <div class="error" role="alert" tabindex="-1" data-testid="office-error">
            <p>{{ e.text | plText }}</p>
            @if (e.server; as server) {
              <p class="server-text">{{ server | plText }}</p>
            }
          </div>
        }

        <p class="hint">{{ 'admin.libreoffice.after' | transloco }}</p>
      }
    </section>
  `,
  styles: [
    `
      .office {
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
      .hint,
      .muted {
        color: var(--pl-fg-muted);
      }
      .state,
      .note {
        font-weight: 500;
      }
      code {
        font-family: var(--pl-font-mono);
        font-size: 0.82rem;
        overflow-wrap: anywhere;
      }
      .server-text {
        white-space: pre-wrap;
        overflow-wrap: anywhere;
      }
      .actions {
        display: flex;
        flex-wrap: wrap;
        gap: 8px;
        margin: 12px 0;
      }
      .found-title {
        font-weight: 500;
      }
      .found {
        list-style: none;
        padding: 0;
        margin: 8px 0;
        display: flex;
        flex-direction: column;
        gap: 8px;
      }
      .found li {
        display: flex;
        flex-wrap: wrap;
        align-items: center;
        gap: 4px 12px;
      }
      .typed {
        display: flex;
        flex-direction: column;
        align-items: flex-start;
        gap: 8px;
        margin-top: 12px;
      }
      .field {
        display: flex;
        flex-direction: column;
        gap: 4px;
        align-self: stretch;
      }
      .field > span {
        font-weight: 500;
        font-size: 0.9rem;
      }
      .field-error,
      .error {
        color: var(--pl-danger);
      }
    `,
  ],
})
export class OfficeFilesComponent {
  private readonly api = inject(SetupApiService);
  private readonly language = inject(LanguageService);
  protected readonly branding = inject(BrandingService);
  private readonly intervals = inject(SETUP_POLL_INTERVALS);
  private readonly abort = new AbortController();
  private readonly host = inject<ElementRef<HTMLElement>>(ElementRef);
  private readonly injector = inject(Injector);
  private readonly poller = new Poller(() => this.poll(), this.intervals.job);
  /** The job being followed; null when none. */
  private jobId: string | null = null;
  private action: Action = 'search';
  /** Bumped by every start, so the answer of an older job is ignored. */
  private run = 0;
  /** What the running change asked for, for the outcome. */
  private asked: boolean | null = null;
  /** True while the running change was started with the typed path. */
  private typedChange = false;
  /** The `run` of the search started on load; its "busy" answer is not an error to show. */
  private loadRun = -1;

  /** The product name for the texts that say it (`{{ product }}`); follows a rename. */
  protected readonly product = computed(() => ({ product: this.branding.name() }));

  /** What the last search found; null until one answered. */
  protected readonly found = signal<SetupFindLibreOfficeResult | null>(null);
  /** The stored choice: undefined until known, null when none was ever made. */
  protected readonly current = signal<LibreOfficeChoice | null | undefined>(undefined);
  /** A search ended (or failed) without telling the stored choice. */
  protected readonly searched = signal(false);
  /** The gateway could not read the stored choice (damaged file, or a program that fails checks). */
  protected readonly unreadable = signal(false);
  protected readonly busy = signal<Action | null>(null);
  protected readonly job = signal<SetupJob | null>(null);
  protected readonly outcome = signal<OfficeOutcome | null>(null);
  protected readonly error = signal<{ text: I18nText; server: I18nText | null } | null>(null);
  protected readonly pathError = signal<I18nText | null>(null);
  protected readonly typed = signal('');
  /** The setup routes do not exist here: sign-in is on. */
  protected readonly notHere = signal(false);

  /**
   * The last search's answer when this computer cannot run LibreOffice without network, else
   * null (blocked, or not known: an older gateway leaves it out and the switch stays usable;
   * run-all refuses to switch on without a block anyway).
   */
  protected readonly noNetworkBlock = computed(() => {
    const block = this.found()?.confinement;
    return block !== undefined && block.enforced === false ? block : null;
  });

  /** Why the network block is not enforced, in the page language where its code is known. */
  protected readonly blockProblem = computed(() => {
    const block = this.noNetworkBlock();
    return block ? confinementProblemText(block, this.language.lang()) : null;
  });

  /** Why a found program cannot be used, in the page language where its code is known (#261). */
  protected unusableText(item: LibreOfficeInstallation): I18nText | null {
    return installationErrorText(item, this.language.lang());
  }

  /** Why the stored choice cannot be read, in the page language where its code is known (#261). */
  protected readonly problem = computed(() => {
    const found = this.found();
    return this.unreadable() && found?.problem
      ? libreOfficeProblemText(found, this.language.lang())
      : null;
  });

  /** The job to show: while it runs, or when it failed (its error text). */
  protected readonly showJob = computed(() => {
    const job = this.job();
    return job !== null && (job.state === 'running' || job.state === 'failed') ? job : null;
  });

  protected readonly outcomeServer = computed(() => {
    const o = this.outcome();
    return o?.kind === 'restart-failed' ? o.server : null;
  });

  protected readonly outcomeKey = computed(() => {
    const o = this.outcome();
    if (o === null) return null;
    if (o.kind === 'restart-failed') return 'admin.libreoffice.outcome.restartFailed';
    const base = `admin.libreoffice.outcome.${o.kind}`;
    return o.restarted === true ? `${base}Restarted` : `${base}Later`;
  });

  constructor() {
    inject(DestroyRef).onDestroy(() => {
      this.poller.stop();
      this.abort.abort();
    });
    void this.search();
    // begin() ran synchronously inside search().
    this.loadRun = this.run;
  }

  protected typePath(event: Event): void {
    this.typed.set((event.target as HTMLInputElement).value);
    this.pathError.set(null);
  }

  /** Lists the installed LibreOffice programs and the stored choice. */
  protected async search(): Promise<void> {
    this.begin('search');
    await this.start(() => this.api.findLibreOffice(this.abort.signal));
  }

  protected async turnOnTyped(): Promise<void> {
    if (this.noNetworkBlock() !== null) return;
    const path = pastedPath(this.typed());
    const problem = officePathProblem(path);
    if (problem !== null) {
      this.pathError.set(problem);
      return;
    }
    await this.change({ enabled: true, path }, true);
  }

  protected async turnOn(item: LibreOfficeInstallation): Promise<void> {
    await this.change({ enabled: true, path: item.path });
  }

  protected async turnOff(): Promise<void> {
    await this.change({ enabled: false });
  }

  /** Asks the gateway to cancel the search that runs; the next poll shows how it ended. */
  protected async cancelSearch(): Promise<void> {
    const id = this.jobId;
    if (id === null || this.action !== 'search') return;
    const run = this.run;
    try {
      const job = await this.api.cancel(id, this.abort.signal);
      if (run !== this.run) return;
      this.job.set(job);
      if (job.state !== 'running') {
        this.poller.stop();
        this.ended(job);
      }
    } catch (err) {
      if (isAbort(err) || run !== this.run) return;
      this.error.set(
        err instanceof SetupApiError
          ? { text: err.text, server: this.refusal(err) }
          : { text: i18nText('errors.network'), server: null },
      );
    }
  }

  private async change(request: SetupLibreOfficeRequest, typed = false): Promise<void> {
    this.begin('change');
    this.typedChange = typed;
    this.asked = request.enabled;
    await this.start(() => this.api.libreOffice(request, this.abort.signal));
  }

  private begin(action: Action): void {
    this.run++;
    this.poller.stop();
    this.jobId = null;
    this.action = action;
    this.busy.set(action);
    this.error.set(null);
    this.pathError.set(null);
    this.job.set(null);
    if (action === 'change') this.outcome.set(null);
    else this.searched.set(false);
  }

  /** Moves focus to what the change ended with: its outcome, its error, or its failed job. */
  private focusResult(): void {
    afterNextRender(
      () => {
        const target = this.host.nativeElement.querySelector<HTMLElement>(
          '[data-testid="office-outcome"], [data-testid="office-error"], [data-testid="office-job"]',
        );
        target?.focus();
      },
      { injector: this.injector },
    );
  }

  private async start(starter: () => Promise<{ id: string }>): Promise<void> {
    const run = this.run;
    try {
      const ref = await starter();
      if (run !== this.run) return;
      this.jobId = ref.id;
      this.poller.start();
    } catch (err) {
      if (run === this.run) this.failed(err);
    }
  }

  private async poll(): Promise<boolean | 'backoff'> {
    const id = this.jobId;
    const run = this.run;
    if (id === null) return false;
    let job: SetupJob;
    try {
      job = await this.api.job(id, this.abort.signal);
    } catch (err) {
      if (isAbort(err) || run !== this.run) return false;
      if (!(err instanceof SetupApiError)) return true;
      // Sign-in mode, a job run-all forgot (it restarted), a lost session or a refused request:
      // asking again gives the same answer.
      if (err.signIn || err.code === 'job_not_found') return this.stopWith(err);
      switch (pollFailure(err.status)) {
        case 'backoff':
          return 'backoff';
        case 'retry':
          return true;
        default:
          return this.stopWith(err);
      }
    }
    if (run !== this.run) return false;
    this.job.set(job);
    if (job.state === 'running') return true;
    this.ended(job);
    return false;
  }

  private stopWith(err: SetupApiError): false {
    this.failed(err);
    return false;
  }

  private ended(job: SetupJob): void {
    this.busy.set(null);
    if (job.state === 'succeeded') {
      // An error from before (a cancel that failed, a refused request) says nothing about a job
      // that went on to succeed (#356).
      this.error.set(null);
      this.pathError.set(null);
    }
    if (this.action === 'search') {
      const found = result<SetupFindLibreOfficeResult>(job, 'find-libreoffice');
      if (found !== null) {
        this.found.set({
          installations: Array.isArray(found.installations) ? found.installations : [],
          current: found.current ?? null,
          ...(found.problem
            ? {
                problem: found.problem,
                ...(found.problem_code ? { problem_code: found.problem_code } : {}),
                ...(found.problem_params ? { problem_params: found.problem_params } : {}),
              }
            : {}),
          ...(found.confinement ? { confinement: found.confinement } : {}),
        });
        this.current.set(found.current ?? null);
        this.unreadable.set(Boolean(found.problem || found.currentUnreadable));
      } else {
        this.searched.set(true);
        if (job.state === 'cancelled') {
          this.error.set({ text: i18nText('admin.libreoffice.cancelled'), server: null });
        }
      }
      return;
    }
    const done = result<SetupLibreOfficeResult>(job, 'libreoffice');
    if (done !== null) {
      const enabled = done.enabled === true;
      this.current.set(
        enabled
          ? { enabled, path: done.path ?? '', version: done.version ?? '' }
          : { enabled, path: '', version: '' },
      );
      this.outcome.set({
        kind: enabled ? 'on' : 'off',
        restarted: Array.isArray(done.restarted) ? done.restarted.length > 0 : null,
      });
      this.unreadable.set(false);
      if (enabled) this.typed.set('');
      this.focusResult();
      return;
    }
    if (job.state === 'succeeded') {
      // No result to read (an unexpected answer): ask what is stored now.
      this.outcome.set({ kind: this.asked ? 'on' : 'off', restarted: null });
      this.focusResult();
      void this.search();
      return;
    }
    if (job.state === 'failed' && job.progress?.step === 'restart') {
      // The program was checked and the choice is saved; only the restart failed. Read it back.
      // A known code says no more than the outcome's own text: run-all's English is left out.
      const known = job.errorCode === 'libreoffice_restart_failed';
      this.outcome.set({ kind: 'restart-failed', server: known ? null : serverText(job.error) });
      this.focusResult();
      void this.search();
      return;
    }
    if (job.state === 'failed') this.focusResult();
  }

  private failed(err: unknown): void {
    this.busy.set(null);
    if (isAbort(err)) return;
    const change = this.action === 'change';
    if (!change) this.searched.set(true);
    if (!(err instanceof SetupApiError)) {
      this.error.set({ text: i18nText('errors.network'), server: null });
      if (change) this.focusResult();
      return;
    }
    if (err.signIn) {
      this.notHere.set(true);
      return;
    }
    // Run-all busy with another setup job when the page opens: the setting is just not known
    // yet; the state line says so and the search button tries again. No alert for that.
    if (!change && err.code === 'busy' && this.run === this.loadRun) return;
    const reason = err.fieldErrors['path'];
    if (reason !== undefined && change) {
      if (this.typedChange) {
        this.pathError.set(officeReason(reason));
        return;
      }
      // A found program: the typed field is not at fault.
      this.error.set({ text: officeReason(reason), server: null });
      this.focusResult();
      return;
    }
    this.error.set({ text: err.text, server: this.refusal(err) });
    if (change) this.focusResult();
  }

  /**
   * Why run-all refused the request, in the page language where its code is known (#261). A
   * refusal without a code this page knows has only run-all's English text: it is left out of
   * a page in another language (the general text above it says the request was refused), so a
   * Dutch refusal never ends in an English sentence (#356).
   */
  private refusal(err: SetupApiError): I18nText | null {
    const lang = this.language.lang();
    const text = refusalText(err.reason, err.serverMessage, lang);
    return text !== null && lang !== 'en' && isEnglishFallback(text) ? null : text;
  }
}
