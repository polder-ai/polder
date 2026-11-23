/**
 * Unit tests for the truncateForLog/isDebugEnabled helpers and the redaction paths.
 *
 * Logging rule: INFO logs may not carry more than 80 chars of any free-text field (prompts,
 * snippet text, answers). This file pins the truncation contract so a regression is caught at
 * build time.
 */

import pino from 'pino';

import {
  LOG_REDACT_CENSOR,
  LOG_REDACT_PATHS,
  LOG_TRUNCATION_LIMIT,
  LOG_TRUNCATION_SUFFIX,
  isDebugEnabled,
  logLevelFromEnv,
  hasSecretQuery,
  redactRequestForLog,
  redactResponseForLog,
  redactUrlSecrets,
  truncateForLog,
} from './log-redact';

describe('truncateForLog', () => {
  it('returns the input unchanged when below the limit', () => {
    expect(truncateForLog('hello world')).toBe('hello world');
  });

  it('truncates anything longer than 80 chars and appends ...', () => {
    const long = 'a'.repeat(200);
    const out = truncateForLog(long);
    expect(out.length).toBe(LOG_TRUNCATION_LIMIT + LOG_TRUNCATION_SUFFIX.length);
    expect(out.endsWith(LOG_TRUNCATION_SUFFIX)).toBe(true);
  });

  it('flattens newlines and trims surrounding whitespace', () => {
    expect(truncateForLog('  hello\n\tworld  ')).toBe('hello world');
  });

  it('handles undefined/null without throwing', () => {
    expect(truncateForLog(undefined)).toBe('');
    expect(truncateForLog(null)).toBe('');
  });

  it('respects a caller-provided limit', () => {
    expect(truncateForLog('abcdefghij', 4)).toBe('abcd...');
  });
});

describe('isDebugEnabled / logLevelFromEnv', () => {
  const ORIGINAL_LEVEL = process.env['POLDER_LOG_LEVEL'];
  const ORIGINAL_UNPREFIXED = process.env['LOG_LEVEL'];

  afterEach(() => {
    if (ORIGINAL_LEVEL === undefined) delete process.env['POLDER_LOG_LEVEL'];
    else process.env['POLDER_LOG_LEVEL'] = ORIGINAL_LEVEL;
    if (ORIGINAL_UNPREFIXED === undefined) delete process.env['LOG_LEVEL'];
    else process.env['LOG_LEVEL'] = ORIGINAL_UNPREFIXED;
  });

  it('returns false when POLDER_LOG_LEVEL is not set', () => {
    delete process.env['POLDER_LOG_LEVEL'];
    expect(isDebugEnabled()).toBe(false);
  });

  it.each(['debug', 'trace', ' DEBUG '])('returns true when POLDER_LOG_LEVEL=%p', (level) => {
    process.env['POLDER_LOG_LEVEL'] = level;
    expect(isDebugEnabled()).toBe(true);
  });

  it('ignores the unprefixed LOG_LEVEL: every variable carries the POLDER_ prefix', () => {
    delete process.env['POLDER_LOG_LEVEL'];
    process.env['LOG_LEVEL'] = 'trace';
    expect(isDebugEnabled()).toBe(false);
    expect(logLevelFromEnv()).toBeUndefined();
  });

  it('returns false for INFO/WARN levels', () => {
    process.env['POLDER_LOG_LEVEL'] = 'info';
    expect(isDebugEnabled()).toBe(false);
  });

  it('normalizes the level and treats an empty value as unset', () => {
    expect(logLevelFromEnv({ POLDER_LOG_LEVEL: ' Warn ' })).toBe('warn');
    expect(logLevelFromEnv({ POLDER_LOG_LEVEL: '' })).toBeUndefined();
  });
});

/**
 * These tests drive a REAL pino instance rather than asserting on
 * the contents of LOG_REDACT_PATHS. Asserting that the array "contains
 * req.headers.cookie" would stay green even if the paths were never wired into
 * the logger, which is exactly the regression worth catching: the leak is the
 * absence of the `redact` option, not the absence of the constant.
 */
describe('redactUrlSecrets', () => {
  it('drops the whole query of the admin sign-in path, in any spelling', () => {
    for (const url of [
      '/admin/claim?code=v1.1.n.mac',
      '/admin/claim/?token=x&other=1',
      '/ADMIN/Claim?code=x',
      '/admin/%63laim?code=x',
      'https://127.0.0.1:3000/admin/claim?code=x',
    ]) {
      const out = redactUrlSecrets(url) ?? '';
      expect(out.endsWith('?[redacted]')).toBe(true);
      expect(out).not.toMatch(/code=|token=|v1\./);
    }
  });

  it('censors token and code by their decoded name elsewhere, keeps the rest', () => {
    expect(redactUrlSecrets('/api/x?a=1&token=s3cret&b=2#f')).toBe(
      '/api/x?a=1&token=[redacted]&b=2#f',
    );
    expect(redactUrlSecrets('/api/auth/callback?code=AUTHCODE&state=s')).toBe(
      '/api/auth/callback?code=[redacted]&state=s',
    );
    expect(redactUrlSecrets('/x?%74oken=s3cret')).toBe('/x?%74oken=[redacted]');
    expect(redactUrlSecrets('/x?%2574oken=s3cret')).toBe('/x?%2574oken=[redacted]');
    expect(redactUrlSecrets('https://h.example.test/x?code=c#y')).toBe(
      'https://h.example.test/x?code=[redacted]#y',
    );
  });

  it('compares names exactly: other names and cases stay', () => {
    expect(redactUrlSecrets('/api/threads?limit=20')).toBe('/api/threads?limit=20');
    expect(redactUrlSecrets('/api/x?mytoken=1&TOKEN=2&codes=3')).toBe(
      '/api/x?mytoken=1&TOKEN=2&codes=3',
    );
    expect(redactUrlSecrets('/api/x')).toBe('/api/x');
    expect(redactUrlSecrets(undefined)).toBeUndefined();
  });
});

describe('hasSecretQuery / redactRequestForLog / redactResponseForLog', () => {
  it('finds a secret parameter by its decoded name', () => {
    expect(hasSecretQuery('/x?a=1&%63ode=2')).toBe(true);
    expect(hasSecretQuery('/x?a=1')).toBe(false);
  });

  it('drops the parsed query of the sign-in path and censors a Location', () => {
    const req = redactRequestForLog({
      url: '/admin/claim?code=SECRETCODE',
      query: { code: 'SECRETCODE' },
    });
    expect(JSON.stringify(req)).not.toContain('SECRETCODE');
    const res = redactResponseForLog({
      statusCode: 301,
      headers: { location: 'https://127.0.0.1:3000/admin/claim?code=SECRETCODE' },
    });
    expect(JSON.stringify(res)).not.toContain('SECRETCODE');
    expect(redactResponseForLog({ statusCode: 200 })).toEqual({ statusCode: 200 });
  });
});

describe('LOG_REDACT_PATHS wired into a real pino instance', () => {
  function capture(obj: Record<string, unknown>): string {
    const lines: string[] = [];
    const logger = pino(
      { redact: { paths: [...LOG_REDACT_PATHS], censor: LOG_REDACT_CENSOR } },
      {
        write: (chunk: string) => {
          lines.push(chunk);
        },
      },
    );
    logger.info(obj, 'request completed');
    return lines.join('\n');
  }

  it('keeps the polder_session JWT out of the request log line', () => {
    const out = capture({
      req: {
        method: 'POST',
        url: '/api/chat/stream',
        headers: {
          cookie: 'polder_session=eyJhbGciOiJIUzI1NiJ9.SUPERSECRETPAYLOAD.SIGVALUE; polder_uid=u-1',
          'user-agent': 'jest-agent',
        },
      },
    });
    expect(out).not.toContain('SUPERSECRETPAYLOAD');
    expect(out).not.toContain('polder_session=');
    expect(out).toContain(LOG_REDACT_CENSOR);
    // Redaction must not blind the log: non-secret fields still have to land.
    expect(out).toContain('/api/chat/stream');
    expect(out).toContain('jest-agent');
  });

  it('keeps codes and tokens out of the request log line', () => {
    const out = capture({
      req: {
        method: 'GET',
        url: redactUrlSecrets('/api/auth/callback?code=AUTHCODEVALUE'),
        query: { code: 'AUTHCODEVALUE', token: 'TOKENVALUE' },
      },
    });
    expect(out).not.toContain('AUTHCODEVALUE');
    expect(out).not.toContain('TOKENVALUE');
  });

  it('keeps the Set-Cookie session header out of the login response log line', () => {
    const out = capture({
      res: {
        statusCode: 302,
        headers: {
          'set-cookie': 'polder_session=eyJhbGciOi.MINTEDSESSION.SIG; HttpOnly; Secure',
          location: '/',
        },
      },
    });
    expect(out).not.toContain('MINTEDSESSION');
    expect(out).toContain(LOG_REDACT_CENSOR);
    expect(out).toContain('/');
  });

  it('keeps an Authorization bearer token out of the request log line', () => {
    const out = capture({
      req: { headers: { authorization: 'Bearer LEAKEDTOKEN' } },
    });
    expect(out).not.toContain('LEAKEDTOKEN');
    expect(out).toContain(LOG_REDACT_CENSOR);
  });

  it('keeps X-User-Id (the anonymous identity) out of the request log line', () => {
    const out = capture({
      req: {
        url: '/api/threads',
        headers: { 'x-user-id': 'ANON-UUID-1234', 'user-agent': 'jest-agent' },
      },
    });
    expect(out).not.toContain('ANON-UUID-1234');
    expect(out).toContain(LOG_REDACT_CENSOR);
    expect(out).toContain('jest-agent');
  });

  it('keeps a Proxy-Authorization credential out of the request log line', () => {
    const out = capture({
      req: { headers: { 'proxy-authorization': 'Basic PROXYSECRET' } },
    });
    expect(out).not.toContain('PROXYSECRET');
    expect(out).toContain(LOG_REDACT_CENSOR);
  });

  it('keeps an API key carried on an HTTP client error out of the log line', () => {
    const out = capture({
      err: {
        name: 'AuthenticationError',
        message: 'invalid x-api-key',
        config: { headers: { 'x-api-key': 'PROVIDERKEY' } },
        request: { headers: { authorization: 'Bearer PROVIDERKEY2' } },
      },
    });
    expect(out).not.toContain('PROVIDERKEY');
    expect(out).not.toContain('PROVIDERKEY2');
    expect(out).toContain(LOG_REDACT_CENSOR);
  });
});
