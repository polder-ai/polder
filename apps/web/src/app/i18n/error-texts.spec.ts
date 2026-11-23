/**
 * API message codes → translation keys under `errors.*`.
 */

import { HttpErrorResponse } from '@angular/common/http';

import { AccessDeniedError } from '../services/access.util';
import {
  adminErrorKey,
  answerCodeKey,
  authCallbackErrorKey,
  bodyCode,
  errorText,
  httpErrorText,
  sessionErrorKey,
  streamErrorText,
} from './error-texts';

describe('error texts', () => {
  it('maps an ApiErrorBody code to errors.api.<code>, whatever the status', () => {
    expect(httpErrorText(404, { statusCode: 404, code: 'thread_not_found', message: 'x' })).toEqual(
      {
        key: 'errors.api.thread_not_found',
      },
    );
    expect(httpErrorText(503, { code: 'document_service_unavailable' })).toEqual({
      key: 'errors.api.document_service_unavailable',
    });
    expect(
      httpErrorText(503, { statusCode: 503, code: 'fusion_unavailable', message: 'x' }),
    ).toEqual({ key: 'errors.api.fusion_unavailable' });
  });

  it('maps a policy 403 to its access text and an auth 403 to errors.auth.forbidden.<code>', () => {
    expect(httpErrorText(403, { statusCode: 403, code: 'no_access_role', message: '' })).toEqual({
      key: 'errors.access.no_access_role',
    });
    expect(
      httpErrorText(403, { statusCode: 403, code: 'admin_not_configured', message: '' }),
    ).toEqual({
      key: 'errors.auth.forbidden.admin_not_configured',
    });
  });

  it('maps a 401 to the session text of its code, an unknown one to session_missing', () => {
    expect(httpErrorText(401, { code: 'session_outdated' })).toEqual({
      key: 'errors.auth.session.session_outdated.body',
    });
    expect(httpErrorText(401, null)).toEqual({ key: 'errors.auth.session.session_missing.body' });
    expect(sessionErrorKey('nonsense')).toBe('errors.auth.session.session_missing');
  });

  it('maps 429 rate_limited, a code-less 413, the network and server errors', () => {
    expect(httpErrorText(429, { code: 'rate_limited' })).toEqual({ key: 'errors.rate_limited' });
    expect(httpErrorText(413, null)).toEqual({ key: 'errors.api.document_too_large' });
    expect(httpErrorText(0, null)).toEqual({ key: 'errors.network' });
    expect(httpErrorText(502, 'Bad gateway')).toEqual({ key: 'errors.server' });
    expect(httpErrorText(418, null)).toEqual({ key: 'errors.unknown' });
  });

  it('reads any thrown error', () => {
    expect(
      errorText(new HttpErrorResponse({ status: 429, error: { code: 'rate_limited' } })),
    ).toEqual({
      key: 'errors.rate_limited',
    });
    expect(errorText({ status: 404, body: { code: 'media_not_found' } })).toEqual({
      key: 'errors.api.media_not_found',
    });
    expect(errorText(new TypeError('Failed to fetch'))).toEqual({ key: 'errors.network' });
    expect(errorText(new Error('boom'))).toEqual({ key: 'errors.unknown' });
    expect(
      errorText(
        new AccessDeniedError({ statusCode: 403, code: 'feature_not_granted', message: '' }),
      ),
    ).toEqual({ key: 'errors.access.feature_not_granted_any' });
  });

  it('maps the callback, stream, answer and admin codes', () => {
    expect(authCallbackErrorKey('cancelled')).toBe('errors.auth.callback.cancelled');
    expect(authCallbackErrorKey('<b>x</b>')).toBe('errors.auth.callback.failed');
    expect(streamErrorText('fusion_unavailable')).toEqual({
      key: 'errors.stream.fusion_unavailable',
    });
    expect(streamErrorText(undefined)).toEqual({ key: 'errors.stream.stream_failed' });
    expect(answerCodeKey('no_results')).toBe('errors.answer.no_results');
    expect(answerCodeKey('identity')).toBe('errors.answer.identity');
    expect(adminErrorKey('duplicate')).toBe('errors.admin.duplicate');
    expect(bodyCode({ code: 7 })).toBeNull();
  });
});
