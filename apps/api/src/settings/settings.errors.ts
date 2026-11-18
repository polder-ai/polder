/**
 * Errors of PUT /api/settings and of the logo routes, with the SettingsErrorBody of
 * shared-types:
 *
 *   - 400 `invalid`: the body is not an object of known keys with string or null values, or a
 *     value breaks its key's rule; `fieldErrors` names each rejected key;
 *   - 400 `invalid_logo`: POST /api/settings/logo got a file set that is not the expected PNGs;
 *     `fieldErrors` names each rejected or missing variant (LOGO_VARIANTS);
 *   - 409 `locked`: `settings.locked: true` in polder.yaml.
 */

import { HttpException, HttpStatus } from '@nestjs/common';
import type { SettingsErrorBody } from '@polder-ai/shared-types';

export class SettingsException extends HttpException {
  constructor(readonly body: SettingsErrorBody) {
    super(body, body.statusCode);
  }

  static invalid(fieldErrors: Record<string, string>, message?: string): SettingsException {
    return new SettingsException({
      statusCode: HttpStatus.BAD_REQUEST,
      error: 'Bad Request',
      code: 'invalid',
      message: message ?? `Invalid settings: ${Object.keys(fieldErrors).join(', ')}`,
      fieldErrors,
    });
  }

  static invalidLogo(fieldErrors: Record<string, string>, message?: string): SettingsException {
    return new SettingsException({
      statusCode: HttpStatus.BAD_REQUEST,
      error: 'Bad Request',
      code: 'invalid_logo',
      message: message ?? `Invalid logo files: ${Object.keys(fieldErrors).join(', ')}`,
      fieldErrors,
    });
  }

  static locked(): SettingsException {
    return new SettingsException({
      statusCode: HttpStatus.CONFLICT,
      error: 'Conflict',
      code: 'locked',
      message: 'Settings are locked (settings.locked in polder.yaml)',
    });
  }
}
