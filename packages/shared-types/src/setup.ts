/**
 * Setup wizard contract (issue #48): the gateway's `/api/setup/*` routes, which run setup
 * actions as jobs under run-all through its loopback control channel (ADR 0015). Single-user
 * mode only; every route is admin only (ADR 0011).
 *
 * Two kinds of shapes live here:
 *
 *   - What Python emits and the gateway passes on unchanged, in Python's snake_case:
 *     `HardwareReport` (`polder_sdk.hardware`, ADR 0010), `ProfileRecommendation`
 *     (`python -m polder_sdk.profile select --json`), `SetupJobProgress` (run-all's job
 *     progress, with the fields of `tools/download-models.py --progress json`) and the job
 *     results.
 *   - The gateway's own API, in camelCase: `SetupStatus`, `SetupJob`, the request bodies and
 *     `SetupErrorBody`.
 *
 * Network use (ADR 0008): a model download starts only on an explicit request that carries
 * `confirmNetwork: true`.
 *
 * Types only: index.ts re-exports this file with `export type *`, which Node's type stripping
 * erases, because the gateway loads this package's sources at runtime and a value re-export of
 * a sibling `.ts` file does not resolve there. The runtime values of this contract (the job
 * kinds and states, the error codes, the id and license patterns, the length limits) live in
 * index.ts, which the gateway's validation (apps/api/src/setup/setup.dto.ts) and the web app's
 * setup wizard both import.
 */

/* ---- hardware report (polder_sdk.hardware, schema_version 1) ------- */

/** How `unified_memory` is known: Vulkan's `uma` flag or Apple Silicon, or inferred on Windows. */
export type UnifiedMemorySource = 'reported' | 'inferred';

/** CPU name, core counts, and the SIMD features llama.cpp builds care about. */
export interface HardwareCpu {
  name: string;
  logical_cores: number | null;
  physical_cores: number | null;
  avx2: boolean | null;
  avx512f: boolean | null;
  neon: boolean | null;
}

/** System memory in bytes: what the OS can use, and the physical amount where cheaply known. */
export interface HardwareMemory {
  visible_bytes: number | null;
  installed_bytes: number | null;
}

/** One GPU as a system probe sees it. Unknown values are null. */
export interface HardwareGpu {
  /** The probe that found it (`dxgi`, `system_profiler`, `drm`, `nvidia-smi`). */
  source: string;
  name: string | null;
  /** `amd`, `nvidia`, `intel`, `apple`, `microsoft`, `qualcomm` or `unknown`. */
  vendor: string;
  vendor_id: string | null;
  device_id: string | null;
  dedicated_memory_bytes: number | null;
  shared_memory_bytes: number | null;
  unified_memory: boolean | null;
  unified_memory_source: UnifiedMemorySource | null;
  driver: string | null;
  pci_slot: string | null;
  cores: number | null;
}

/** One device from `llama-server --list-devices`. */
export interface HardwareLlamaDevice {
  id: string;
  backend: string;
  name: string;
  total_bytes: number | null;
  free_bytes: number | null;
  unified_memory: boolean | null;
  unified_memory_source: UnifiedMemorySource | null;
}

/** Stage 2 of the detection: the devices an installed llama.cpp can use. */
export interface HardwareLlamaProbe {
  server_path: string;
  returncode: number | null;
  devices: HardwareLlamaDevice[];
  errors: string[];
}

/**
 * What the hardware probes found (ADR 0010), as `HardwareReport.to_dict()` emits it. `os` and
 * `arch` use the names of tools/llama.yaml (`windows`, `macos`, `linux`; `x86_64`, `arm64`);
 * `platform` those of a profile's `match.platform` (`Windows`, `Darwin`, `Linux`). A probe
 * that failed adds a line to `errors`.
 */
export interface HardwareReport {
  os: string;
  platform: string;
  os_version: string;
  arch: string;
  python_arch: string;
  translated: boolean;
  cpu: HardwareCpu;
  memory: HardwareMemory;
  gpus: HardwareGpu[];
  llama: HardwareLlamaProbe | null;
  errors: string[];
  schema_version: number;
}

/* ---- codes for texts in the page language (#261, #391) ------------- */

/**
 * The values that go with a code: at most SETUP_MAX_CODE_PARAMS, each named as
 * SETUP_CODE_PARAM_PATTERN. A string can be a path the administrator typed; a page shows it as
 * plain text.
 */
export type SetupCodeParams = Record<string, string | number | boolean | null>;

/**
 * A warning with its code (SETUP_CODE_PATTERN), so a page can say it in its own language;
 * `text` is the English warning, which a page shows for a code it does not know.
 */
export interface SetupWarningDetail {
  code: string;
  params: SetupCodeParams;
  text: string;
}

/* ---- profile recommendation (polder_sdk.profile select --json) ----- */

/**
 * A profile whose match rules all hold, with how specific it is. The hardware job also lists the
 * smaller serving profiles that can run on this computer (every rule holds except the memory
 * maximum) after these, with `recommended: false`; `profile select --json` never sets it.
 */
export interface ProfileCandidate {
  profile_id: string;
  score: number;
  matched: string[];
  /** `false` for a profile that can run here but is not recommended for this computer. */
  recommended?: boolean;
}

/**
 * The values of the recommendation sentence (`reason_params`, #391). `gpu` says which graphics
 * phrase applies: `none` (no graphics processor Polder can use), `unified` (shares the
 * computer's memory), `dedicated` (with `gpu_memory_gb` of its own) or `other`. `because` is the
 * profile's own English ending of the sentence; `role` is set for `no_match`.
 */
export interface ProfileReasonParams {
  memory_gb: number | null;
  gpu: 'none' | 'unified' | 'dedicated' | 'other';
  gpu_name: string | null;
  gpu_memory_gb: number | null;
  profile?: string;
  because?: string;
  role?: string | null;
}

/** One field of a hardware change (`hardware_changed` warning): `gpus` holds a list of names. */
export interface ProfileHardwareChange {
  field: 'os' | 'arch' | 'cpu' | 'memory_gb' | 'gpus';
  before: string | number | string[] | null;
  after: string | number | string[] | null;
}

/**
 * A selection warning with its code (`polder_sdk.profile.SELECTION_WARNING_CODES`) and values;
 * `params.changes` of `hardware_changed` is a list of ProfileHardwareChange.
 */
export interface ProfileWarningDetail {
  code: string;
  params: Record<string, string | number | boolean | null | ProfileHardwareChange[]>;
  text: string;
}

/**
 * The outcome of profile selection (`Selection.to_dict()` plus `state_file`). `profile_id` is
 * the recommendation of the match rules; `profile_to_use` is what automatic selection applies
 * now (null when the user must choose: `needs_confirmation`).
 */
export interface ProfileRecommendation {
  profile_id: string | null;
  /** A sentence that explains the choice in terms of memory and graphics hardware, in English. */
  reason: string;
  /**
   * `reason` as a code (`recommended` or `no_match`) with its values, for a page in another
   * language (#391). Absent from an older SDK: a page then shows `reason`.
   */
  reason_code?: string;
  reason_params?: ProfileReasonParams;
  /** `warnings` with their codes, in the same order; absent from an older SDK. */
  warning_details?: ProfileWarningDetail[];
  /**
   * `notices` with their codes (`polder_sdk.profile.SELECTION_NOTICE_CODES`), in the same order,
   * for a page in another language; absent from an older SDK, which sends `notices` only.
   */
  notice_details?: ProfileWarningDetail[];
  candidates: ProfileCandidate[];
  warnings: string[];
  needs_confirmation: boolean;
  current_profile_id: string | null;
  fingerprint: string;
  hardware_changes: string[];
  ties: string[];
  fallback: boolean;
  hardware_changed: boolean;
  notices: string[];
  profile_to_use: string | null;
  /** Where the choice is recorded (`state.json`). */
  state_file: string;
}

/** What one profile downloads, from the `size` fields in `tools/models.yaml`. */
export interface ProfileDownload {
  /** The profile's GGUF files, in bytes (Hugging Face snapshots are not counted). */
  download_bytes: number;
  /** The free space the wizard asks for: the download plus headroom. */
  disk_bytes: number;
}

/** `result` of a succeeded `hardware` job: the recommendation and the report it is based on. */
export interface SetupHardwareResult extends ProfileRecommendation {
  hardware: HardwareReport;
  /** Per profile the wizard offers; absent when `tools/models.yaml` gives no estimate. */
  downloads?: Record<string, ProfileDownload>;
  /** The connection speed the rough download time is stated for, in Mbit/s. */
  download_mbit_s?: number;
}

/** `result` of a succeeded `download-models` or `import-pack` job. */
export interface SetupModelsResult {
  profile: string;
  /** The profile was recorded in `state.json`. */
  recorded: boolean;
}

/** `result` of a succeeded `filesystem-root` job. */
export interface SetupFolderResult {
  /** The filesystem agent's config file that was written. */
  config: string;
  /** The folder it now indexes. */
  root: string;
  /** In English. */
  warnings?: string[];
  /** `warnings` with their codes (`folder_on_share`, `folder_leads_to_share`); absent before. */
  warning_details?: SetupWarningDetail[];
  /**
   * The services run-all restarted so they read the new folder (the filesystem agent); empty
   * when none ran (setup mode). Absent from an older run-all, which restarts nothing.
   */
  restarted?: string[];
}

/**
 * One model pack (`polder-models-*.zip`) the `find-packs` job found in the folders run-all
 * searches (its setup-jobs config; by default the install folder and its parent, Downloads,
 * and Desktop). Only regular files: a pack on a UNC share (Windows) is skipped, while a
 * network volume mounted on macOS or Linux counts as local.
 */
export interface FoundPack {
  /** Absolute path on the computer Polder runs on. */
  path: string;
  /** Size in bytes. */
  size: number;
  /** Last modification, ISO 8601. */
  modified: string;
  /** The profile id in the file name, or null when the name carries none. */
  profile: string | null;
}

/**
 * `result` of a succeeded `find-packs` job: newest first, at most SETUP_MAX_FOUND_PACKS. The
 * gateway drops entries it cannot use (a path that is not absolute, a size that is not a
 * number, a date that does not parse).
 */
export interface SetupFindPacksResult {
  packs: FoundPack[];
}

/**
 * One LibreOffice program the `find-libreoffice` job found in the standard places of the
 * operating system (ADR 0021). `version` is what `soffice --version` answered (read once, in a
 * throwaway profile); null when the program did not pass the checks, and then `error` says why.
 */
export interface LibreOfficeInstallation {
  /** Absolute path of the program on the computer Polder runs on. */
  path: string;
  version: string | null;
  /** Why this program cannot be used, in English; null when it can. */
  error: string | null;
  /** `error` as a code (SETUP_CODE_PATTERN) with its values; absent when it has none. */
  error_code?: string;
  error_params?: SetupCodeParams;
}

/** The stored choice (`libreoffice.json` next to the filesystem agent's config). */
export interface LibreOfficeChoice {
  enabled: boolean;
  /** The validated program; empty while `enabled` is false. */
  path: string;
  /** Its version when it was switched on; empty while `enabled` is false. */
  version: string;
}

/**
 * Whether the computer Polder runs on can start LibreOffice without network (ADR 0022), as a
 * self-test found it. Only when `enforced` is true is LibreOffice ever started; otherwise it
 * cannot be switched on, and a choice that is on is not used (the built-in readers read the
 * files).
 */
export interface LibreOfficeConfinement {
  enforced: boolean;
  /** How the network is blocked: `sandbox-exec` (macOS), `bwrap` (Linux), or `none`. */
  method: string;
  /** Why the block is not enforced, in English; absent when it is. */
  problem?: string;
  /**
   * `problem` as a code (`polder_sdk.libreoffice.CONFINEMENT_PROBLEM_CODES`); absent when it has
   * none, or from an older run-all.
   */
  problem_code?: string;
}

/**
 * `result` of a succeeded `find-libreoffice` job: the installations found (at most
 * SETUP_MAX_FOUND_LIBREOFFICE) and the stored choice (null when none was ever made). `problem`
 * says why the choice could not be read (a damaged file), in English. Read-only: nothing is
 * stored and Polder never downloads LibreOffice.
 */
export interface SetupFindLibreOfficeResult {
  installations: LibreOfficeInstallation[];
  current: LibreOfficeChoice | null;
  problem?: string;
  /**
   * `problem` as a code (SETUP_CODE_PATTERN) with its values, for a page in another language;
   * absent when it has none, and from an older run-all.
   */
  problem_code?: string;
  problem_params?: SetupCodeParams;
  /**
   * Whether LibreOffice can run without network here. Absent from an older run-all, which does
   * not report it.
   */
  confinement?: LibreOfficeConfinement;
  /**
   * True when the stored choice is switched on but names no program the install route takes, so
   * `current` is null although it is not "off". Absent otherwise (and from an older gateway).
   */
  currentUnreadable?: boolean;
}

/**
 * `result` of a succeeded `libreoffice` job: what is stored now. A restart of the documents
 * agent that failed fails the job instead (`state: 'failed'`, `progress.step: 'restart'`,
 * `error` says the setting is saved and Polder must restart), with no result.
 */
export interface SetupLibreOfficeResult extends LibreOfficeChoice {
  /**
   * The services run-all restarted so the agent reads the setting; empty when none ran (setup
   * mode). Absent from an older run-all, which restarts nothing.
   */
  restarted?: string[];
}

/** `result` of a succeeded `ocr` job: what is stored now. A failed restart as for `libreoffice`. */
export interface SetupOcrResult {
  enabled: boolean;
  /** The services run-all restarted so the agent reads the setting; empty when none ran. */
  restarted?: string[];
}

/**
 * `result` of a succeeded `start-menu-shortcut` job (#234): the shortcut written in the user's
 * own Start menu folder, and whether it carries the bundle's `polder.ico`.
 */
export interface SetupStartMenuShortcutResult {
  path: string;
  icon: boolean;
}

/** How the `benchmark` job judged the speed against its thresholds (#313). */
export type SetupBenchmarkSpeed = 'slow' | 'ok' | 'fast';
/** What the `benchmark` job recommends: keep the profile, or the next smaller or larger one. */
export type SetupBenchmarkVerdict = 'keep' | 'smaller' | 'larger';

/**
 * `result` of a succeeded `benchmark` job ("Test this computer", #313), in run-all's snake_case:
 * one synthetic RAG-sized prompt against the recorded profile's model, already on disk. `source`
 * says whether Polder's running inference server was measured or one started for the test. The
 * job only recommends: `recommended_profile` is a profile that runs here; nothing is switched.
 */
export interface SetupBenchmarkResult {
  profile: string;
  model: string;
  source: 'running' | 'started';
  prompt_tokens: number;
  prompt_tok_s: number;
  generation_tok_s: number;
  /** Time to the first token, in seconds. */
  ttft_s: number;
  speed: SetupBenchmarkSpeed;
  verdict: SetupBenchmarkVerdict;
  recommended_profile: string;
}

/** What a job's `result` holds once it succeeded, by kind. */
export type SetupJobResult =
  | SetupHardwareResult
  | SetupModelsResult
  | SetupFolderResult
  | SetupFindPacksResult
  | SetupFindLibreOfficeResult
  | SetupLibreOfficeResult
  | SetupOcrResult
  | SetupStartMenuShortcutResult
  | SetupBenchmarkResult;

/* ---- job progress (run-all; download fields of download-models.py) -- */

/**
 * A job's latest progress. Every job has its steps; the download fields stay null until the
 * first download event (`phase` as download-models.py names it, see
 * docs/operations/model-downloads.md).
 */
export interface SetupJobProgress {
  /** What the job does now, in English. */
  step: string;
  /** 1-based position of `step` among `steps`. */
  step_index: number;
  steps: number;
  model: string | null;
  file: string | null;
  phase: string | null;
  /** Bytes done so far. */
  bytes: number | null;
  total: number | null;
  /** Bytes per second. */
  rate: number | null;
  /** Seconds left. */
  eta: number | null;
  message?: string;
  sha256?: string;
  pinned?: boolean;
}

/* ---- jobs ----------------------------------------------------------- */

/**
 * What a setup job does. `find-packs` only lists model packs on this computer (read-only), and
 * so does `find-libreoffice` (the installed LibreOffice programs and the stored choice);
 * `libreoffice` switches the installed LibreOffice on or off for `.doc` and `.xls` (ADR 0021).
 * `ocr` switches reading scanned documents on or off (issue #472).
 * An older run-all does not know the newer kinds and refuses them (400 `invalid`).
 */
export type SetupJobKind =
  | 'hardware'
  | 'download-models'
  | 'import-pack'
  | 'filesystem-root'
  | 'find-packs'
  | 'find-libreoffice'
  | 'libreoffice'
  | 'ocr'
  | 'start-menu-shortcut'
  | 'benchmark';

export type SetupJobState = 'running' | 'succeeded' | 'failed' | 'cancelled';

/** Answer of a route that starts a job (202): enough to poll it. */
export interface SetupJobRef {
  id: string;
  kind: SetupJobKind;
  state: SetupJobState;
}

/**
 * Answer of GET /api/setup/jobs/:id, POST /api/setup/hardware, POST /api/setup/models/find-packs,
 * POST /api/setup/libreoffice/find and of a cancel.
 */
export interface SetupJob extends SetupJobRef {
  /** The latest progress, else null. */
  progress: SetupJobProgress | null;
  /**
   * The job's result once it succeeded, else null: `SetupHardwareResult` for `hardware`,
   * `SetupModelsResult` for `download-models` and `import-pack`, `SetupFolderResult` for
   * `filesystem-root`, `SetupFindPacksResult` for `find-packs`,
   * `SetupFindLibreOfficeResult` for `find-libreoffice`, `SetupLibreOfficeResult` for
   * `libreoffice`, `SetupOcrResult` for `ocr`.
   */
  result: SetupJobResult | null;
  /** Why the job failed, in English; null otherwise. */
  error: string | null;
  /**
   * `error` as a code (SETUP_CODE_PATTERN), so a page can say it in its own language
   * (`setup.job.errors.<code>` in the web app), with the values it names (#261). Present only
   * when the job's error has a code; a page shows `error` for a code it does not know.
   */
  errorCode?: string;
  errorParams?: SetupCodeParams;
  /** ISO 8601. */
  startedAt: string | null;
  endedAt: string | null;
}

/* ---- status --------------------------------------------------------- */

/** run-all's mode: `setup` until setup is finished, then `running`. */
export type SetupChannelMode = 'setup' | 'running';

/** What run-all says is still to do: models, then configs, then nothing. */
export type SetupProgressState = 'models-missing' | 'configs-missing' | 'ready' | 'unknown';

/** The filesystem agent's folder: none, the sample corpus, one set by setup, or hand-edited. */
export type SetupFolderState = 'missing' | 'sample' | 'set' | 'edited';

/** run-all's reload after setup (POST /api/setup/finish). */
export interface SetupReloadState {
  state: 'idle' | 'running' | 'succeeded' | 'failed';
  profile: string | null;
  error: string | null;
  /** ISO 8601. */
  startedAt: string | null;
  endedAt: string | null;
}

/** One service run-all supervises. */
export interface SetupServiceStatus {
  name: string;
  /** `running`, `stays down`, `restarting`, `stopped`. */
  state: string;
  health: 'ok' | 'down' | '-';
}

/**
 * Answer of GET /api/setup/status, from run-all's control channel. Without a channel (the
 * gateway was not started by run-all, or it did not answer) `channel.available` is false and
 * every other field is null or empty; the answer is still a 200.
 */
export interface SetupStatus {
  channel: {
    /** The gateway was started by run-all with a control channel, and it answered. */
    available: boolean;
    /** Null when the channel is not available or did not say. */
    mode: SetupChannelMode | null;
  };
  /** `unknown`: run-all named a state this gateway does not know. */
  state: SetupProgressState | null;
  /** The profile choice in `state.json` (ADR 0010). */
  profile: { recorded: boolean; id: string | null };
  /**
   * Whether the recorded profile's models are present and verified. `missing` names the ones
   * that are not on disk (a GGUF file name, a Hugging Face repository id; at most
   * SETUP_MAX_MISSING_MODELS), for instance after an update gave the profile another model
   * (#422); absent when none is missing or run-all did not say.
   */
  models: { verified: boolean | null; missing?: string[] };
  /** Whether the configuration files exist. */
  configs: { present: boolean | null };
  /**
   * The documents folder. `fromEnv` is true when `POLDER_FILESYSTEM_ROOT` picks the folder (the
   * state then stays `sample`, but the folder is the user's own); absent when run-all did not say.
   */
  folder: { state: SetupFolderState | null; path: string | null; fromEnv?: boolean };
  reload: SetupReloadState | null;
  services: SetupServiceStatus[];
  /**
   * Whether an index run was ever started on this installation (run-all keeps a marker next to
   * `state.json`). Absent when run-all did not say (an older run-all, or no channel): the
   * wizard then cannot tell and assumes nothing.
   */
  indexStarted?: boolean;
  /**
   * Whether the wizard may offer to add Polder to the Windows Start menu (#234): true only for a
   * Polder bundle on Windows. Absent when run-all did not say (an older run-all, or no channel).
   */
  startMenuShortcut?: boolean;
  /** What run-all could not read, in English. */
  problem?: string;
}

/* ---- requests ------------------------------------------------------- */

/** Body of POST /api/setup/models/download. */
export interface SetupModelsDownloadRequest {
  /** A profile id: lowercase letters, digits and hyphens, at most 64 characters. */
  profileId: string;
  /** License ids or model names the user accepted after reading the terms (at most 32). */
  acceptLicenses: string[];
  /** Must be `true`: the user asked for this network use (ADR 0008). */
  confirmNetwork: true;
}

/** Body of POST /api/setup/models/import: an offline model pack. */
export interface SetupModelsImportRequest {
  profileId: string;
  /** Absolute path of the pack on this machine, at most 1024 characters. */
  path: string;
}

/** Body of POST /api/setup/folder: the folder the filesystem agent indexes. */
export interface SetupFolderRequest {
  /** Absolute path of the folder on this machine, at most 1024 characters. */
  path: string;
}

/**
 * Body of POST /api/setup/libreoffice: switch the installed LibreOffice on (`enabled: true` with
 * the `path` of its program, which the job validates and runs once) or off (no `path`).
 * Polder never ships or downloads LibreOffice.
 */
export type SetupLibreOfficeRequest =
  | {
      enabled: true;
      /**
       * Absolute path of `soffice`, `soffice.exe` or `soffice.bin` on this machine, at most
       * 1024 characters.
       */
      path: string;
    }
  | { enabled: false; path?: undefined };

/** Body of POST /api/setup/ocr: read scanned documents (OCR) or not. */
export interface SetupOcrRequest {
  enabled: boolean;
}

/**
 * Answer of POST /api/setup/finish (202): run-all started its reload; follow it in
 * `SetupStatus.reload`.
 */
export interface SetupFinishResponse {
  reload: 'started';
}

/**
 * Body of POST /api/setup/index, which may also be sent without a body (a plain run). With
 * `retryFailed: true` the run also parses the files whose last parse failed again (issue #402),
 * for example after OCR or LibreOffice was set up.
 */
export interface SetupIndexRequest {
  retryFailed?: boolean;
}

/**
 * Answer of POST /api/setup/index: 202 `started`, 200 `already-running`. `filesToRetry`: for a
 * run started with `retryFailed`, how many files it parses again; absent otherwise, and when the
 * agent did not say.
 */
export interface SetupIndexResponse {
  index: 'started' | 'already-running';
  filesToRetry?: number;
}

/* ---- errors --------------------------------------------------------- */

/**
 * Codes of the setup API's own errors:
 *
 *   - `invalid` (400): the body or a parameter breaks a rule; `fieldErrors` names each;
 *   - `network_not_confirmed` (400): a download without `confirmNetwork: true`;
 *   - `job_not_found` (404);
 *   - `busy` (409): another setup job runs, or run-all is not in setup mode;
 *   - `not_ready` (409): run-all cannot reload or index yet (no profile, not in setup mode,
 *     no agent that indexes); `message` is run-all's reason;
 *   - `channel_error` (502): run-all answered something it should not have;
 *   - `unavailable` (503): no control channel (the gateway was not started by run-all) or it
 *     did not answer;
 *   - `timeout` (504): the control channel did not answer in time.
 */
export type SetupErrorCode =
  | 'invalid'
  | 'network_not_confirmed'
  | 'job_not_found'
  | 'busy'
  | 'not_ready'
  | 'channel_error'
  | 'unavailable'
  | 'timeout';

/** Error body of the setup routes: Nest's error shape plus `code`. */
export interface SetupErrorBody {
  statusCode: 400 | 404 | 409 | 502 | 503 | 504;
  error: string;
  code: SetupErrorCode;
  /** English fallback text. */
  message: string;
  /** Per field, an English reason; present on `invalid`. */
  fieldErrors?: Record<string, string>;
  /**
   * Why run-all refused the request (`invalid` without `fieldErrors`) as a code
   * (SETUP_CODE_PATTERN) with its values, so a page can say it in its own language (#261);
   * `message` is the English fallback. Absent when run-all gave no code, and from an older
   * run-all.
   */
  reasonCode?: string;
  reasonParams?: SetupCodeParams;
}
