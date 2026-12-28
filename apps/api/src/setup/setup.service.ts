/**
 * SetupService: the setup wizard's actions (issue #48), run as jobs under run-all through its
 * control channel (ControlChannelClient), in single-user mode only.
 *
 *   - status(): run-all's `GET /status` (its `mode`, its `setup` and `reload` sections, the
 *     services, and `setup.index_started` when run-all names it), in the gateway's camelCase.
 *     Without a channel, or when it does not answer: `channel.available: false` and nulls,
 *     never an error.
 *   - hardware(): reuses the hardware job of this gateway run while it runs or once it
 *     succeeded; otherwise starts one. Answers the job with its state.
 *   - findPacks(): the same for the `find-packs` job (model packs on this computer), reused
 *     only while it runs, so a new search finds a pack copied meanwhile, and only for
 *     FIND_PACKS_STALE_MS: run-all runs one setup job at a time, so a search that hangs is
 *     cancelled before a new one starts. Its result is checked
 *     entry by entry (toFindPacksResult): an entry the import route would refuse is dropped.
 *     An older run-all does not know the kind and refuses it: 400 `invalid`.
 *   - findLibreOffice(): the same for `find-libreoffice` (the installed LibreOffice programs and
 *     the stored choice, read-only), stale after FIND_LIBREOFFICE_STALE_MS, also reused for
 *     FIND_LIBREOFFICE_REUSE_MS after it succeeded (dropped by setLibreOffice()); its result is
 *     checked field by field (toFindLibreOfficeResult).
 *   - downloadModels(), importPack(), setFolder(), setLibreOffice(), setOcr(), addStartMenuShortcut()
 *     (no arguments, Windows bundle only, #234): start a job (202
 *     `{id, kind, state}`). A `libreoffice` job's result is cut down to what the contract names
 *     (toLibreOfficeResult).
 *   - benchmark(): "Test this computer" (#313); no arguments, so nothing from the request reaches
 *     run-all: it tests the recorded profile. Its result is checked field by field
 *     (toBenchmarkResult).
 *   - job(), cancel(): poll and cancel any job by id. A cancel of a job that already finished
 *     (run-all's 409) answers the job as it is. A job's `error_code` and `error_params` become
 *     `errorCode` and `errorParams`, checked (codeOf, codeParams), so the page can say the
 *     error in its language (#261).
 *   - finish(): `POST /reload`, which run-all answers at once (202); its progress is in
 *     status().reload.
 *   - index(): `POST /index`: 202 started, 200 already running, 409 `not_ready`.
 *
 * Channel errors map to SetupException: not configured or no answer 503 `unavailable`, too
 * slow 504 `timeout`, a refused job 409 `busy` (run-all's text), a refused reload or index 409
 * `not_ready` (run-all's text), refused as invalid 400 `invalid` (run-all's text), unknown job
 * 404 `job_not_found`, anything else (a failed proof, a 5xx) 502 `channel_error` without
 * details. Log lines name the route and the status, never the token, a path, or a channel
 * answer.
 */

import { Inject, Injectable, Logger } from '@nestjs/common';
import type {
  FoundPack,
  LibreOfficeChoice,
  LibreOfficeConfinement,
  LibreOfficeInstallation,
  SetupBenchmarkResult,
  SetupCodeParams,
  SetupFindLibreOfficeResult,
  SetupFindPacksResult,
  SetupFinishResponse,
  SetupFolderRequest,
  SetupFolderState,
  SetupIndexRequest,
  SetupIndexResponse,
  SetupJob,
  SetupJobKind,
  SetupJobProgress,
  SetupJobRef,
  SetupJobResult,
  SetupLibreOfficeRequest,
  SetupLibreOfficeResult,
  SetupOcrRequest,
  SetupOcrResult,
  SetupModelsDownloadRequest,
  SetupModelsImportRequest,
  SetupProgressState,
  SetupReloadState,
  SetupServiceStatus,
  SetupStatus,
} from '@polder-ai/shared-types';

import {
  ControlChannelClient,
  ControlChannelHttpError,
  ControlChannelTimeoutError,
  ControlChannelUnavailableError,
  capped,
  errorText,
  printable,
} from './control-channel.client';
import {
  SETUP_CODE_PARAM_PATTERN,
  SETUP_CODE_PATTERN,
  SETUP_JOB_ID_PATTERN,
  SETUP_JOB_KINDS,
  SETUP_JOB_STATES,
  SETUP_MAX_CODE_PARAMS,
  SETUP_MAX_FOUND_LIBREOFFICE,
  SETUP_MAX_FOUND_PACKS,
  SETUP_MAX_MISSING_MODELS,
  SETUP_PROFILE_ID_PATTERN,
  libreOfficeProgramProblem,
  pathProblem,
} from './setup.dto';
import { type RefusalReason, SetupException } from './setup.errors';

/** DI token: the ControlChannelClient, or null when run-all set no channel. */
export const CONTROL_CHANNEL_CLIENT = Symbol('POLDER_CONTROL_CHANNEL_CLIENT');

const NO_CHANNEL =
  'Setup runs only when Polder was started by run-all (`polder start`); no control channel';

/**
 * A running search older than this (ms since this gateway started it) is cancelled, not reused:
 * it would hold run-all's only job slot. run-all ends a search itself after its step time
 * limit (`setup_jobs.find_packs.timeout_s`, 20 s by default).
 */
export const FIND_PACKS_STALE_MS = 60_000;

/**
 * A search for LibreOffice that still runs this long after this gateway started it is
 * cancelled, not reused: it would hold run-all's only job slot. run-all ends it itself after
 * its step time limit (a version check per installation, about three minutes at most).
 */
export const FIND_LIBREOFFICE_STALE_MS = 240_000;

/**
 * A search that succeeded this long ago (by run-all's `ended_at`) is answered again, so opening
 * the page twice does not run the version checks twice. A change of the setting drops it.
 */
export const FIND_LIBREOFFICE_REUSE_MS = 300_000;

/** A refusal of these routes means "not yet" (`not_ready`), not "another job runs". */
const READINESS_ROUTES: ReadonlySet<string> = new Set(['finish', 'index']);

const PROGRESS_STATES: readonly SetupProgressState[] = [
  'models-missing',
  'configs-missing',
  'ready',
];
const FOLDER_STATES: readonly SetupFolderState[] = ['missing', 'sample', 'set', 'edited'];
const RELOAD_STATES: readonly SetupReloadState['state'][] = [
  'idle',
  'running',
  'succeeded',
  'failed',
];
const HEALTH: readonly SetupServiceStatus['health'][] = ['ok', 'down', '-'];
/** More services than run-all ever supervises: the rest is cut off. */
const MAX_SERVICES = 64;

@Injectable()
export class SetupService {
  private readonly logger = new Logger(SetupService.name);
  /** Per kind, the last job of this gateway run that hardware() or findPacks() started. */
  private readonly reusableJobs = new Map<SetupJobKind, { id: string; startedAt: number }>();

  constructor(
    @Inject(CONTROL_CHANNEL_CLIENT) private readonly channel: ControlChannelClient | null,
  ) {}

  async status(): Promise<SetupStatus> {
    if (this.channel === null) return emptyStatus();
    let body: Record<string, unknown>;
    try {
      body = await this.channel.status();
    } catch (err) {
      this.logger.warn(`setup status: control channel not usable (${errorName(err)})`);
      return emptyStatus();
    }
    return toStatus(body);
  }

  async hardware(): Promise<SetupJob> {
    return this.startOrReuse('hardware', 'hardware', ['running', 'succeeded']);
  }

  /** Lists the model packs on this computer; a search that still runs is answered again. */
  async findPacks(): Promise<SetupJob> {
    return this.startOrReuse('find-packs', 'models/find-packs', ['running'], FIND_PACKS_STALE_MS);
  }

  /**
   * Lists the installed LibreOffice programs and the stored choice; a running search, or one that
   * succeeded within FIND_LIBREOFFICE_REUSE_MS and before the setting last changed, is reused.
   */
  async findLibreOffice(): Promise<SetupJob> {
    return this.startOrReuse(
      'find-libreoffice',
      'libreoffice/find',
      ['running'],
      FIND_LIBREOFFICE_STALE_MS,
      FIND_LIBREOFFICE_REUSE_MS,
    );
  }

  async downloadModels(request: SetupModelsDownloadRequest): Promise<SetupJobRef> {
    const channel = this.requireChannel();
    const ref = toRef(
      await this.guard('models/download', () =>
        channel.startJob('download-models', {
          profile: request.profileId,
          accept_licenses: request.acceptLicenses,
        }),
      ),
    );
    this.logger.log(`setup: model download started (job ${ref.id})`);
    return ref;
  }

  async importPack(request: SetupModelsImportRequest): Promise<SetupJobRef> {
    const channel = this.requireChannel();
    const ref = toRef(
      await this.guard('models/import', () =>
        channel.startJob('import-pack', { profile: request.profileId, path: request.path }),
      ),
    );
    this.logger.log(`setup: model pack import started (job ${ref.id})`);
    return ref;
  }

  async setFolder(request: SetupFolderRequest): Promise<SetupJobRef> {
    const channel = this.requireChannel();
    const ref = toRef(
      await this.guard('folder', () => channel.startJob('filesystem-root', { path: request.path })),
    );
    this.logger.log(`setup: folder change started (job ${ref.id})`);
    return ref;
  }

  async setLibreOffice(request: SetupLibreOfficeRequest): Promise<SetupJobRef> {
    const channel = this.requireChannel();
    const args = request.enabled ? { enabled: true, path: request.path } : { enabled: false };
    const ref = toRef(await this.guard('libreoffice', () => channel.startJob('libreoffice', args)));
    // What a search found is out of date from now on.
    this.reusableJobs.delete('find-libreoffice');
    this.logger.log(`setup: LibreOffice ${request.enabled ? 'on' : 'off'} started (job ${ref.id})`);
    return ref;
  }

  async setOcr(request: SetupOcrRequest): Promise<SetupJobRef> {
    const channel = this.requireChannel();
    const ref = toRef(
      await this.guard('ocr', () => channel.startJob('ocr', { enabled: request.enabled })),
    );
    this.logger.log(`setup: OCR ${request.enabled ? 'on' : 'off'} started (job ${ref.id})`);
    return ref;
  }

  /**
   * Adds Polder to the user's Start menu (#234). The job takes no arguments: run-all runs the
   * launcher's shortcut code for its own installation, so nothing from the request reaches it.
   */
  async addStartMenuShortcut(): Promise<SetupJobRef> {
    const channel = this.requireChannel();
    const ref = toRef(
      await this.guard('start-menu-shortcut', () => channel.startJob('start-menu-shortcut', {})),
    );
    this.logger.log(`setup: Start menu shortcut started (job ${ref.id})`);
    return ref;
  }

  /**
   * "Test this computer" (#313): run-all measures the recorded profile's model, already on disk,
   * and recommends a profile. The job takes no arguments; it never changes the profile.
   */
  async benchmark(): Promise<SetupJobRef> {
    const channel = this.requireChannel();
    const ref = toRef(await this.guard('benchmark', () => channel.startJob('benchmark', {})));
    this.logger.log(`setup: computer test started (job ${ref.id})`);
    return ref;
  }

  async job(id: string): Promise<SetupJob> {
    const channel = this.requireChannel();
    return toJob(await this.guard('jobs', () => channel.getJob(id)));
  }

  /**
   * run-all waits up to 5 s for the job to stop: 200 with the final job, 202 while it still
   * runs, 409 when it had already finished. The answer is always the job as it is now.
   */
  async cancel(id: string): Promise<SetupJob> {
    const channel = this.requireChannel();
    let body: Record<string, unknown>;
    try {
      body = await channel.cancelJob(id);
    } catch (err) {
      if (!(err instanceof ControlChannelHttpError && err.status === 409)) {
        throw this.mapError('jobs/cancel', err);
      }
      body = {}; // already finished: read it below
    }
    return isJobBody(body) ? toJob(body) : this.job(id);
  }

  async finish(): Promise<SetupFinishResponse> {
    const channel = this.requireChannel();
    await this.guard('finish', () => channel.reload());
    this.logger.log('setup finished: run-all reloads');
    return { reload: 'started' };
  }

  async index(request: SetupIndexRequest = {}): Promise<SetupIndexResponse> {
    const channel = this.requireChannel();
    const retryFailed = request.retryFailed === true;
    const answer = await this.guard('index', () => channel.index({ retryFailed }));
    if (answer.status === 202 || answer.status === 200) {
      const index = answer.status === 202 ? 'started' : 'already-running';
      if (!retryFailed) return { index };
      if (answer.body['retry_failed'] !== true) {
        // An older run-all ignores the body and starts a plain run: say so in the log.
        this.logger.warn('setup index: run-all did not retry the failed files (an older run-all)');
        return { index };
      }
      const filesToRetry = filesToRetryOf(answer.body);
      return filesToRetry === null ? { index } : { index, filesToRetry };
    }
    throw this.mapError(
      'index',
      new ControlChannelHttpError(answer.status, errorText(answer.body), answer.body),
    );
  }

  /**
   * The last job of `kind` this gateway run started, while its state is one of `reuse`;
   * otherwise a new one (without arguments). A job that still runs `staleAfterMs` after it was
   * started is cancelled first (a 409, already finished, is fine). With `succeededMaxAgeMs`, a
   * job that succeeded no longer ago than that (by its `ended_at`) is reused too. Answers the job
   * with its state.
   */
  private async startOrReuse(
    kind: SetupJobKind,
    route: string,
    reuse: readonly SetupJob['state'][],
    staleAfterMs = Number.POSITIVE_INFINITY,
    succeededMaxAgeMs = 0,
  ): Promise<SetupJob> {
    const channel = this.requireChannel();
    const last = this.reusableJobs.get(kind);
    if (last !== undefined) {
      const { id } = last;
      const current = await this.guard(route, () => channel.getJob(id)).catch((err) => {
        // run-all forgot it (restarted): start a new one.
        if (err instanceof SetupException && err.body.code === 'job_not_found') return null;
        throw err;
      });
      if (current !== null) {
        const job = toJob(current);
        const stale = job.state === 'running' && Date.now() - last.startedAt >= staleAfterMs;
        if (!stale && reuse.includes(job.state)) return job;
        if (job.state === 'succeeded' && endedWithin(job, succeededMaxAgeMs)) return job;
        if (stale) {
          this.logger.warn(`setup ${route}: job ${id} still runs; cancelling it`);
          await channel.cancelJob(id).catch((err: unknown) => {
            if (!(err instanceof ControlChannelHttpError && err.status === 409)) {
              throw this.mapError(route, err);
            }
          });
        }
      }
    }
    const started = toRef(await this.guard(route, () => channel.startJob(kind, {})));
    this.reusableJobs.set(kind, { id: started.id, startedAt: Date.now() });
    return toJob(await this.guard(route, () => channel.getJob(started.id)));
  }

  private requireChannel(): ControlChannelClient {
    if (this.channel === null) throw SetupException.unavailable(NO_CHANNEL);
    return this.channel;
  }

  /** Runs one channel call and maps its errors. */
  private async guard<T>(route: string, call: () => Promise<T>): Promise<T> {
    try {
      return await call();
    } catch (err) {
      throw this.mapError(route, err);
    }
  }

  private mapError(route: string, err: unknown): Error {
    if (err instanceof SetupException) return err;
    if (err instanceof ControlChannelHttpError) {
      this.logger.warn(`setup ${route}: run-all answered HTTP ${err.status}`);
      switch (err.status) {
        case 400:
          return SetupException.refused(err.channelMessage, refusalReason(err.channelBody));
        case 404:
          return SetupException.jobNotFound();
        case 409:
          return READINESS_ROUTES.has(route)
            ? SetupException.notReady(err.channelMessage)
            : SetupException.busy(err.channelMessage);
        default:
          return SetupException.channelError();
      }
    }
    this.logger.warn(`setup ${route}: control channel not usable (${errorName(err)})`);
    if (err instanceof ControlChannelTimeoutError) return SetupException.timeout();
    if (err instanceof ControlChannelUnavailableError) {
      return SetupException.unavailable('run-all did not answer on its control channel');
    }
    return SetupException.channelError();
  }
}

/** True when `job` ended no more than `maxAgeMs` ago; false without a readable end time. */
function endedWithin(job: SetupJob, maxAgeMs: number): boolean {
  if (maxAgeMs <= 0 || job.endedAt === null) return false;
  const ended = Date.parse(job.endedAt);
  if (Number.isNaN(ended)) return false;
  const age = Date.now() - ended;
  return age >= 0 && age <= maxAgeMs;
}

/** The files a retrying run parses again: the sum over the agents' `results`, null if none said. */
function filesToRetryOf(body: Record<string, unknown>): number | null {
  const results = body['results'];
  if (!Array.isArray(results)) return null;
  let total: number | null = null;
  for (const result of results) {
    if (!isRecord(result)) continue;
    const count = result['files_to_retry'];
    if (typeof count === 'number' && Number.isSafeInteger(count) && count >= 0) {
      total = (total ?? 0) + count;
    }
  }
  return total;
}

function errorName(err: unknown): string {
  return err instanceof Error ? err.name : typeof err;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

/** A printable string of at most `max` characters, else null. */
function text(value: unknown, max = 1024): string | null {
  if (typeof value !== 'string') return null;
  return value.replace(/[\u0000-\u001f\u007f]+/g, ' ').slice(0, max);
}

/** Model names as run-all lists them: printable, at most SETUP_MAX_MISSING_MODELS of them. */
function missingModels(value: unknown): string[] {
  if (!Array.isArray(value)) return [];
  return value
    .map((name) => capped(printable(typeof name === 'string' ? name : '').trim(), 128))
    .filter((name) => name.length > 0)
    .slice(0, SETUP_MAX_MISSING_MODELS);
}

function oneOf<T extends string>(value: unknown, allowed: readonly T[]): T | null {
  return (allowed as readonly unknown[]).includes(value) ? (value as T) : null;
}

function emptyStatus(): SetupStatus {
  return {
    channel: { available: false, mode: null },
    state: null,
    profile: { recorded: false, id: null },
    models: { verified: null },
    configs: { present: null },
    folder: { state: null, path: null },
    reload: null,
    services: [],
  };
}

/** run-all's `GET /status` as SetupStatus; unknown values become null (`unknown` for state). */
function toStatus(body: Record<string, unknown>): SetupStatus {
  const status = emptyStatus();
  status.channel = { available: true, mode: oneOf(body['mode'], ['setup', 'running']) };
  const setup = body['setup'];
  if (isRecord(setup)) {
    status.state =
      setup['state'] === undefined ? null : (oneOf(setup['state'], PROGRESS_STATES) ?? 'unknown');
    const profile = text(setup['profile'], 64);
    status.profile = { recorded: Boolean(profile), id: profile || null };
    const models = setup['models'];
    status.models = {
      verified: models === 'verified' ? true : models === 'missing' ? false : null,
    };
    // The recorded profile's models that are not on disk (#422); an older run-all does not say.
    const missing = missingModels(setup['missing_models']);
    if (status.models.verified === false && missing.length > 0) status.models.missing = missing;
    status.configs = { present: typeof setup['configs'] === 'boolean' ? setup['configs'] : null };
    const root = setup['filesystem_root'];
    if (isRecord(root)) {
      status.folder = { state: oneOf(root['state'], FOLDER_STATES), path: text(root['path']) };
      // True when POLDER_FILESYSTEM_ROOT picks the folder; an older run-all does not say.
      if (root['from_env'] === true) status.folder.fromEnv = true;
    }
    const problem = text(setup['problem'], 300);
    if (problem) status.problem = problem;
    // Whether an index run ever started; an older run-all does not say, and then neither do we.
    if (typeof setup['index_started'] === 'boolean') status.indexStarted = setup['index_started'];
    if (typeof setup['start_menu_shortcut'] === 'boolean') {
      status.startMenuShortcut = setup['start_menu_shortcut'];
    }
  }
  const reload = body['reload'];
  if (isRecord(reload)) {
    const state = oneOf(reload['state'], RELOAD_STATES);
    if (state !== null) {
      status.reload = {
        state,
        profile: text(reload['profile'], 64),
        error: text(reload['error'], 300),
        startedAt: text(reload['started_at'], 64),
        endedAt: text(reload['ended_at'], 64),
      };
    }
  }
  const services = body['services'];
  if (Array.isArray(services)) {
    status.services = services
      .filter(isRecord)
      .slice(0, MAX_SERVICES)
      .flatMap((service): SetupServiceStatus[] => {
        const name = text(service['name'], 64);
        if (!name) return [];
        return [
          {
            name,
            state: text(service['state'], 32) ?? 'unknown',
            health: oneOf(service['health'], HEALTH) ?? '-',
          },
        ];
      });
  }
  return status;
}

function isJobBody(body: Record<string, unknown>): boolean {
  return (
    typeof body['id'] === 'string' &&
    typeof body['kind'] === 'string' &&
    typeof body['state'] === 'string'
  );
}

/** `{id, kind, state}` of a channel answer; anything else is a channel error. */
function toRef(body: Record<string, unknown>): SetupJobRef {
  const { id, kind, state } = body;
  if (
    typeof id !== 'string' ||
    !SETUP_JOB_ID_PATTERN.test(id) ||
    !(SETUP_JOB_KINDS as readonly unknown[]).includes(kind) ||
    !(SETUP_JOB_STATES as readonly unknown[]).includes(state)
  ) {
    throw SetupException.channelError();
  }
  return { id, kind: kind as SetupJobKind, state: state as SetupJob['state'] };
}

/** Longest string value that goes with a code (a path the administrator typed, at most). */
const MAX_CODE_PARAM_TEXT = 1024;

/** A code that names a text for the page language (SETUP_CODE_PATTERN), else null. */
export function codeOf(value: unknown): string | null {
  return typeof value === 'string' && SETUP_CODE_PATTERN.test(value) ? value : null;
}

/**
 * The values that go with a code: at most SETUP_MAX_CODE_PARAMS, named as
 * SETUP_CODE_PARAM_PATTERN, each a printable string (capped), a finite number, a boolean or
 * null. Anything else is dropped, never guessed.
 */
export function codeParams(value: unknown): SetupCodeParams {
  const out: SetupCodeParams = {};
  if (!isRecord(value)) return out;
  let count = 0;
  for (const [name, raw] of Object.entries(value)) {
    if (count >= SETUP_MAX_CODE_PARAMS) break;
    if (!SETUP_CODE_PARAM_PATTERN.test(name)) continue;
    if (typeof raw === 'string') out[name] = capped(printable(raw), MAX_CODE_PARAM_TEXT);
    else if (typeof raw === 'number' && Number.isFinite(raw)) out[name] = raw;
    else if (typeof raw === 'boolean' || raw === null) out[name] = raw;
    else continue;
    count++;
  }
  return out;
}

/**
 * Why run-all refused a request as a code with its values (#261), when its 400 carries one of
 * the agreed shape; null otherwise (an older run-all, or a refusal without a code).
 */
function refusalReason(body: Record<string, unknown>): RefusalReason | null {
  const code = codeOf(body['code']);
  return code === null ? null : { code, params: codeParams(body['params']) };
}

/** A channel job (snake_case) as the gateway's SetupJob (camelCase). */
function toJob(body: Record<string, unknown>): SetupJob {
  const ref = toRef(body);
  const progress = body['progress'];
  const result = body['result'];
  let mapped: SetupJobResult | null = null;
  if (isRecord(result)) {
    // Passed on as run-all gives it (snake_case), typed by the contract; a list of paths the
    // wizard offers to import is checked entry by entry.
    if (ref.kind === 'find-packs') mapped = toFindPacksResult(result);
    else if (ref.kind === 'find-libreoffice') mapped = toFindLibreOfficeResult(result);
    else if (ref.kind === 'libreoffice') mapped = toLibreOfficeResult(result);
    else if (ref.kind === 'ocr') mapped = toOcrResult(result);
    else if (ref.kind === 'benchmark') mapped = toBenchmarkResult(result);
    else mapped = result as unknown as SetupJobResult;
  }
  const job: SetupJob = {
    ...ref,
    // Passed on as run-all gives them (snake_case), typed by the contract.
    progress: isRecord(progress) ? (progress as unknown as SetupJobProgress) : null,
    result: mapped,
    error: typeof body['error'] === 'string' ? body['error'] : null,
    startedAt: typeof body['started_at'] === 'string' ? body['started_at'] : null,
    endedAt: typeof body['ended_at'] === 'string' ? body['ended_at'] : null,
  };
  // The error as a code for the page language (#261); only next to an error, and only a code of
  // the agreed shape. An older run-all sends none.
  const errorCode = codeOf(body['error_code']);
  if (job.error !== null && errorCode !== null) {
    job.errorCode = errorCode;
    job.errorParams = codeParams(body['error_params']);
  }
  return job;
}

/** Longest `modified` text taken from run-all (an ISO 8601 date with time and zone). */
const MAX_DATE_LENGTH = 64;

/**
 * The `find-packs` result: at most SETUP_MAX_FOUND_PACKS entries, in run-all's order (newest
 * first). An entry is dropped unless its path is one the import route takes (pathProblem) and
 * holds no unprintable character, its size is a whole number of bytes, and its date parses.
 * A profile that is no profile id becomes null.
 */
export function toFindPacksResult(result: Record<string, unknown>): SetupFindPacksResult {
  const raw = result['packs'];
  const packs: FoundPack[] = [];
  if (!Array.isArray(raw)) return { packs };
  for (const entry of raw) {
    if (packs.length >= SETUP_MAX_FOUND_PACKS) break;
    const pack = toFoundPack(entry);
    if (pack !== null) packs.push(pack);
  }
  return { packs };
}

function toFoundPack(entry: unknown): FoundPack | null {
  if (!isRecord(entry)) return null;
  const { path, size, modified, profile } = entry;
  // A path is not repaired: a changed path would name another file.
  if (pathProblem(path) !== null || printable(path as string) !== path) return null;
  if (typeof size !== 'number' || !Number.isSafeInteger(size) || size < 0) return null;
  if (typeof modified !== 'string') return null;
  const date = capped(printable(modified), MAX_DATE_LENGTH).trim();
  if (!date || Number.isNaN(Date.parse(date))) return null;
  return {
    path: path as string,
    size,
    modified: date,
    profile: typeof profile === 'string' && SETUP_PROFILE_ID_PATTERN.test(profile) ? profile : null,
  };
}

/** Longest `version` or `error` text taken from run-all for a LibreOffice program. */
const MAX_LIBREOFFICE_TEXT = 300;

/** A version string such as `24.8.2.1`: digits and dots only, so it is safe as plain text. */
function versionText(value: unknown): string | null {
  return typeof value === 'string' && /^\d+(?:\.\d+){1,3}$/.test(value) ? value : null;
}

/** How a network block may be named (`sandbox-exec`, `bwrap`, `none`): short, lower case. */
const CONFINEMENT_METHOD = /^[a-z][a-z0-9-]{0,31}$/;

/**
 * Whether LibreOffice can run without network (ADR 0022), as run-all reports it, else
 * undefined (an older run-all). Anything but a boolean `enforced` is no answer; a block that is
 * not enforced always carries a reason.
 */
function toConfinement(value: unknown): LibreOfficeConfinement | undefined {
  if (!isRecord(value) || typeof value['enforced'] !== 'boolean') return undefined;
  const raw = value['method'];
  const method = typeof raw === 'string' && CONFINEMENT_METHOD.test(raw) ? raw : 'unknown';
  if (value['enforced']) return { enforced: true, method };
  const problem = capped(printable(String(value['problem'] ?? '')), MAX_LIBREOFFICE_TEXT).trim();
  const block: LibreOfficeConfinement = {
    enforced: false,
    method,
    problem: problem || 'the network block did not work',
  };
  const code = codeOf(value['problem_code']);
  if (problem && code !== null) block.problem_code = code;
  return block;
}

/** A LibreOffice choice as the job stores it, else null. */
function toChoice(value: unknown): LibreOfficeChoice | null {
  if (!isRecord(value) || typeof value['enabled'] !== 'boolean') return null;
  const enabled = value['enabled'];
  const path = value['path'];
  if (enabled) {
    // A switched-on choice names a program the install route would take; anything else is no choice.
    if (typeof path !== 'string' || libreOfficeProgramProblem(path) !== null) return null;
    if (printable(path) !== path) return null;
    return { enabled, path, version: versionText(value['version']) ?? '' };
  }
  return { enabled, path: '', version: '' };
}

/**
 * The `find-libreoffice` result: at most SETUP_MAX_FOUND_LIBREOFFICE installations, in
 * run-all's order (best first), each with a path the `libreoffice` route takes and a version
 * that reads as one or a short error text; the stored choice; and `problem` when run-all
 * could not read it (`currentUnreadable` when it is switched on but names no usable program). An entry that breaks the rules is dropped.
 */
export function toFindLibreOfficeResult(
  result: Record<string, unknown>,
): SetupFindLibreOfficeResult {
  const installations: LibreOfficeInstallation[] = [];
  const raw = result['installations'];
  if (Array.isArray(raw)) {
    for (const entry of raw) {
      if (installations.length >= SETUP_MAX_FOUND_LIBREOFFICE) break;
      if (!isRecord(entry)) continue;
      const path = entry['path'];
      // A path is not repaired: a changed path would name another program.
      if (libreOfficeProgramProblem(path) !== null || printable(path as string) !== path) continue;
      const version = versionText(entry['version']);
      const error = capped(printable(String(entry['error'] ?? '')), MAX_LIBREOFFICE_TEXT).trim();
      const installation: LibreOfficeInstallation = {
        path: path as string,
        version,
        // A program without a version that gave no reason still cannot be used.
        error: version !== null ? null : error || 'LibreOffice did not report a version',
      };
      // The reason as a code for the page language (#261), only next to the reason it names.
      const code = codeOf(entry['error_code']);
      if (version === null && error && code !== null) {
        installation.error_code = code;
        installation.error_params = codeParams(entry['error_params']);
      }
      installations.push(installation);
    }
  }
  const rawCurrent = result['current'];
  const found: SetupFindLibreOfficeResult = {
    installations,
    current: toChoice(rawCurrent),
  };
  // A switched-on choice that fails the checks is not "off": say the setting cannot be read.
  if (found.current === null && isRecord(rawCurrent) && rawCurrent['enabled'] === true) {
    found.currentUnreadable = true;
  }
  const problem = result['problem'];
  if (typeof problem === 'string' && problem.trim()) {
    found.problem = capped(printable(problem), MAX_LIBREOFFICE_TEXT).trim();
    // The reason as a code for the page language (#261), only next to the problem it names.
    const code = codeOf(result['problem_code']);
    if (code !== null) {
      found.problem_code = code;
      found.problem_params = codeParams(result['problem_params']);
    }
  }
  const confinement = toConfinement(result['confinement']);
  if (confinement !== undefined) found.confinement = confinement;
  return found;
}

/**
 * The `libreoffice` result: the stored choice and the services run-all restarted; run-all's
 * own `config` path and schema number are left out. A result that is no choice is dropped
 * (null), never guessed.
 */
export function toLibreOfficeResult(
  result: Record<string, unknown>,
): SetupLibreOfficeResult | null {
  const choice = toChoice(result);
  if (choice === null) return null;
  return { ...choice, ...toRestarted(result) };
}

/** The `ocr` result: the stored switch and the restarted services; null when it is no switch. */
export function toOcrResult(result: Record<string, unknown>): SetupOcrResult | null {
  const enabled = result['enabled'];
  return typeof enabled === 'boolean' ? { enabled, ...toRestarted(result) } : null;
}

/** The names of the services run-all restarted; nothing from a run-all that does not say. */
function toRestarted(result: Record<string, unknown>): { restarted?: string[] } {
  const restarted = result['restarted'];
  if (!Array.isArray(restarted)) return {};
  return {
    restarted: restarted
      .filter((name): name is string => typeof name === 'string')
      .slice(0, 16)
      .map((name) => capped(printable(name), 64)),
  };
}

/** A finite number from 0 to `max`, else null. */
function boundedNumber(value: unknown, max: number): number | null {
  return typeof value === 'number' && Number.isFinite(value) && value >= 0 && value <= max
    ? value
    : null;
}

/**
 * The `benchmark` result (#313): the numbers, the verdict and the profile ids, each checked; the
 * state file's path and the thresholds are left out. A result that does not hold up is dropped
 * (null), never guessed.
 */
export function toBenchmarkResult(result: Record<string, unknown>): SetupBenchmarkResult | null {
  const { profile, model, source, speed, verdict } = result;
  const recommended = result['recommended_profile'];
  const numbers = {
    prompt_tokens: boundedNumber(result['prompt_tokens'], 1_000_000),
    prompt_tok_s: boundedNumber(result['prompt_tok_s'], 1_000_000),
    generation_tok_s: boundedNumber(result['generation_tok_s'], 1_000_000),
    ttft_s: boundedNumber(result['ttft_s'], 86_400),
  };
  if (
    typeof profile !== 'string' ||
    !SETUP_PROFILE_ID_PATTERN.test(profile) ||
    typeof recommended !== 'string' ||
    !SETUP_PROFILE_ID_PATTERN.test(recommended) ||
    typeof model !== 'string' ||
    (source !== 'running' && source !== 'started') ||
    (speed !== 'slow' && speed !== 'ok' && speed !== 'fast') ||
    (verdict !== 'keep' && verdict !== 'smaller' && verdict !== 'larger') ||
    Object.values(numbers).some((n) => n === null)
  ) {
    return null;
  }
  return {
    profile,
    model: capped(printable(model), 128),
    source,
    prompt_tokens: numbers.prompt_tokens as number,
    prompt_tok_s: numbers.prompt_tok_s as number,
    generation_tok_s: numbers.generation_tok_s as number,
    ttft_s: numbers.ttft_s as number,
    speed,
    verdict,
    recommended_profile: recommended,
  };
}
