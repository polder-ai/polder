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

import { isAbsolute } from 'node:path';

import type {
  SetupFolderRequest,
  SetupJobKind,
  SetupJobState,
  SetupModelsDownloadRequest,
  SetupModelsImportRequest,
} from '@polder-ai/shared-types';

import { SetupException } from './setup.errors';

/** Shape of a profile id (profiles/schema.json), capped in length. */
export const SETUP_PROFILE_ID_PATTERN = /^[a-z0-9][a-z0-9-]{0,63}$/;

/** A license id (SPDX) or a model name, as `download-models.py --accept-license` takes it. */
export const SETUP_LICENSE_TOKEN_PATTERN = /^[A-Za-z0-9][A-Za-z0-9._+-]{0,127}$/;

/** At most this many entries in `acceptLicenses`. */
export const SETUP_MAX_LICENSES = 32;

/** Longest path a setup request takes, in characters. */
export const SETUP_MAX_PATH_LENGTH = 1024;

/** Shape of a job id in /api/setup/jobs/:id, and of one run-all hands out. */
export const SETUP_JOB_ID_PATTERN = /^[A-Za-z0-9_-]{1,64}$/;

/** The job kinds and states of the control channel's contract (SetupJobKind, SetupJobState). */
export const SETUP_JOB_KINDS: readonly SetupJobKind[] = [
  'hardware',
  'download-models',
  'import-pack',
  'filesystem-root',
];
export const SETUP_JOB_STATES: readonly SetupJobState[] = [
  'running',
  'succeeded',
  'failed',
  'cancelled',
];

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

export function parseJobId(value: unknown): string {
  if (typeof value !== 'string' || !SETUP_JOB_ID_PATTERN.test(value)) {
    throw SetupException.invalid({ id: 'must be a job id' });
  }
  return value;
}
