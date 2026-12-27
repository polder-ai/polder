/**
 * The setup wizard's state machine and polling (issue #48), apart from the page so both are
 * plain functions to test.
 *
 * The step on screen is derived from GET /api/setup/status every time ({@link deriveStep}),
 * never stored: a reload of the page, or a restart of Polder, resumes where setup stands. The
 * page keeps only what the status cannot tell ({@link WizardMemory}): the profile the admin
 * confirmed, the optional steps passed, and a job it follows. The id of that job is kept in
 * localStorage ({@link storeJobId}), so the progress of a download survives a reload too.
 *
 *   no answer yet            loading (unreachable after a failure)
 *   404 from the setup API   sign-in: sign-in is on, the wizard is for single-user installs
 *   401 or 403               session-ended: the admin cookie expired or was signed out
 *   no control channel       no-channel: Polder was not started with the launcher
 *   setup mode:
 *     a job runs             the step of that job (hardware, models, folder)
 *     a reload runs/failed   finish
 *     models missing         hardware, then models once a profile is confirmed
 *     configs missing        models (the model step creates the configs)
 *     ready                  branding, folder, finish (a folder set already skips both)
 *   running mode:
 *     a model job runs       models
 *     a reload runs/failed   finish (run-all reloads by itself after the missing models)
 *     models missing         models: the recorded profile's (an update changed its model, #422)
 *     finished in this run   finish until the services answer, then index, then done
 *     never indexed          the same: run-all says no index run ever started (indexStarted)
 *     otherwise              finished: setup was done before
 *
 * Polling ({@link Poller}): the status every {@link STATUS_POLL_MS}, a running job every
 * {@link JOB_POLL_MS}; together well below the gateway's limit for the polled routes (120 a
 * minute). Each poll starts after the previous one ended, so a slow answer never piles up and
 * an older answer never overwrites a newer one. A refusal decides what happens next
 * ({@link pollFailure}): a lost session or a refused request stops polling, a throttled or
 * failing gateway is asked again later and later ({@link MAX_POLL_BACKOFF_MS} at most).
 */

import { InjectionToken } from '@angular/core';
import {
  APP_LANGUAGES,
  SETUP_JOB_ID_PATTERN,
  SETUP_MAX_PATH_LENGTH,
  type AppLanguage,
  type AppSettingsResponse,
  type AppSettingsUpdate,
  type FoundPack,
  type SetupFindPacksResult,
  type SetupHardwareResult,
  type SetupJob,
  type SetupJobKind,
  type SetupServiceStatus,
  type SetupStatus,
} from '@polder-ai/shared-types';

import { type I18nText, i18nText } from '../../i18n/i18n-text';
import { folderWarningTexts } from './setup-texts';

/** How often the wizard asks for the status, in ms (2–3 s). */
export const STATUS_POLL_MS = 2_500;

/** How often the wizard asks for a running job, in ms (1–2 s). */
export const JOB_POLL_MS = 1_500;

/** The polling intervals; specs make them short. */
export interface SetupPollIntervals {
  status: number;
  job: number;
  /** How long one search for model packs may run; PACK_SEARCH_MAX_MS when absent. */
  packSearchMax?: number;
}

export const SETUP_POLL_INTERVALS = new InjectionToken<SetupPollIntervals>('SETUP_POLL_INTERVALS', {
  providedIn: 'root',
  factory: () => ({ status: STATUS_POLL_MS, job: JOB_POLL_MS }),
});

/**
 * The services that must answer before the first question makes sense: the documents agent,
 * the language model and the embeddings. Names of tools/run-all.yaml.
 */
export const SETUP_REQUIRED_SERVICES = ['filesystem-agent', 'inference', 'embedding-shared'];

/** Where the id of the job the wizard follows is kept (an id only; it grants nothing). */
export const SETUP_JOB_STORAGE_KEY = 'polder.setup.job';

/** The longest wait between two polls while the gateway throttles or fails, in ms. */
export const MAX_POLL_BACKOFF_MS = 30_000;

export type SetupStep =
  | 'loading'
  | 'unreachable'
  | 'sign-in'
  | 'session-ended'
  | 'no-channel'
  | 'hardware'
  | 'models'
  | 'branding'
  | 'folder'
  | 'finish'
  | 'index'
  | 'done'
  | 'finished';

/** The steps of the progress list, in order. */
export const SETUP_FLOW: readonly SetupStep[] = [
  'hardware',
  'models',
  'branding',
  'folder',
  'finish',
  'index',
];

/** Steps in which the status no longer changes what is shown: polling stops there. */
export const STATUS_POLL_STOPS: ReadonlySet<SetupStep> = new Set([
  'sign-in',
  'session-ended',
  'done',
  'finished',
]);

/** What the page remembers that the status cannot tell. */
export interface WizardMemory {
  /** The profile the admin confirmed in the hardware step. */
  profileId: string | null;
  /** The branding step was saved or skipped. */
  brandingDone: boolean;
  /** The folder step was done or skipped (kept the sample documents). */
  folderDone: boolean;
  /** A step the admin went back to from the finish step. */
  reopen: 'branding' | 'folder' | null;
  /** This page asked run-all to finish the setup (POST /finish was accepted). */
  finishRequested: boolean;
  /** The admin chose to go on while a service still does not answer. */
  waitSkipped: boolean;
  /** Indexing was started (or already ran) from this page. */
  indexRequested: boolean;
  /** The kind of the job this page follows while it runs. */
  runningJob: SetupJobKind | null;
}

export function initialMemory(): WizardMemory {
  return {
    profileId: null,
    brandingDone: false,
    folderDone: false,
    reopen: null,
    finishRequested: false,
    waitSkipped: false,
    indexRequested: false,
    runningJob: null,
  };
}

/** What the page knows about the status route. */
export interface StatusView {
  status: SetupStatus | null;
  /** The setup API answered 404: sign-in is on (the routes exist in single-user mode only). */
  signIn: boolean;
  /** The setup API answered 401 or 403: this browser is no longer the administrator. */
  sessionEnded: boolean;
  /** The last status request failed (network, 5xx); the last status, if any, still counts. */
  failed: boolean;
}

/** The step to show: see the table in this file's header. */
export function deriveStep(view: StatusView, memory: WizardMemory): SetupStep {
  if (view.signIn) return 'sign-in';
  if (view.sessionEnded) return 'session-ended';
  const status = view.status;
  if (status === null) return view.failed ? 'unreachable' : 'loading';
  if (!status.channel.available) return 'no-channel';
  const reload = status.reload?.state ?? null;
  if (status.channel.mode === 'running') {
    if (memory.runningJob === 'filesystem-root') return 'finished';
    // #422: an update gave the recorded profile another model, which is not on disk. The model
    // step installs it; run-all then restarts the services by itself (a reload in running mode).
    if (memory.runningJob === 'download-models' || memory.runningJob === 'import-pack') {
      return 'models';
    }
    if (reload === 'running' || reload === 'failed') return 'finish';
    if (status.state === 'models-missing' && status.profile.recorded) return 'models';
    // Finished by this page, or by this run of Polder (a page opened during the reload).
    const justFinished = memory.finishRequested || reload === 'succeeded';
    // run-all says no index run ever started (an older run-all does not say: undefined), so
    // setup is not over yet, also on a page opened after a restart.
    const neverIndexed = status.profile.recorded && status.indexStarted === false;
    if (!justFinished && !neverIndexed) return 'finished';
    if (memory.indexRequested) return 'done';
    if (!servicesReady(status) && !memory.waitSkipped) return 'finish';
    // Another page started the reload: once everything answers, this one has nothing to wait for.
    return memory.finishRequested || memory.waitSkipped || neverIndexed ? 'index' : 'finished';
  }
  // Setup mode (or a mode run-all did not name).
  if (memory.runningJob === 'hardware') return 'hardware';
  if (memory.runningJob === 'download-models' || memory.runningJob === 'import-pack') {
    return 'models';
  }
  if (memory.runningJob === 'filesystem-root') return 'folder';
  if (reload === 'running') return 'finish';
  if (status.state === 'ready' && memory.reopen) return memory.reopen;
  if (reload === 'failed' || memory.finishRequested) return 'finish';
  if (status.state === 'ready') {
    const folder = status.folder.state;
    if (folder === 'set' || folder === 'edited') return 'finish';
    if (!memory.brandingDone) return 'branding';
    if (!memory.folderDone) return 'folder';
    return 'finish';
  }
  if (status.state === 'configs-missing') return 'models';
  return memory.profileId ? 'models' : 'hardware';
}

/**
 * The profile the model step installs: the confirmed one, else the one recorded already. In
 * running mode always the recorded one: run-all installs no other there (#422).
 */
export function modelProfile(status: SetupStatus | null, memory: WizardMemory): string | null {
  if (status?.channel.mode === 'running') return status.profile.id;
  return memory.profileId ?? status?.profile.id ?? null;
}

/**
 * Whether the model step only installs what the recorded profile misses in a running Polder
 * (#422): an update gave the profile another model.
 */
export function repairingModels(status: SetupStatus | null): boolean {
  return status?.channel.mode === 'running' && status.profile.recorded;
}

/** The required services as the status lists them; a missing one is null. */
export function requiredServices(
  status: SetupStatus,
): { name: string; service: SetupServiceStatus | null }[] {
  return SETUP_REQUIRED_SERVICES.map((name) => ({
    name,
    service: status.services.find((s) => s.name === name) ?? null,
  }));
}

/** True when every required service runs and answers on its port. */
export function servicesReady(status: SetupStatus): boolean {
  return requiredServices(status).every(({ service }) => service?.health === 'ok');
}

/**
 * The required services that failed once the reload succeeded: run-all gave up on them
 * (`stays down`), or it does not run them at all.
 */
export function serviceFailures(status: SetupStatus): string[] {
  if (status.reload?.state !== 'succeeded') return [];
  return requiredServices(status)
    .filter(({ service }) => service === null || service.state === 'stays down')
    .map(({ name }) => name);
}

/** The profiles the admin can choose from: the recommendation first, then every candidate. */
export function profileChoices(result: SetupHardwareResult): string[] {
  const ids = [
    result.profile_to_use,
    result.profile_id,
    ...result.candidates.map((c) => c.profile_id),
  ].filter((id): id is string => typeof id === 'string' && id.length > 0);
  return [...new Set(ids)];
}

/** Whether `id` can run here but is not recommended for this computer (`recommended: false`). */
export function notRecommended(result: SetupHardwareResult, id: string): boolean {
  return result.candidates.some((c) => c.profile_id === id && c.recommended === false);
}

/** The figures the wizard shows for one profile's download (#279), as text for translation. */
export interface DownloadFigures {
  /** Download size, such as "4.4 GB" (10^9 bytes, in the page's language). */
  download: string;
  /** Free space to keep in the models folder, in the same unit. */
  disk: string;
  /** Rough download time in whole minutes at `speed`. */
  minutes: number;
  /** The connection speed in Mbit/s. */
  speed: number;
}

/**
 * What profile `id` downloads and needs on disk, from the hardware result (the `size` fields
 * of `tools/models.yaml`); null when the result has no figures for it.
 */
export function downloadFigures(
  result: SetupHardwareResult | null,
  id: string | null,
  lang: string,
): DownloadFigures | null {
  const figures = id ? result?.downloads?.[id] : undefined;
  const speed = result?.download_mbit_s;
  if (!figures || !speed || !Number.isFinite(speed) || speed <= 0) return null;
  const { download_bytes: download, disk_bytes: disk } = figures;
  // A profile with no sized download (no GGUF files) shows the general note instead.
  if (!Number.isFinite(download) || !Number.isFinite(disk) || download <= 0) return null;
  return {
    download: formatGigabytes(download, lang),
    disk: formatGigabytes(disk, lang),
    minutes: Math.max(1, Math.ceil((download * 8) / (speed * 1e6) / 60)),
    speed,
  };
}

/** The hardware job's result, when it succeeded and holds one. */
export function hardwareResult(job: SetupJob | null): SetupHardwareResult | null {
  if (job?.kind !== 'hardware' || job.state !== 'succeeded' || job.result === null) return null;
  const result = job.result as Partial<SetupHardwareResult>;
  return Array.isArray(result.candidates) ? (result as SetupHardwareResult) : null;
}

/**
 * The folder job's warnings (a network share): in the page language where run-all sent a code
 * this page knows (#261), else as run-all wrote them.
 */
export function folderWarnings(job: SetupJob | null, lang = 'en'): I18nText[] {
  if (job?.kind !== 'filesystem-root' || job.result === null) return [];
  return folderWarningTexts(job.result, lang);
}

/**
 * A path as pasted into a path field: line breaks and tabs at the ends removed, and one pair of
 * quotes around it too. Windows Explorer's "Copy as path" wraps the path in double quotes, and
 * macOS can wrap one in single quotes; the gateway refuses both as not absolute. Double quotes are
 * stripped only when the inside holds no other double quote, so a lone or unbalanced quote stays
 * and the gateway reports it. Single quotes are stripped only around a path that starts with "/",
 * because an apostrophe inside is part of a folder name. Spaces are left alone:
 * a folder name may end in one, and the gateway reports a stray space instead of the wizard
 * quietly choosing another folder.
 */
export function pastedPath(text: string): string {
  const trimmed = text.replace(/^[\r\n\t]+|[\r\n\t]+$/g, '');
  if (trimmed.length >= 2 && trimmed.startsWith('"') && trimmed.endsWith('"')) {
    const inside = trimmed.slice(1, -1);
    if (!inside.includes('"')) return inside;
  }
  if (trimmed.startsWith("'/") && trimmed.endsWith("'")) return trimmed.slice(1, -1);
  return trimmed;
}

/**
 * Why a typed path cannot be sent, as a translation key under `setup.path`, or null. Only what
 * the browser can tell from the text; the gateway checks the rest (absolute, on this computer).
 */
export function pathProblem(value: string): string | null {
  if (value.trim() === '') return 'setup.path.empty';
  if (value.length > SETUP_MAX_PATH_LENGTH) return 'setup.path.tooLong';
  if (/[\u0000-\u001f\u007f]/.test(value)) return 'setup.path.control';
  return null;
}

/**
 * The steps a setup job reports in its progress (`step`): the names tools/setup_jobs.py gives
 * its steps, plus its restart step. Each has a text under `setup.job.steps.<id>`; a test in
 * tools/tests keeps this list and the catalogs in step with the server.
 */
export const SETUP_STEP_IDS: readonly string[] = [
  'hardware',
  'find-packs',
  'find-libreoffice',
  'libreoffice',
  'ocr',
  'start-menu-shortcut',
  'benchmark',
  'download',
  'check',
  'import',
  'verify',
  'configs',
  'record',
  'filesystem-root',
  'restart',
];

/** The translation key of a job step's name, or null for a step this page does not know. */
export function stepNameKey(step: string): string | null {
  return SETUP_STEP_IDS.includes(step) ? `setup.job.steps.${step}` : null;
}

/** Translated reasons for the paths the gateway refuses, as `[server reason, key]`. */
const PATH_REASONS: readonly (readonly [RegExp, string])[] = [
  [/^must be a non-empty string$/, 'setup.path.empty'],
  [/^must be at most \d+ characters$/, 'setup.path.tooLong'],
  [/^must not contain control characters$/, 'setup.path.control'],
  [/^must not start or end with white space$/, 'setup.path.whitespace'],
  [/^must be an absolute path$/, 'setup.path.absolute'],
];

/**
 * The gateway's reason for a refused path (English, from `fieldErrors`) in the page language:
 * a known reason has its own text, any other one the generic `setup.path.refused`, so the
 * English wording of a newer gateway never shows next to a Dutch page.
 */
export function pathReason(reason: string): I18nText {
  const known = PATH_REASONS.find(([pattern]) => pattern.test(reason));
  return i18nText(known ? known[1] : 'setup.path.refused');
}

/* ---- the answer language (#431) ------------------------------------------------------- */

/** The answer language polder.example.yaml ships, and the gateway's default without one. */
export const DEFAULT_ANSWER_LANGUAGE: AppLanguage = 'en';

export function isAnswerLanguage(value: unknown): value is AppLanguage {
  return typeof value === 'string' && (APP_LANGUAGES as readonly string[]).includes(value);
}

/**
 * The answer language the finish step proposes, from GET /api/settings and the page language:
 *
 *   - a saved one (`overridden`: an admin, or this wizard before, saved it): that one, so running
 *     the wizard again after an update keeps it;
 *   - settings locked: the one that applies, since the wizard cannot change it;
 *   - another language than DEFAULT_ANSWER_LANGUAGE from polder.yaml or POLDER_LANGUAGE: that one,
 *     because someone chose it;
 *   - otherwise (`en`, as polder.example.yaml ships, cannot be told from "not chosen"): the page
 *     language, which follows the browser.
 */
export function proposedAnswerLanguage(
  settings: AppSettingsResponse,
  pageLang: string,
): AppLanguage {
  const current = settings.settings.language;
  if (settings.locked || settings.overridden.includes('language')) return current;
  if (current !== DEFAULT_ANSWER_LANGUAGE) return current;
  return isAnswerLanguage(pageLang) ? pageLang : current;
}

/**
 * The body of PUT /api/settings that saves `choice` as the platform language (the write of
 * Administration → Settings), or null when it would change nothing: locked settings, or the
 * language that applies already. polder.yaml then stays in charge of an unchanged language.
 */
export function answerLanguageUpdate(
  settings: AppSettingsResponse,
  choice: AppLanguage,
): AppSettingsUpdate | null {
  if (settings.locked || choice === settings.settings.language) return null;
  return { language: choice };
}

/* ---- model packs on this computer ----------------------------------------------------- */

/**
 * Where the search for model packs (the `find-packs` job) stands:
 *
 *   - `idle`: not asked yet;
 *   - `searching`: the job runs; the packs of the last search stay listed meanwhile;
 *   - `done`: it answered; `packs` may be empty;
 *   - `failed`: it did not answer (busy, a failed job, the gateway); "Search again" may help;
 *   - `unsupported`: this Polder cannot search (an older run-all refuses the kind): the page
 *     shows the path field only, without an error.
 */
export type PackSearchState = 'idle' | 'searching' | 'done' | 'failed' | 'unsupported';

export interface PackSearch {
  state: PackSearchState;
  packs: readonly FoundPack[];
}

export const PACK_SEARCH_IDLE: PackSearch = { state: 'idle', packs: [] };

/**
 * How long the page waits for one search before it gives up quietly and cancels it, in ms.
 * run-all ends a search itself after 20 s (`setup_jobs.find_packs.timeout_s`); this is the
 * page's own limit for a run-all that does not.
 */
export const PACK_SEARCH_MAX_MS = 60_000;

/** The packs of a succeeded `find-packs` job (none when it gave no list), else null. */
export function foundPacks(job: SetupJob | null): readonly FoundPack[] | null {
  if (job?.kind !== 'find-packs' || job.state !== 'succeeded') return null;
  const packs = (job.result as Partial<SetupFindPacksResult> | null)?.packs;
  return Array.isArray(packs) ? packs : [];
}

/**
 * What a refused search means, by HTTP status and setup error code: `session` (401/403) as
 * any request; `unsupported` when run-all refuses the kind (400 `invalid`) or the gateway has
 * no such route (404 without a setup code); otherwise `failed`.
 */
export function packSearchFailure(
  status: number,
  code: string | null,
): 'session' | 'unsupported' | 'failed' {
  if (status === 401 || status === 403) return 'session';
  if ((status === 400 && code === 'invalid') || (status === 404 && code === null)) {
    return 'unsupported';
  }
  return 'failed';
}

/** The file name and the folder of a path, with `/` or `\` as the separator. */
export function splitPath(path: string): { name: string; folder: string } {
  const cut = Math.max(path.lastIndexOf('/'), path.lastIndexOf('\\'));
  if (cut < 0) return { name: path, folder: '' };
  let folder = path.slice(0, cut);
  // The root keeps its separator: `/`, `C:\`.
  if (folder === '' || /^[A-Za-z]:$/.test(folder)) folder = path.slice(0, cut + 1);
  return { name: path.slice(cut + 1), folder };
}

/** Bytes in GB (decimal), with one decimal, as the language writes it. */
export function formatGigabytes(bytes: number, lang: string): string {
  const number = new Intl.NumberFormat(lang, {
    maximumFractionDigits: 1,
    minimumFractionDigits: 1,
  }).format(Math.max(0, bytes) / 1e9);
  return `${number} GB`;
}

/** An ISO 8601 moment as the language writes a date and time; the text itself if it does not parse. */
export function formatDateTime(iso: string, lang: string): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  return new Intl.DateTimeFormat(lang, { dateStyle: 'medium', timeStyle: 'short' }).format(date);
}

/* ---- job progress --------------------------------------------------------------------- */

/** Bytes as the language writes them, in decimal units (kB, MB, GB). */
export function formatBytes(bytes: number, lang: string): string {
  const units = ['B', 'kB', 'MB', 'GB', 'TB'];
  let value = Math.max(0, bytes);
  let unit = 0;
  while (value >= 1000 && unit < units.length - 1) {
    value /= 1000;
    unit++;
  }
  const digits = unit === 0 ? 0 : value < 10 ? 1 : 0;
  const number = new Intl.NumberFormat(lang, {
    maximumFractionDigits: digits,
    minimumFractionDigits: digits,
  }).format(value);
  return `${number} ${units[unit]}`;
}

/** Seconds as h:mm:ss, or m:ss below an hour. */
export function formatDuration(seconds: number): string {
  const total = Math.max(0, Math.round(seconds));
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  const ss = String(s).padStart(2, '0');
  return h > 0 ? `${h}:${String(m).padStart(2, '0')}:${ss}` : `${m}:${ss}`;
}

/** Done as a whole percentage, or null when the total is unknown. */
export function percentDone(bytes: number | null, total: number | null): number | null {
  if (bytes === null || total === null || total <= 0) return null;
  return Math.min(100, Math.floor((bytes / total) * 100));
}

/* ---- the followed job, across reloads ------------------------------------------------- */

/** The id of the job the wizard follows, or null; anything that is not a job id is ignored. */
export function readJobId(): string | null {
  try {
    const id = localStorage.getItem(SETUP_JOB_STORAGE_KEY);
    return id !== null && SETUP_JOB_ID_PATTERN.test(id) ? id : null;
  } catch {
    return null;
  }
}

/** Keeps (or with null forgets) the id of the job the wizard follows. */
export function storeJobId(id: string | null): void {
  try {
    if (id === null) localStorage.removeItem(SETUP_JOB_STORAGE_KEY);
    else localStorage.setItem(SETUP_JOB_STORAGE_KEY, id);
  } catch {
    // Storage unavailable: the progress then lasts for this page load only.
  }
}

/* ---- polling -------------------------------------------------------------------------- */

/**
 * What a failed poll means, by HTTP status (a 404 is decided by the caller: sign-in mode or an
 * unknown job):
 *
 *   - `session`: 401 or 403, the admin session ended (or the request is not trusted); stop;
 *   - `refused`: 400, asking again gives the same answer; stop;
 *   - `backoff`: 429 or a 5xx, the gateway throttles or fails; ask again later and later;
 *   - `retry`: anything else (the gateway cannot be reached); ask again at the usual pace.
 */
export type PollFailure = 'session' | 'refused' | 'backoff' | 'retry';

export function pollFailure(status: number): PollFailure {
  if (status === 401 || status === 403) return 'session';
  if (status === 400) return 'refused';
  if (status === 429 || status >= 500) return 'backoff';
  return 'retry';
}

/** What a poll asks for next: `true` the usual interval, `false` stop, `backoff` wait longer. */
export type PollResult = boolean | 'backoff';

/** The timer functions a Poller uses; specs pass fakes. */
export interface PollTimers {
  set(fn: () => void, ms: number): unknown;
  clear(handle: unknown): void;
}

const BROWSER_TIMERS: PollTimers = {
  set: (fn, ms) => setTimeout(fn, ms),
  clear: (handle) => clearTimeout(handle as ReturnType<typeof setTimeout>),
};

/**
 * Runs `task` now and then again `intervalMs` after each run ended, for as long as it answers
 * true. On `backoff` the wait doubles each time, up to `maxBackoffMs`; the next `true` returns
 * to `intervalMs`. A task that throws is tried again at the usual interval.
 *
 * One run at a time: `start()` while a run is under way runs the task again right after it,
 * so its answers arrive in order and an older one never overwrites a newer one. `stop()` ends
 * polling: a run still under way then schedules nothing.
 */
export class Poller {
  private handle: unknown = null;
  private active = false;
  private inFlight = false;
  private rerun = false;
  private delayMs: number;

  constructor(
    private readonly task: () => Promise<PollResult>,
    private readonly intervalMs: number,
    private readonly timers: PollTimers = BROWSER_TIMERS,
    private readonly maxBackoffMs: number = MAX_POLL_BACKOFF_MS,
  ) {
    this.delayMs = intervalMs;
  }

  /** True while it polls (a run under way or the next one scheduled). */
  get running(): boolean {
    return this.active;
  }

  /** The wait before the next run, in ms. */
  get delay(): number {
    return this.delayMs;
  }

  /** Runs the task now (or right after the run under way) and goes on polling. */
  start(): void {
    this.active = true;
    this.cancelTimer();
    if (this.inFlight) {
      this.rerun = true;
      return;
    }
    void this.run();
  }

  stop(): void {
    this.active = false;
    this.rerun = false;
    this.cancelTimer();
  }

  private cancelTimer(): void {
    if (this.handle !== null) {
      this.timers.clear(this.handle);
      this.handle = null;
    }
  }

  private async run(): Promise<void> {
    this.inFlight = true;
    let result: PollResult;
    try {
      result = await this.task();
    } catch {
      result = true;
    } finally {
      this.inFlight = false;
    }
    if (!this.active) return;
    if (this.rerun) {
      this.rerun = false;
      void this.run();
      return;
    }
    if (result === false) {
      this.active = false;
      return;
    }
    this.delayMs =
      result === 'backoff'
        ? Math.min(Math.max(this.delayMs, this.intervalMs) * 2, this.maxBackoffMs)
        : this.intervalMs;
    this.handle = this.timers.set(() => {
      this.handle = null;
      void this.run();
    }, this.delayMs);
  }
}
