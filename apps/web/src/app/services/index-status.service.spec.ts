/**
 * Spec for `IndexStatusService`: the fetch() transport to GET /api/index/status (URL, no-store,
 * cookie credentials, gateway headers) and the error mapping: a 401/403 is "forbidden", another
 * HTTP status or a network failure gets the usual text, an answer of the wrong shape is
 * rejected, and an abort stays an AbortError. `fetch` is replaced by a recording stub per test.
 */

import { provideZonelessChangeDetection, signal } from '@angular/core';
import { TestBed } from '@angular/core/testing';
import type { IndexStatusResponse } from '@polder-ai/shared-types';

import { CURRENT_USER_ID } from './identity.service';
import { IndexStatusError, IndexStatusService } from './index-status.service';

const OK: IndexStatusResponse = {
  agent: 'ok',
  status: {
    phase: null,
    filesDone: null,
    filesTotal: null,
    failed: 0,
    roots: [{ key: 'documents', path: '/srv/example/docs' }],
    lastRun: null,
  },
};

describe('IndexStatusService', () => {
  const realFetch = globalThis.fetch;
  let sent: { url: string; init: RequestInit }[];
  let respond: () => Response | Promise<Response>;

  function json(body: unknown, status = 200): Response {
    return new Response(JSON.stringify(body), {
      status,
      headers: { 'Content-Type': 'application/json' },
    });
  }

  function setup(): IndexStatusService {
    sent = [];
    respond = () => json(OK);
    globalThis.fetch = (async (input: RequestInfo | URL, init: RequestInit = {}) => {
      sent.push({ url: String(input), init });
      return respond();
    }) as typeof fetch;
    TestBed.configureTestingModule({
      providers: [
        provideZonelessChangeDetection(),
        { provide: CURRENT_USER_ID, useValue: signal('uid-42') },
      ],
    });
    return TestBed.inject(IndexStatusService);
  }

  afterEach(() => {
    globalThis.fetch = realFetch;
  });

  async function failure(p: Promise<unknown>): Promise<IndexStatusError> {
    const err = await p.then(
      () => null,
      (e: unknown) => e,
    );
    expect(err instanceof IndexStatusError).toBe(true);
    return err as IndexStatusError;
  }

  it('reads /api/index/status with the session cookie, no cache and the gateway headers', async () => {
    const svc = setup();
    expect(await svc.status()).toEqual(OK);
    expect(sent).toHaveLength(1);
    expect(new URL(sent[0]!.url).pathname).toBe('/api/index/status');
    expect(sent[0]!.init.method).toBe('GET');
    expect(sent[0]!.init.cache).toBe('no-store');
    expect(sent[0]!.init.credentials).toBe('include');
    const headers = new Headers(sent[0]!.init.headers);
    expect(headers.get('Accept')).toBe('application/json');
    expect(headers.get('X-User-Id')).toBe('uid-42');
    expect(headers.get('X-Request-ID')?.length).toBeGreaterThan(0);
  });

  it('passes an agent that is unavailable or gave an odd answer on as data', async () => {
    const svc = setup();
    respond = () => json({ agent: 'unavailable', status: null });
    expect(await svc.status()).toEqual({ agent: 'unavailable', status: null });
    respond = () => json({ agent: 'error', status: null });
    expect(await svc.status()).toEqual({ agent: 'error', status: null });
  });

  it('marks a 403 and a 401 as forbidden', async () => {
    const svc = setup();
    respond = () => json({ statusCode: 403, code: 'admin_required' }, 403);
    const denied = await failure(svc.status());
    expect(denied.status).toBe(403);
    expect(denied.forbidden).toBe(true);
    respond = () => json({ statusCode: 401 }, 401);
    expect((await failure(svc.status())).forbidden).toBe(true);
  });

  it('gives another HTTP failure its status text and does not call it forbidden', async () => {
    const svc = setup();
    respond = () => new Response('<html>Bad gateway</html>', { status: 502 });
    const err = await failure(svc.status());
    expect(err.status).toBe(502);
    expect(err.forbidden).toBe(false);
    expect(err.text.key).toBe('errors.server');
  });

  it('maps a network failure to status 0', async () => {
    const svc = setup();
    respond = () => Promise.reject(new TypeError('Failed to fetch'));
    const err = await failure(svc.status());
    expect(err.status).toBe(0);
    expect(err.text.key).toBe('errors.network');
  });

  it('rejects an answer without a known agent state', async () => {
    const svc = setup();
    respond = () => json({ hello: 'world' });
    expect((await failure(svc.status())).text.key).toBe('errors.unknown');
    respond = () => json(null);
    await failure(svc.status());
  });

  it('keeps an abort an AbortError', async () => {
    const svc = setup();
    respond = () => Promise.reject(new DOMException('aborted', 'AbortError'));
    await expect(svc.status(new AbortController().signal)).rejects.toMatchObject({
      name: 'AbortError',
    });
  });
});
