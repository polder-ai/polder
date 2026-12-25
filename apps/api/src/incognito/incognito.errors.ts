/**
 * The errors of /api/incognito (ADR 0020, #252): ApiErrorBody objects with an `incognito_*`
 * code, so the web app shows its own text. The file checks reuse the `project_*` codes.
 */

import type { HttpException } from '@nestjs/common';

import { projectError } from '../projects/projects.errors';

export const incognitoDisabled = (): HttpException =>
  projectError(404, 'incognito_disabled', 'Incognito chats are turned off.');

export const incognitoSessionNotFound = (): HttpException =>
  projectError(404, 'incognito_session_not_found', 'Incognito session not found.');

export const incognitoSessionLimitReached = (): HttpException =>
  projectError(
    503,
    'incognito_session_limit_reached',
    'Too many incognito sessions are open. Try again later.',
  );

/** A start of the same user is still on its way (#409): not the session limit. */
export const incognitoSessionStarting = (): HttpException =>
  projectError(
    409,
    'incognito_session_starting',
    'An incognito session start is already on its way. Try again once it is done.',
  );

export const incognitoStorageLimitReached = (): HttpException =>
  projectError(
    409,
    'incognito_storage_limit_reached',
    'The file would take the incognito session above its size limit.',
  );
