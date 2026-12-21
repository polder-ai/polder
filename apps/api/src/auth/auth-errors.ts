/**
 * Exceptions for the 401 and 403 answers of the auth guards. The body keeps Nest's error shape and
 * adds a machine-readable `code`, so the web app can pick its own (translated) text:
 *
 *   { statusCode: 401, error: 'Unauthorized', message: 'No session cookie', code: 'session_missing' }
 *
 * The codes and the body type live in @polder-ai/shared-types (AUTH_ERROR_CODES, AuthErrorBody).
 * The English `message` is for logs and API clients; the web app shows the text for `code`.
 */

import { ForbiddenException, UnauthorizedException } from '@nestjs/common';
import type { AuthErrorBody, AuthForbiddenCode, SessionErrorCode } from '@polder-ai/shared-types';

export { AUTH_ERROR_CODES } from '@polder-ai/shared-types';
export type { AuthErrorBody, AuthErrorCode } from '@polder-ai/shared-types';

export function unauthorized(code: SessionErrorCode, message: string): UnauthorizedException {
  const body: AuthErrorBody = { statusCode: 401, error: 'Unauthorized', message, code };
  return new UnauthorizedException(body);
}

export function forbidden(code: AuthForbiddenCode, message: string): ForbiddenException {
  const body: AuthErrorBody = { statusCode: 403, error: 'Forbidden', message, code };
  return new ForbiddenException(body);
}
