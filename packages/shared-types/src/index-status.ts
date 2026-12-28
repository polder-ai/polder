/**
 * Index status contract (issue #225): how far the filesystem agent's indexing run is, and which
 * folders the shared index covers. The gateway serves it at `GET /api/index/status` (admins only)
 * from the `index` block of the filesystem agent's loopback `GET /status`, translated to
 * camelCase.
 *
 * `IndexStatus` carries the fields the upload and incognito work (#249, #251) builds on: the
 * phase, files done of total, failed files, the roots, and the last run. Whether the agent
 * answered at all lives in the wrapper, `IndexStatusResponse`, so `IndexStatus` stays reusable.
 *
 * Types only: index.ts re-exports this file with `export type *` (see setup.ts for why).
 */

/**
 * The step a running index run is in. `embed` covers building the search index after
 * classification; it has no file counters.
 */
export type IndexPhase = 'scan' | 'parse' | 'classify' | 'embed';

/**
 * Where a run stands. `interrupted`: the run's process ended without recording an outcome
 * (killed, crashed, or the computer stopped).
 */
export type IndexRunState = 'running' | 'finished' | 'failed' | 'interrupted';

/** One folder the shared index covers: the configured root key and its full path. */
export interface IndexRoot {
  key: string;
  path: string;
}

/** The current run, or the last one when none is running. */
export interface IndexRun {
  id: string;
  state: IndexRunState;
  /** ISO 8601. */
  startedAt: string;
  /** ISO 8601; null while running. */
  endedAt: string | null;
  /** Why the run failed or was interrupted; null otherwise. Plain text, at most 500 characters. */
  error: string | null;
  filesFailed: number;
  /**
   * Files this run could not classify, which the next run classifies (issue #401). Absent while
   * the run is going, for a run of an earlier release, and from an older agent or gateway.
   * `IndexStatus.filesUnclassified` is the count of now.
   */
  filesUnclassified?: number;
}

/**
 * Whether reading scans (OCR) is switched on (issue #472). `off`: the administrator's switch can
 * turn it on. `config_off`: the agent's own configuration says `parsers.ocr.enabled: false`,
 * which the switch does not overrule.
 */
export type IndexOcrSwitch = 'on' | 'off' | 'config_off';

export interface IndexStatus {
  /** The current phase; null unless a run is running. */
  phase: IndexPhase | null;
  /** Files handled in the current phase; null when the phase has no file counters. */
  filesDone: number | null;
  /** Files the current phase will handle; null when unknown or not applicable. */
  filesTotal: number | null;
  /** Failed files of the current run, else of the last run; 0 when there is no run. */
  failed: number;
  roots: IndexRoot[];
  /** The current run, else the last one; null when the index was never built. */
  lastRun: IndexRun | null;
  /**
   * Full path of the folder administrators' uploads go to (ADR 0020): `uploads.subfolder` of the
   * first root, in the agent's configuration order. Null when the agent cannot write there; absent
   * from an agent or gateway that predates uploads. Like `roots`, served to admins only: an
   * explicit, admin-only exception to ADR 0017's rule that no local path reaches the web app.
   */
  uploadsFolder?: string | null;
  /**
   * Files whose last parse failed, which "retry failed files" (`POST /api/setup/index` with
   * `retryFailed: true`, issue #402) parses again. Absent from an agent or gateway that predates
   * it; 0 when none failed.
   */
  filesToRetry?: number;
  /**
   * Files with text that wait for the classifier (issue #401): it could not be reached or failed
   * on them, or a run ended between their parse and their classification. The next run classifies
   * them. Absent from an agent or gateway that predates it; 0 when none wait.
   */
  filesUnclassified?: number;
  /**
   * Whether the agent can read scans now: OCR is switched on and its program runs (issue #486).
   * Absent from an agent or gateway that predates it.
   */
  ocrAvailable?: boolean;
  /** `on` while `ocrAvailable` is false: no usable OCR program was found. Absent as above. */
  ocrSwitch?: IndexOcrSwitch;
}

/**
 * The gateway's answer. `agent`: `ok` when the agent answered with a valid index block,
 * `unavailable` when it could not be reached, `error` when it answered with something else.
 * `status` is null unless `agent` is `ok`.
 */
export interface IndexStatusResponse {
  agent: 'ok' | 'unavailable' | 'error';
  status: IndexStatus | null;
}
