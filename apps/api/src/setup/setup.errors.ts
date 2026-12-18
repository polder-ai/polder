/**
 * Errors of the setup routes, with the SetupErrorBody of shared-types (issue #48). Every
 * answer carries a stable `code` so the web app can show its own text; the English `message`
 * is for logs and API clients.
 */

import { HttpException, HttpStatus } from '@nestjs/common';
import type { SetupCodeParams, SetupErrorBody } from '@polder-ai/shared-types';

/** Why run-all refused a request, as a code with its values (SetupErrorBody.reasonCode). */
export interface RefusalReason {
  code: string;
  params: SetupCodeParams;
}

export class SetupException extends HttpException {
  constructor(readonly body: SetupErrorBody) {
    super(body, body.statusCode);
  }

  static invalid(fieldErrors: Record<string, string>): SetupException {
    return new SetupException({
      statusCode: HttpStatus.BAD_REQUEST,
      error: 'Bad Request',
      code: 'invalid',
      message: `Invalid setup request: ${Object.keys(fieldErrors).join(', ')}`,
      fieldErrors,
    });
  }

  /** A download without `confirmNetwork: true` (ADR 0008). */
  static networkNotConfirmed(): SetupException {
    return new SetupException({
      statusCode: HttpStatus.BAD_REQUEST,
      error: 'Bad Request',
      code: 'network_not_confirmed',
      message: 'Downloading models uses the network; confirm it with confirmNetwork: true',
      fieldErrors: { confirmNetwork: 'must be true' },
    });
  }

  /**
   * The channel refused the request as invalid (it validates again); its text, capped, and its
   * reason as a code when it gave one, so the page can say it in its own language.
   */
  static refused(message: string, reason: RefusalReason | null = null): SetupException {
    return new SetupException({
      statusCode: HttpStatus.BAD_REQUEST,
      error: 'Bad Request',
      code: 'invalid',
      message: message || 'run-all refused the setup request',
      ...(reason ? { reasonCode: reason.code, reasonParams: reason.params } : {}),
    });
  }

  static jobNotFound(): SetupException {
    return new SetupException({
      statusCode: HttpStatus.NOT_FOUND,
      error: 'Not Found',
      code: 'job_not_found',
      message: 'No such setup job',
    });
  }

  static busy(message: string): SetupException {
    return new SetupException({
      statusCode: HttpStatus.CONFLICT,
      error: 'Conflict',
      code: 'busy',
      message: message || 'Another setup job is running',
    });
  }

  /** run-all cannot reload or index yet; its reason, capped. */
  static notReady(message: string): SetupException {
    return new SetupException({
      statusCode: HttpStatus.CONFLICT,
      error: 'Conflict',
      code: 'not_ready',
      message: message || 'run-all cannot do this yet',
    });
  }

  static channelError(): SetupException {
    return new SetupException({
      statusCode: HttpStatus.BAD_GATEWAY,
      error: 'Bad Gateway',
      code: 'channel_error',
      message: 'run-all gave an unexpected answer; see the gateway log',
    });
  }

  static unavailable(message: string): SetupException {
    return new SetupException({
      statusCode: HttpStatus.SERVICE_UNAVAILABLE,
      error: 'Service Unavailable',
      code: 'unavailable',
      message,
    });
  }

  static timeout(): SetupException {
    return new SetupException({
      statusCode: HttpStatus.GATEWAY_TIMEOUT,
      error: 'Gateway Timeout',
      code: 'timeout',
      message: 'run-all did not answer in time',
    });
  }
}
