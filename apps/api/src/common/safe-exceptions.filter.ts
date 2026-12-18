/**
 * The gateway's last-resort exception filter: Nest's reply to an error that is not an
 * HttpException, with a log line that holds no request content (#397).
 *
 * Nest's BaseExceptionFilter logs such an error whole (`logger.error(exception)`). nestjs-pino
 * then writes the raw message, which for a SyntaxError quotes the JSON it failed on (an upstream
 * answer), and every enumerable property of the error: a TypeORM QueryFailedError carries the
 * query parameters, which can hold a question, an answer or a thread title. This filter replies
 * the same way and logs the error's name, its message cut short (errorSummary: only the name of
 * a SyntaxError) and the stack frames without the message line.
 *
 * Registered with APP_FILTER in app.module.ts. Route and controller filters (@UseFilters) still
 * come first, and an HttpException is handled exactly as Nest does (Nest does not log those).
 */

import {
  type ArgumentsHost,
  Catch,
  HttpStatus,
  type HttpServer,
  IntrinsicException,
  Logger,
} from '@nestjs/common';
import { type AbstractHttpAdapter, BaseExceptionFilter } from '@nestjs/core';

import { errorSummary } from '../media/error-summary';

/** At most this many stack frames go to the log. */
export const MAX_LOGGED_STACK_FRAMES = 15;

/** The `at …` lines of the error's stack: never its first line, which repeats the message. */
export function stackFrames(err: unknown): string | undefined {
  const stack = typeof err === 'object' && err !== null ? (err as { stack?: unknown }).stack : null;
  if (typeof stack !== 'string') return undefined;
  const frames = stack
    .split('\n')
    .filter((line) => /^\s+at /.test(line))
    .slice(0, MAX_LOGGED_STACK_FRAMES);
  return frames.length > 0 ? frames.join('\n') : undefined;
}

@Catch()
export class SafeExceptionsFilter extends BaseExceptionFilter {
  private readonly logger = new Logger('ExceptionsHandler');

  override handleUnknownError(
    exception: unknown,
    host: ArgumentsHost,
    applicationRef: AbstractHttpAdapter | HttpServer,
  ): void {
    // As BaseExceptionFilter.handleUnknownError: an "http-errors" error keeps its status.
    const httpError = this.isHttpError(exception) ? exception : null;
    const statusCode = httpError?.statusCode ?? HttpStatus.INTERNAL_SERVER_ERROR;
    const body = {
      statusCode,
      message: httpError ? this.getHttpErrorMessage(httpError) : 'Internal server error',
    };
    const response: unknown = host.getArgByIndex(1);
    if (!applicationRef.isHeadersSent(response)) {
      applicationRef.reply(response, body, statusCode);
    } else {
      applicationRef.end(response);
    }
    if (exception instanceof IntrinsicException) return;
    this.logger.error({
      msg: 'unhandled error',
      statusCode,
      error: errorSummary(exception),
      stack: stackFrames(exception),
    });
  }
}
