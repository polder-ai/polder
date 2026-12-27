/** The errors of the feedback routes, as ApiErrorBody (shared-types). */

import { HttpException } from '@nestjs/common';
import type { ApiErrorBody } from '@polder-ai/shared-types';

function error(body: ApiErrorBody): HttpException {
  return new HttpException(body, body.statusCode);
}

export const feedbackDisabled = (): HttpException =>
  error({ statusCode: 404, code: 'feedback_disabled', message: 'Feedback is turned off.' });

export const feedbackNotFound = (): HttpException =>
  error({ statusCode: 404, code: 'feedback_message_not_found', message: 'Answer not found.' });

/** 400 `invalid_request`; `field` names what is wrong, never its value. */
export const feedbackInvalid = (field: string, message: string): HttpException =>
  error({ statusCode: 400, code: 'invalid_request', field, message });
