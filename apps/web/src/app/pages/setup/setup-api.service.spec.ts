/**
 * Spec for SetupApiService: the routes and bodies it sends (a download always with
 * `acceptLicenses: []` and `confirmNetwork: true`), and how answers become errors: the setup
 * API's codes with their text and the server's reason as plain text, a 404 without a code as
 * sign-in mode, the usual HTTP texts otherwise. `fetch` is replaced; nothing leaves the test.
 */

import { provideZonelessChangeDetection } from '@angular/core';
import { TestBed } from '@angular/core/testing';
import { SETUP_ERROR_CODES } from '@polder-ai/shared-types';

import { TRANSLATIONS } from '../../../testing/i18n-testing';
import { AVAILABLE_LANGS } from '../../i18n/i18n.config';
import { SetupApiError, SetupApiService, serverText } from './setup-api.service';

interface Call {
  url: string;
  method: string;
  body: unknown;
  headers: Headers;
}

describe('SetupApiService', () => {
  let originalFetch: typeof fetch;
  let calls: Call[];

  function answer(status: number, body: unknown): void {
    globalThis.fetch = (async (input: RequestInfo | URL, init: RequestInit = {}) => {
      calls.push({
        url: String(input),
        method: init.method ?? 'GET',
        body: typeof init.body === 'string' ? JSON.parse(init.body) : init.body,
        headers: new Headers(init.headers),
      });
      return new Response(typeof body === 'string' ? body : JSON.stringify(body), {
        status,
        headers: { 'Content-Type': 'application/json' },
      });
    }) as typeof fetch;
  }

  function service(): SetupApiService {
    TestBed.configureTestingModule({ providers: [provideZonelessChangeDetection()] });
    return TestBed.inject(SetupApiService);
  }

  async function failure(call: Promise<unknown>): Promise<SetupApiError> {
    try {
      await call;
    } catch (err) {
      expect(err).toBeInstanceOf(SetupApiError);
      return err as SetupApiError;
    }
    throw new Error('expected a SetupApiError');
  }

  beforeEach(() => {
    calls = [];
    originalFetch = globalThis.fetch;
  });
  afterEach(() => {
    globalThis.fetch = originalFetch;
  });

  it('downloads with an empty license list and the network confirmation, nothing else', async () => {
    answer(202, { id: 'job-1', kind: 'download-models', state: 'running' });

    const ref = await service().download('cpu-16gb');

    expect(ref.id).toBe('job-1');
    const [call] = calls;
    expect(call?.method).toBe('POST');
    expect(new URL(call!.url).pathname).toBe('/api/setup/models/download');
    expect(call?.body).toEqual({ profileId: 'cpu-16gb', acceptLicenses: [], confirmNetwork: true });
    expect(call?.headers.get('Content-Type')).toBe('application/json');
  });

  it('sends a pack import and a folder with their path', async () => {
    answer(202, { id: 'job-2', kind: 'import-pack', state: 'running' });
    const api = service();

    await api.importPack('cpu-16gb', '/Users/Shared/models.zip');
    await api.folder('/Users/Shared/Documents');

    expect(calls.map((c) => [new URL(c.url).pathname, c.body])).toEqual([
      ['/api/setup/models/import', { profileId: 'cpu-16gb', path: '/Users/Shared/models.zip' }],
      ['/api/setup/folder', { path: '/Users/Shared/Documents' }],
    ]);
  });

  it('posts the bodiless routes without a body', async () => {
    answer(202, { reload: 'started' });
    const api = service();

    await api.finish();
    await api.hardware();
    await api.findPacks();
    await api.cancel('job-1');

    expect(calls.map((c) => [c.method, new URL(c.url).pathname, c.body])).toEqual([
      ['POST', '/api/setup/finish', undefined],
      ['POST', '/api/setup/hardware', undefined],
      ['POST', '/api/setup/models/find-packs', undefined],
      ['POST', '/api/setup/jobs/job-1/cancel', undefined],
    ]);
  });

  it.each([
    [202, 'started'],
    [200, 'already-running'],
  ])('passes the index answer on with its status %i', async (status, index) => {
    answer(status, { index });

    expect(await service().index()).toEqual({ index, status });
  });

  it('sends no body for a plain index, and {retryFailed: true} to retry the failed files', async () => {
    answer(202, { index: 'started', filesToRetry: 4 });
    const api = service();

    await api.index();
    await api.index(undefined, { retryFailed: false });
    const retried = await api.index(undefined, { retryFailed: true });

    expect(calls.map((c) => [c.method, new URL(c.url).pathname, c.body])).toEqual([
      ['POST', '/api/setup/index', undefined],
      ['POST', '/api/setup/index', undefined],
      ['POST', '/api/setup/index', { retryFailed: true }],
    ]);
    expect(retried).toEqual({ index: 'started', filesToRetry: 4, status: 202 });
  });

  it('reads a 404 without a setup code as sign-in mode', async () => {
    answer(404, { statusCode: 404, message: 'Not Found' });

    const err = await failure(service().status());

    expect(err.signIn).toBe(true);
    expect(err.code).toBeNull();
  });

  it('does not read an unknown job as sign-in mode', async () => {
    answer(404, { statusCode: 404, code: 'job_not_found', message: 'No such setup job' });

    const err = await failure(service().job('job-9'));

    expect(err.signIn).toBe(false);
    expect(err.code).toBe('job_not_found');
  });

  it('keeps a 409 busy with its text and the server reason', async () => {
    answer(409, {
      statusCode: 409,
      error: 'Conflict',
      code: 'busy',
      message: 'Polder is set up already; run `python3 tools/setup.py` to change the models',
    });

    const err = await failure(service().download('cpu-16gb'));

    expect(err.text.key).toBe('setup.errors.busy');
    expect(err.serverMessage).toContain('Polder is set up already');
  });

  it('keeps a 409 not_ready with run-all reason', async () => {
    answer(409, { statusCode: 409, code: 'not_ready', message: 'no agent indexes documents' });

    const err = await failure(service().index());

    expect(err.text.key).toBe('setup.errors.not_ready');
    expect(err.serverMessage).toBe('no agent indexes documents');
  });

  it('starts the LibreOffice search without a body, and switches it on or off with the exact body', async () => {
    const api = service();
    answer(202, { id: 'job-2', kind: 'find-libreoffice', state: 'running' });
    await api.findLibreOffice();
    answer(202, { id: 'job-3', kind: 'libreoffice', state: 'running' });
    await api.libreOffice({ enabled: true, path: '/opt/lo/program/soffice' });
    answer(202, { id: 'job-4', kind: 'libreoffice', state: 'running' });
    await api.libreOffice({ enabled: false });
    answer(202, { id: 'job-5', kind: 'ocr', state: 'running' });
    await api.ocr({ enabled: false });

    expect(calls.map((c) => [c.method, new URL(c.url).pathname, c.body])).toEqual([
      ['POST', '/api/setup/libreoffice/find', undefined],
      ['POST', '/api/setup/libreoffice', { enabled: true, path: '/opt/lo/program/soffice' }],
      ['POST', '/api/setup/libreoffice', { enabled: false }],
      ['POST', '/api/setup/ocr', { enabled: false }],
    ]);
  });

  it('keeps the field reasons of an invalid request, strings only', async () => {
    answer(400, {
      statusCode: 400,
      code: 'invalid',
      message: 'Invalid setup request: path',
      fieldErrors: { path: 'must be an absolute path', other: 3 },
    });

    const err = await failure(service().folder('docs'));

    expect(err.fieldErrors).toEqual({ path: 'must be an absolute path' });
  });

  it('falls back to the HTTP texts without a setup code', async () => {
    answer(429, { statusCode: 429, message: 'Too Many Requests' });
    expect((await failure(service().status())).text.key).toBe('errors.rate_limited');
  });

  it('reports a gateway it cannot reach as a network error', async () => {
    globalThis.fetch = (async () => {
      throw new TypeError('Failed to fetch');
    }) as typeof fetch;

    const err = await failure(service().status());

    expect(err.status).toBe(0);
    expect(err.text.key).toBe('errors.network');
  });

  it('passes an abort on as it is', async () => {
    globalThis.fetch = (async () => {
      throw new DOMException('aborted', 'AbortError');
    }) as typeof fetch;

    await expect(service().status()).rejects.toMatchObject({ name: 'AbortError' });
  });
});

describe('serverText', () => {
  it('strips control characters and caps the length', () => {
    expect(serverText('line one\nline\u001b[31m two')).toBe('line one line [31m two');
    expect(serverText('x'.repeat(2_000))?.length).toBe(500);
    expect(serverText('  ')).toBeNull();
    expect(serverText(42)).toBeNull();
  });
});

describe('setup error texts', () => {
  it('has a text for every setup error code in every language', () => {
    for (const lang of AVAILABLE_LANGS) {
      const errors = (TRANSLATIONS[lang]['setup'] as { errors: Record<string, string> }).errors;
      expect(Object.keys(errors).sort(), lang).toEqual([...SETUP_ERROR_CODES].sort());
    }
  });
});
