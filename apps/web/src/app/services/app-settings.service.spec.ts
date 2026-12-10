/**
 * Spec for `AppSettingsService`: GET/PUT /api/settings through the API fetch
 * (cookies included, so the admin cookie travels), and the error texts: the
 * settings codes with their per-key reasons, the auth codes, the network.
 * `fetch` is replaced for the duration of each test; nothing leaves the test.
 */

import { TestBed } from '@angular/core/testing';

import { environment } from '../../environments/environment';
import {
  AppSettingsError,
  AppSettingsService,
  settingFieldError,
  settingFieldErrors,
} from './app-settings.service';

const URL = `${environment.apiBaseUrl}/api/settings`;

describe('AppSettingsService', () => {
  let originalFetch: typeof fetch;
  let calls: { url: string; init: RequestInit }[];

  function answer(status: number, body: unknown): void {
    globalThis.fetch = (async (input: RequestInfo | URL, init: RequestInit = {}) => {
      calls.push({ url: String(input), init });
      return new Response(JSON.stringify(body), {
        status,
        headers: { 'Content-Type': 'application/json' },
      });
    }) as typeof fetch;
  }

  async function failure(run: Promise<unknown>): Promise<AppSettingsError> {
    try {
      await run;
    } catch (err) {
      if (err instanceof AppSettingsError) return err;
      throw err;
    }
    throw new Error('expected an AppSettingsError');
  }

  beforeEach(() => {
    calls = [];
    originalFetch = globalThis.fetch;
  });
  afterEach(() => {
    globalThis.fetch = originalFetch;
  });

  it('PUTs a partial update with the cookies and JSON', async () => {
    answer(200, { settings: {}, overridden: ['language'], locked: false });
    const res = await TestBed.inject(AppSettingsService).update({ language: 'nl' });
    expect(res.overridden).toEqual(['language']);
    expect(calls).toHaveLength(1);
    expect(calls[0]!.url).toBe(URL);
    expect(calls[0]!.init.method).toBe('PUT');
    expect(calls[0]!.init.credentials).toBe('include');
    expect(calls[0]!.init.body).toBe('{"language":"nl"}');
  });

  it('keeps the per-key reasons of a 400 invalid', async () => {
    answer(400, {
      statusCode: 400,
      code: 'invalid',
      message: 'Invalid settings: language',
      fieldErrors: { language: 'must be one of en, nl', bogus: 42 },
    });
    const err = await failure(TestBed.inject(AppSettingsService).update({ language: 'nl' }));
    expect(err.status).toBe(400);
    expect(err.code).toBe('invalid');
    expect(err.text.key).toBe('errors.settings.invalid');
    expect(err.fieldErrors).toEqual({ language: 'must be one of en, nl' });
  });

  it('maps 409 locked and the auth 403s to their texts', async () => {
    answer(409, { statusCode: 409, code: 'locked', message: 'locked' });
    expect((await failure(TestBed.inject(AppSettingsService).get())).text.key).toBe(
      'errors.settings.locked',
    );
    answer(403, { statusCode: 403, code: 'untrusted_request', message: 'x' });
    expect((await failure(TestBed.inject(AppSettingsService).get())).text.key).toBe(
      'errors.auth.forbidden.untrusted_request',
    );
  });

  it('says the server cannot be reached when fetch fails', async () => {
    globalThis.fetch = (async () => {
      throw new TypeError('Failed to fetch');
    }) as typeof fetch;
    const err = await failure(TestBed.inject(AppSettingsService).get());
    expect(err.status).toBe(0);
    expect(err.text.key).toBe('errors.network');
  });

  it('signs out with a POST to /admin/logout, cookies included', async () => {
    globalThis.fetch = (async (input: RequestInfo | URL, init: RequestInit = {}) => {
      calls.push({ url: String(input), init });
      return new Response(null, { status: 204 });
    }) as typeof fetch;
    await TestBed.inject(AppSettingsService).signOut();
    expect(calls[0]!.url).toBe(`${environment.apiBaseUrl}/admin/logout`);
    expect(calls[0]!.init.method).toBe('POST');
    expect(calls[0]!.init.credentials).toBe('include');
  });
});

describe('settingFieldError', () => {
  it.each([
    ['must be 1 to 24 characters, got 0: ""', 'errors.settings.field.length', { max: '24' }],
    ['must be 1 to 60 characters, got 61', 'errors.settings.field.length', { max: '60' }],
    [
      'must start with a letter or digit and contain only letters, digits, spaces and . \' -, got "-"',
      'errors.settings.field.namePattern',
      undefined,
    ],
    [
      'must not contain control, invisible or line-break characters, or < >',
      'errors.settings.field.invisible',
      undefined,
    ],
    ['must not contain {{ or }}', 'errors.settings.field.braces', undefined],
    ['must be a color in the form #rrggbb, got "red"', 'errors.settings.field.color', undefined],
    [
      'fails the WCAG 2.2 AA contrast in the light theme: 2.1:1 text on background (needs 4.5:1)',
      'errors.settings.field.contrast',
      undefined,
    ],
    [
      'must be a whole number of megabytes from 1 to 100',
      'errors.settings.field.fileSize',
      { max: '100' },
    ],
    ['must be one of en, nl', 'errors.settings.field.invalid', undefined],
    ['is not a known setting', 'errors.settings.field.invalid', undefined],
  ])('maps "%s" to %s', (reason, key, params) => {
    expect(settingFieldError(reason)).toEqual(params ? { key, params } : { key });
  });

  it('maps every key of the field errors', () => {
    expect(settingFieldErrors({ language: 'must be one of en, nl' })).toEqual({
      language: { key: 'errors.settings.field.invalid' },
    });
  });
});
