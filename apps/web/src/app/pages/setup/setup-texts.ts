/**
 * Texts from the setup jobs in the page language (#261, #391).
 *
 * run-all and polder_sdk word their errors and warnings in English. Next to that text they send
 * a code with its values (`errorCode`/`errorParams` of a job, `reason_code`/`reason_params` and
 * `warning_details` of a hardware result, `warning_details` of a folder result, `error_code` of
 * a LibreOffice installation, `problem_code` of the network block). The functions here turn a
 * code this page knows into an {@link I18nText}; a code it does not know (a newer server) or no
 * code at all (an older one) shows the English text as it came, through `setup.job.errorText`.
 *
 * The lists of known codes are kept in step with the server and the catalogs by
 * tools/tests/test_setup_text_codes.py. Values are shown as plain text through interpolation;
 * numbers are written as the page language writes them.
 */

import type {
  LibreOfficeConfinement,
  LibreOfficeInstallation,
  ProfileHardwareChange,
  SetupBenchmarkResult,
  SetupHardwareResult,
  SetupJob,
} from '@polder-ai/shared-types';

import { type I18nParam, type I18nText, i18nText } from '../../i18n/i18n-text';

/**
 * The error codes of the setup jobs (`tools/setup_jobs.py`) and of the LibreOffice checks
 * (`polder_sdk.libreoffice`); each has a text under `setup.job.errors.<code>`.
 */
export const SETUP_JOB_ERROR_CODES: readonly string[] = [
  'benchmark_models_missing',
  'benchmark_no_profile',
  'benchmark_not_serving',
  'configs_not_created',
  'folder_contains_protected',
  'folder_inside_protected',
  'folder_leads_to_device',
  'folder_leads_to_share',
  'folder_leads_to_webdav',
  'folder_missing',
  'folder_not_a_folder',
  'folder_unreadable',
  'job_crashed',
  'libreoffice_check_profile',
  'libreoffice_exit_status',
  'libreoffice_no_path',
  'libreoffice_not_a_file',
  'libreoffice_not_absolute',
  'libreoffice_not_executable',
  'libreoffice_not_found',
  'libreoffice_not_libreoffice',
  'libreoffice_not_on_path',
  'libreoffice_on_share',
  'libreoffice_other_owner',
  'libreoffice_restart_failed',
  'libreoffice_start_failed',
  'libreoffice_timeout',
  'libreoffice_unconfined',
  'libreoffice_unconfined_not_started',
  'libreoffice_unusable_path',
  'libreoffice_writable_by_others',
  'libreoffice_wrong_name',
  'no_profiles',
  'pack_leads_to_device',
  'pack_leads_to_share',
  'pack_leads_to_webdav',
  'pack_missing',
  'pack_not_zip',
  'pack_unreadable',
  'reload_failed',
  'restart_failed',
  'timed_out',
];

/** The warning codes of a folder job's result; each has a text under `setup.steps.folder.warnings`. */
export const FOLDER_WARNING_CODES: readonly string[] = ['folder_on_share', 'folder_leads_to_share'];

/**
 * The warning codes of profile selection (`polder_sdk.profile.SELECTION_WARNING_CODES`); each has
 * a text under `setup.steps.hardware.warnings`.
 */
export const SELECTION_WARNING_CODES: readonly string[] = [
  'tie',
  'fallback',
  'near_miss',
  'below_floor',
  'backends_inferred',
  'llama_lists_no_gpu',
  'probes_failed',
  'hardware_changed',
  'recorded_unavailable',
  'recorded_differs',
];

/**
 * The serving profiles in `profiles/` whose ending of the recommendation sentence has a text
 * under `setup.steps.hardware.profiles.<id>`. Another profile (a community or a newer one) ends
 * the sentence with its own English words on an English page, and generically otherwise.
 */
export const PROFILE_REASON_IDS: readonly string[] = [
  'amd-unified-64gb',
  'apple-silicon-16gb',
  'apple-silicon-32gb',
  'apple-silicon-48gb',
  'apple-silicon-64gb',
  'cpu-16gb',
];

/**
 * Why LibreOffice cannot run without network (`polder_sdk.libreoffice.CONFINEMENT_PROBLEM_CODES`);
 * each has a text under `admin.libreoffice.blockProblems`.
 */
export const CONFINEMENT_PROBLEM_CODES: readonly string[] = [
  'sandbox_exec_missing',
  'bwrap_missing',
  'windows',
  'unsupported_system',
  'check_failed',
  'network_reachable',
  'check_did_not_run',
];

/** The places a folder may not overlap (`place` of a folder error), under `setup.job.places`. */
const PLACES: readonly string[] = ['installation', 'data_dir', 'other'];

/** A value from the server, as a text parameter; a number as `lang` writes it. */
type RawParams = Readonly<Record<string, unknown>>;

/**
 * A number as `lang` writes it, with at most `digits` decimals (`8.19` is `8,19` in Dutch).
 * Without `grouping`, no thousands separator: for a number that names something (see
 * IDENTIFIER_PARAMS).
 */
export function formatNumber(value: number, lang: string, digits = 2, grouping = true): string {
  return new Intl.NumberFormat(lang, {
    maximumFractionDigits: digits,
    useGrouping: grouping,
  }).format(value);
}

/**
 * Parameters whose number names something rather than counting it: an exit status, a port, a
 * year, an error or process number. They are written without thousands separators (`3221225477`,
 * not `3,221,225,477`; `2026`, not `2.026` in Dutch).
 */
export const IDENTIFIER_PARAMS: ReadonlySet<string> = new Set([
  'status',
  'port',
  'year',
  'code',
  'exit_code',
  'exitCode',
  'rc',
  'pid',
  'errno',
]);

/** English text from the server, shown as it came (plain text). */
export function englishText(text: string): I18nText {
  return i18nText('setup.job.errorText', { text });
}

/**
 * The values of a code as text parameters: strings stay, numbers are written for `lang` (one in
 * IDENTIFIER_PARAMS without grouping), a boolean or null becomes empty. `product` is the page's
 * own parameter and is never taken over.
 */
function textParams(params: RawParams | undefined, lang: string): Record<string, I18nParam> {
  const out: Record<string, I18nParam> = {};
  for (const [name, value] of Object.entries(params ?? {})) {
    if (name === 'product') continue;
    if (typeof value === 'string') out[name] = value;
    else if (typeof value === 'number' && Number.isFinite(value)) {
      out[name] = formatNumber(value, lang, 2, !IDENTIFIER_PARAMS.has(name));
    } else out[name] = '';
  }
  return out;
}

/**
 * The text of a code under `prefix` when `known` lists it, else `fallback` as it came; null
 * when there is neither.
 */
function codeText(
  prefix: string,
  known: readonly string[],
  code: unknown,
  params: RawParams | undefined,
  fallback: string | null | undefined,
  lang: string,
): I18nText | null {
  if (typeof code === 'string' && known.includes(code)) {
    return i18nText(`${prefix}.${code}`, textParams(params, lang));
  }
  return fallback ? englishText(fallback) : null;
}

/** Why a job failed, in the page language when its code is known; null without an error. */
export function jobErrorText(job: SetupJob, lang: string): I18nText | null {
  const text = codeText(
    'setup.job.errors',
    SETUP_JOB_ERROR_CODES,
    job.errorCode,
    job.errorParams,
    job.error,
    lang,
  );
  const place = job.errorParams?.['place'];
  if (text?.params && typeof place === 'string' && PLACES.includes(place)) {
    return i18nText(text.key, { ...text.params, place: i18nText(`setup.job.places.${place}`) });
  }
  return text;
}

/** Why a LibreOffice program cannot be used, in the page language when its code is known. */
export function installationErrorText(
  item: LibreOfficeInstallation,
  lang: string,
): I18nText | null {
  return codeText(
    'setup.job.errors',
    SETUP_JOB_ERROR_CODES,
    item.error_code,
    item.error_params,
    item.error,
    lang,
  );
}

/** Why LibreOffice cannot run without network here, in the page language when known. */
export function confinementProblemText(
  block: LibreOfficeConfinement,
  lang: string,
): I18nText | null {
  return codeText(
    'admin.libreoffice.blockProblems',
    CONFINEMENT_PROBLEM_CODES,
    block.problem_code,
    {},
    block.problem,
    lang,
  );
}

/** A warning of a folder job's result: its code and values, and the English text. */
interface WarningDetail {
  code?: unknown;
  params?: unknown;
  text?: unknown;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

/**
 * The warnings of a result: with `warning_details` (a newer server) each in the page language
 * where its code is known under `prefix`, else `warnings` as they came.
 */
function resultWarnings(
  result: Record<string, unknown>,
  prefix: string,
  known: readonly string[],
  lang: string,
  special: (detail: WarningDetail, params: RawParams) => I18nText | null = () => null,
): I18nText[] {
  const details = result['warning_details'];
  if (Array.isArray(details)) {
    return details.flatMap((detail: unknown) => {
      if (!isRecord(detail)) return [];
      const params = isRecord(detail['params']) ? detail['params'] : {};
      const own = special(detail, params);
      if (own) return [own];
      const text = typeof detail['text'] === 'string' ? detail['text'] : null;
      const shown = codeText(prefix, known, detail['code'], params, text, lang);
      return shown ? [shown] : [];
    });
  }
  const warnings = result['warnings'];
  return Array.isArray(warnings)
    ? warnings.filter((w): w is string => typeof w === 'string').map((w) => englishText(w))
    : [];
}

/** The warnings of a folder job (a network share), in the page language where known. */
export function folderWarningTexts(result: unknown, lang: string): I18nText[] {
  if (!isRecord(result)) return [];
  return resultWarnings(result, 'setup.steps.folder.warnings', FOLDER_WARNING_CODES, lang);
}

/* ---- the hardware step (#391) ----------------------------------------------------------- */

const HW = 'setup.steps.hardware';

function wholeNumber(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null;
}

function text(value: unknown): string | null {
  return typeof value === 'string' && value.length > 0 ? value : null;
}

/** "96 GB of memory", or "an unknown amount of memory". */
function memoryPhrase(gb: unknown, lang: string): I18nText {
  const value = wholeNumber(gb);
  return value === null
    ? i18nText(`${HW}.reason.memoryUnknown`)
    : i18nText(`${HW}.reason.memory`, { gb: formatNumber(value, lang) });
}

/** The graphics processor, as `reason_params` names it. */
function gpuPhrase(params: RawParams, lang: string): I18nText {
  const name = text(params['gpu_name']) ?? '';
  switch (params['gpu']) {
    case 'unified':
      return i18nText(`${HW}.reason.gpu.unified`, { name });
    case 'dedicated': {
      const gb = wholeNumber(params['gpu_memory_gb']);
      return gb === null
        ? i18nText(`${HW}.reason.gpu.other`, { name })
        : i18nText(`${HW}.reason.gpu.dedicated`, { name, gb: formatNumber(gb, lang) });
    }
    case 'other':
      return i18nText(`${HW}.reason.gpu.other`, { name });
    default:
      return i18nText(`${HW}.reason.gpu.none`);
  }
}

/** How the sentence ends for `profile`: its own text, its English words on an English page, or generic. */
function becausePhrase(profile: string, because: unknown, lang: string): I18nParam {
  if (PROFILE_REASON_IDS.includes(profile)) return i18nText(`${HW}.profiles.${profile}`);
  const own = text(because);
  return own && lang === 'en' ? own : i18nText(`${HW}.reason.fitsBest`);
}

/**
 * The recommendation sentence in the page language (#391), from `reason_code` and
 * `reason_params`; the English `reason` as it came from an older SDK or for a code this page
 * does not know.
 */
export function recommendationText(result: SetupHardwareResult, lang: string): I18nText {
  const params: RawParams = isRecord(result.reason_params) ? result.reason_params : {};
  const memory = memoryPhrase(params['memory_gb'], lang);
  const gpu = gpuPhrase(params, lang);
  const profile = text(params['profile']);
  if (result.reason_code === 'recommended' && profile) {
    return i18nText(`${HW}.reason.recommended`, {
      profile,
      memory,
      gpu,
      because: becausePhrase(profile, params['because'], lang),
    });
  }
  if (result.reason_code === 'no_match') {
    return i18nText(`${HW}.reason.noMatch`, { memory, gpu });
  }
  return englishText(result.reason);
}

/** "64-128 GB", "at least 16 GB", "at most 32 GB" for a near miss. */
function rangePhrase(params: RawParams, lang: string): I18nText {
  const min = wholeNumber(params['min_gb']);
  const max = wholeNumber(params['max_gb']);
  if (min !== null && max !== null) {
    return i18nText(`${HW}.range.between`, {
      min: formatNumber(min, lang),
      max: formatNumber(max, lang),
    });
  }
  return min !== null
    ? i18nText(`${HW}.range.atLeast`, { min: formatNumber(min, lang) })
    : i18nText(`${HW}.range.atMost`, { max: formatNumber(max ?? 0, lang) });
}

/** "12 GB", or "an unknown amount", for what the computer shows. */
function shownMemory(gb: unknown, lang: string): I18nText {
  const value = wholeNumber(gb);
  return value === null
    ? i18nText(`${HW}.shows.unknown`)
    : i18nText(`${HW}.shows.gb`, { gb: formatNumber(value, lang) });
}

function isChange(value: unknown): value is ProfileHardwareChange {
  return isRecord(value) && typeof value['field'] === 'string';
}

/** One side of a change: a list of graphics names joined, "none" for an empty one. */
function changeSide(value: unknown, lang: string): I18nParam {
  if (Array.isArray(value)) {
    const names = value.filter((v): v is string => typeof v === 'string');
    return names.length > 0 ? names.join('; ') : i18nText(`${HW}.change.none`);
  }
  if (typeof value === 'number' && Number.isFinite(value)) return formatNumber(value, lang);
  return typeof value === 'string' && value ? value : i18nText(`${HW}.change.none`);
}

const CHANGE_FIELDS: readonly string[] = ['os', 'arch', 'cpu', 'memory_gb', 'gpus'];

/** The changed hardware fields joined into one text ("memory 16 GB → 36 GB; …"). */
function changesPhrase(changes: unknown, lang: string): I18nText {
  const list = (Array.isArray(changes) ? changes : [])
    .filter(isChange)
    .filter((c) => CHANGE_FIELDS.includes(c.field))
    .map((c) =>
      i18nText(`${HW}.change.${c.field}`, {
        before: changeSide(c.before, lang),
        after: changeSide(c.after, lang),
      }),
    );
  if (list.length === 0) return i18nText(`${HW}.change.unknown`);
  return list.reduceRight((rest, first) => i18nText(`${HW}.change.join`, { first, rest }));
}

/**
 * The selection warnings in the page language (#391): `warning_details` where its code is known,
 * else the English warning as it came (also from an older SDK, which sends `warnings` only).
 */
export function selectionWarningTexts(result: SetupHardwareResult, lang: string): I18nText[] {
  const prefix = `${HW}.warnings`;
  return resultWarnings(
    result as unknown as Record<string, unknown>,
    prefix,
    SELECTION_WARNING_CODES,
    lang,
    (detail, params) => {
      const base = textParams(params, lang);
      switch (detail.code) {
        case 'near_miss':
          return i18nText(`${prefix}.near_miss`, {
            profile: base['profile'] ?? '',
            range: rangePhrase(params, lang),
            memory: shownMemory(params['memory_gb'], lang),
          });
        case 'below_floor':
          return i18nText(`${prefix}.below_floor`, {
            profile: base['profile'] ?? '',
            floor: base['floor_gb'] ?? '',
            memory: shownMemory(params['memory_gb'], lang),
          });
        case 'hardware_changed':
          return i18nText(`${prefix}.hardware_changed`, {
            profile: base['profile'] ?? '',
            changes: changesPhrase(params['changes'], lang),
          });
        default:
          return null;
      }
    },
  );
}

/* ---- the computer test (#313) ---------------------------------------------------------- */

/** The numbers of a computer test as the page language writes them (`8,19` in Dutch). */
export function benchmarkNumbers(
  result: SetupBenchmarkResult,
  lang: string,
): { ttft: string; speed: string; tokens: string } {
  return {
    ttft: formatNumber(result.ttft_s, lang),
    speed: formatNumber(result.generation_tok_s, lang, 1),
    tokens: formatNumber(result.prompt_tokens, lang, 0),
  };
}
