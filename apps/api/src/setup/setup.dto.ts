/**
 * Validation of the setup routes' bodies and parameters (issue #48). Strict: a body is a JSON
 * object of known keys only, every value has its type and shape, and a path is an absolute
 * path on this machine without NUL or other control characters, at most SETUP_MAX_PATH_LENGTH
 * characters. run-all's control channel validates again; this layer keeps nonsense away from
 * it and gives the web app field-level reasons.
 *
 * A model download needs `confirmNetwork: true` (ADR 0008: network use only on an explicit
 * request); without it the answer is 400 `network_not_confirmed`, before anything else.
 */

import { basename, isAbsolute } from 'node:path';

import {
  SETUP_CODE_PARAM_PATTERN,
  SETUP_CODE_PATTERN,
  SETUP_JOB_ID_PATTERN,
  SETUP_JOB_KINDS,
  SETUP_JOB_STATES,
  SETUP_LIBREOFFICE_BINARY_NAMES,
  SETUP_LICENSE_TOKEN_PATTERN,
  SETUP_MAX_FOUND_LIBREOFFICE,
  SETUP_MAX_CODE_PARAMS,
  SETUP_MAX_FOUND_PACKS,
  SETUP_MAX_LICENSES,
  SETUP_MAX_MISSING_MODELS,
  SETUP_MAX_PATH_LENGTH,
  SETUP_PROFILE_ID_PATTERN,
  type SetupFolderRequest,
  type SetupIndexRequest,
  type SetupLibreOfficeRequest,
  type SetupOcrRequest,
  type SetupModelsDownloadRequest,
  type SetupModelsImportRequest,
} from '@polder-ai/shared-types';

import { SetupException } from './setup.errors';

// The rules live in shared-types, so the web app's wizard checks the same; re-exported for the
// rest of this module (setup.service.ts).
export {
  SETUP_CODE_PARAM_PATTERN,
  SETUP_CODE_PATTERN,
  SETUP_JOB_ID_PATTERN,
  SETUP_JOB_KINDS,
  SETUP_JOB_STATES,
  SETUP_LIBREOFFICE_BINARY_NAMES,
  SETUP_LICENSE_TOKEN_PATTERN,
  SETUP_MAX_FOUND_LIBREOFFICE,
  SETUP_MAX_CODE_PARAMS,
  SETUP_MAX_FOUND_PACKS,
  SETUP_MAX_LICENSES,
  SETUP_MAX_MISSING_MODELS,
  SETUP_MAX_PATH_LENGTH,
  SETUP_PROFILE_ID_PATTERN,
};

type FieldErrors = Record<string, string>;

function objectBody(body: unknown, keys: readonly string[]): Record<string, unknown> {
  if (typeof body !== 'object' || body === null || Array.isArray(body)) {
    throw SetupException.invalid({ body: 'must be a JSON object' });
  }
  const record = body as Record<string, unknown>;
  const unknown = Object.keys(record).filter((key) => !keys.includes(key));
  if (unknown.length > 0) {
    const errors: FieldErrors = {};
    for (const key of unknown.slice(0, 10)) errors[key.slice(0, 64)] = 'is not a known field';
    throw SetupException.invalid(errors);
  }
  return record;
}

function checkProfileId(value: unknown, errors: FieldErrors): void {
  if (typeof value !== 'string' || !SETUP_PROFILE_ID_PATTERN.test(value)) {
    errors['profileId'] = 'must be a profile id (lowercase letters, digits and hyphens)';
  }
}

/** Why `value` is not an acceptable absolute path, or null when it is. */
export function pathProblem(value: unknown): string | null {
  if (typeof value !== 'string' || value.length === 0) return 'must be a non-empty string';
  if (value.length > SETUP_MAX_PATH_LENGTH) {
    return `must be at most ${SETUP_MAX_PATH_LENGTH} characters`;
  }
  if (/[\u0000-\u001f\u007f]/.test(value)) return 'must not contain control characters';
  if (value !== value.trim()) return 'must not start or end with white space';
  if (!isAbsolute(value)) return 'must be an absolute path';
  return null;
}

function checkPath(value: unknown, errors: FieldErrors): void {
  const problem = pathProblem(value);
  if (problem !== null) errors['path'] = problem;
}

export function parseDownloadRequest(body: unknown): SetupModelsDownloadRequest {
  const record = objectBody(body, ['profileId', 'acceptLicenses', 'confirmNetwork']);
  // First: no network use without the user's explicit yes, whatever else the body holds.
  if (record['confirmNetwork'] !== true) throw SetupException.networkNotConfirmed();
  const errors: FieldErrors = {};
  checkProfileId(record['profileId'], errors);
  const licenses = record['acceptLicenses'] ?? [];
  if (
    !Array.isArray(licenses) ||
    licenses.length > SETUP_MAX_LICENSES ||
    !licenses.every((l) => typeof l === 'string' && SETUP_LICENSE_TOKEN_PATTERN.test(l))
  ) {
    errors['acceptLicenses'] =
      `must be a list of at most ${SETUP_MAX_LICENSES} license ids or model names`;
  }
  if (Object.keys(errors).length > 0) throw SetupException.invalid(errors);
  return {
    profileId: record['profileId'] as string,
    acceptLicenses: [...new Set(licenses as string[])],
    confirmNetwork: true,
  };
}

export function parseImportRequest(body: unknown): SetupModelsImportRequest {
  const record = objectBody(body, ['profileId', 'path']);
  const errors: FieldErrors = {};
  checkProfileId(record['profileId'], errors);
  checkPath(record['path'], errors);
  if (Object.keys(errors).length > 0) throw SetupException.invalid(errors);
  return { profileId: record['profileId'] as string, path: record['path'] as string };
}

export function parseFolderRequest(body: unknown): SetupFolderRequest {
  const record = objectBody(body, ['path']);
  const errors: FieldErrors = {};
  checkPath(record['path'], errors);
  if (Object.keys(errors).length > 0) throw SetupException.invalid(errors);
  return { path: record['path'] as string };
}

/**
 * Why `value` is not the path of LibreOffice's program, or null when it is: an acceptable
 * absolute path whose file name is `soffice`, `soffice.exe` or `soffice.bin` (any case). The job
 * checks the name again, and what the path leads to (ADR 0021).
 */
export function libreOfficeProgramProblem(value: unknown): string | null {
  const problem = pathProblem(value);
  if (problem !== null) return problem;
  const name = basename(value as string).toLowerCase();
  if (!SETUP_LIBREOFFICE_BINARY_NAMES.includes(name)) {
    return `must be named ${SETUP_LIBREOFFICE_BINARY_NAMES.join(', ')}`;
  }
  return null;
}

/**
 * Body of POST /api/setup/libreoffice: `{enabled: true, path}` or `{enabled: false}`. A `path`
 * belongs to `enabled: true` only.
 */
export function parseLibreOfficeRequest(body: unknown): SetupLibreOfficeRequest {
  const record = objectBody(body, ['enabled', 'path']);
  const errors: FieldErrors = {};
  const enabled = record['enabled'];
  if (typeof enabled !== 'boolean') {
    errors['enabled'] = 'must be true or false';
  } else if (enabled) {
    const problem = libreOfficeProgramProblem(record['path']);
    if (problem !== null) errors['path'] = problem;
  } else if (record['path'] !== undefined) {
    errors['path'] = 'goes with enabled: true only';
  }
  if (Object.keys(errors).length > 0) throw SetupException.invalid(errors);
  return enabled === true ? { enabled: true, path: record['path'] as string } : { enabled: false };
}

/** Body of POST /api/setup/ocr: `{enabled}` with a boolean, nothing else. */
export function parseOcrRequest(body: unknown): SetupOcrRequest {
  const enabled = objectBody(body, ['enabled'])['enabled'];
  if (typeof enabled !== 'boolean') {
    throw SetupException.invalid({ enabled: 'must be true or false' });
  }
  return { enabled };
}

/**
 * Body of POST /api/setup/index (issue #402): none (a plain run), `{}`, or `{retryFailed}` with a
 * boolean; anything else is a 400.
 */
export function parseIndexRequest(body: unknown): SetupIndexRequest {
  const record = objectBody(body ?? {}, ['retryFailed']);
  const retryFailed = record['retryFailed'];
  if (retryFailed !== undefined && typeof retryFailed !== 'boolean') {
    throw SetupException.invalid({ retryFailed: 'must be true or false' });
  }
  return retryFailed === true ? { retryFailed: true } : {};
}

export function parseJobId(value: unknown): string {
  if (typeof value !== 'string' || !SETUP_JOB_ID_PATTERN.test(value)) {
    throw SetupException.invalid({ id: 'must be a job id' });
  }
  return value;
}
