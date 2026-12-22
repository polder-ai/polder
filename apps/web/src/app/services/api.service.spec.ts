/**
 * Unit tests for `ApiService`.
 *
 * Validates:
 *   - GET /healthz hits the configured base URL
 *   - POST /api/ask sets a `X-Request-ID` header (uuid-shaped)
 *   - capabilities call returns the parsed body
 *   - a policy 403 becomes a typed AccessDeniedError, from the
 *     streams (body read from the non-2xx answer) and from the specials
 *     calls, and is reported so the capabilities load again; any other
 *     non-2xx keeps its generic error
 */

import { provideHttpClient, withInterceptors, withXhr } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { TestBed } from '@angular/core/testing';
import { firstValueFrom, lastValueFrom, toArray } from 'rxjs';
import type {
  AccessDeniedBody,
  AskRequest,
  AskResponse,
  CapabilitiesResponse,
  HealthResponse,
} from '@polder-ai/shared-types';

import { environment } from '../../environments/environment';
import { apiInterceptor } from '../http/api-transport';
import { ACCESS_DENIALS, AccessDeniedError } from './access.util';
import { ApiService, StreamHttpError } from './api.service';

function sseStreamFromChunks(chunks: string[]): ReadableStream<Uint8Array> {
  const encoder = new TextEncoder();
  let i = 0;
  return new ReadableStream<Uint8Array>({
    pull(controller) {
      if (i >= chunks.length) {
        controller.close();
        return;
      }
      controller.enqueue(encoder.encode(chunks[i]!));
      i += 1;
    },
  });
}

describe('ApiService', () => {
  let service: ApiService;
  let http: HttpTestingController;

  beforeEach(() => {
    localStorage.setItem('polder.uid', 'uid-test');
    TestBed.configureTestingModule({
      providers: [
        ApiService,
        provideHttpClient(withXhr(), withInterceptors([apiInterceptor])),
        provideHttpClientTesting(),
      ],
    });
    service = TestBed.inject(ApiService);
    http = TestBed.inject(HttpTestingController);
    // IdentityService bootstraps a whoami call on construction; consume it so
    // it doesn't pollute later expectOne() assertions.
    const whoami = http.expectOne(`${environment.apiBaseUrl}/api/whoami`);
    whoami.flush({ userId: 'uid-test', newIdentity: false });
  });

  afterEach(() => {
    http.verify();
    localStorage.removeItem('polder.uid');
    // Puts the real fetch back after the SSE tests.
    vi.restoreAllMocks();
  });

  it('hits the configured base URL for /healthz', () => {
    const expected: HealthResponse = { status: 'ok', service: 'api', version: '0.0.1' };

    service.health().subscribe((res) => expect(res).toEqual(expected));

    const req = http.expectOne(`${environment.apiBaseUrl}/healthz`);
    expect(req.request.method).toBe('GET');
    req.flush(expected);
  });

  it('GETs the topics for the example questions from /api/suggestions', () => {
    const answer = { topics: [{ source: 'jira', name: 'Website' }] };
    let got: unknown;
    service.getSuggestions().subscribe((res) => (got = res));
    const req = http.expectOne(`${environment.apiBaseUrl}/api/suggestions`);
    expect(req.request.method).toBe('GET');
    req.flush(answer);
    expect(got).toEqual(answer);
  });

  it('POSTs /api/ask with X-Request-ID header set', () => {
    const reqBody: AskRequest = { question: 'hi' };
    const resBody: AskResponse = {
      answer: 'hello',
      citations: [],
      snippets: [],
      meta: {
        requestId: 'r-1',
        durationMs: 12,
        agentLatencies: {},
        fusionLatencyMs: 4,
      },
    };

    service.ask(reqBody).subscribe((res) => expect(res).toEqual(resBody));

    const req = http.expectOne(`${environment.apiBaseUrl}/api/ask`);
    expect(req.request.method).toBe('POST');
    expect(req.request.body).toEqual(reqBody);

    const reqId = req.request.headers.get('X-Request-ID');
    expect(reqId).toBeTruthy();
    expect(reqId!.length).toBeGreaterThan(0);

    req.flush(resBody);
  });

  it('streamChat parses SSE chunks and emits events in order', async () => {
    const events = [
      `data: ${JSON.stringify({ type: 'phase', phase: 'gateway.start' })}\n\n`,
      `data: ${JSON.stringify({ type: 'token', text: 'hi' })}\n\n`,
      `data: ${JSON.stringify({
        type: 'done',
        citations: [],
        snippets: [],
        meta: { requestId: 'r', durationMs: 0, agentLatencies: {}, fusionLatencyMs: 0 },
      })}\n\n`,
    ];

    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockImplementation(
      async () =>
        new Response(sseStreamFromChunks(events), {
          status: 200,
          headers: { 'Content-Type': 'text/event-stream' },
        }),
    );

    const ac = new AbortController();
    const seen = await lastValueFrom(
      service.streamChat({ question: 'hi' }, ac.signal).pipe(toArray()),
    );
    expect(fetchSpy).toHaveBeenCalled();
    expect(seen.length).toBe(3);
    expect(seen[0]!.type).toBe('phase');
    expect(seen[1]!.type).toBe('token');
    expect(seen[2]!.type).toBe('done');
  });

  it('streamChat aborts the underlying fetch when the consumer unsubscribes', async () => {
    // Resolves with the signal the stream hands to fetch(), so the test waits
    // for the request itself instead of for a timer.
    let fetchCalled!: (signal: AbortSignal) => void;
    const fetchSignal = new Promise<AbortSignal>((resolve) => (fetchCalled = resolve));
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (_url, init) => {
      const sig = (init as RequestInit).signal as AbortSignal;
      fetchCalled(sig);
      // No chunks; like a real response body, it fails once the request aborts.
      const stream = new ReadableStream<Uint8Array>({
        start: (controller) => {
          sig.addEventListener('abort', () => controller.error(sig.reason));
        },
      });
      return new Response(stream, { status: 200 });
    });

    const sub = service.streamChat({ question: 'q' }, new AbortController().signal).subscribe();
    const signal = await fetchSignal;
    expect(signal.aborted).toBe(false);

    sub.unsubscribe();

    // The teardown aborts synchronously.
    expect(signal.aborted).toBe(true);
  });

  it('injects the X-User-Id header from IdentityService on /api/ask', () => {
    service.ask({ question: 'hi' }).subscribe();
    const req = http.expectOne(`${environment.apiBaseUrl}/api/ask`);
    expect(req.request.headers.get('X-User-Id')).toBe('uid-test');
    req.flush({} as never);
  });

  it('exposes thread CRUD endpoints', () => {
    service.listThreads().subscribe();
    http.expectOne(`${environment.apiBaseUrl}/api/threads`).flush({ threads: [] });

    service.createThread({ title: 'foo' }).subscribe();
    const create = http.expectOne(`${environment.apiBaseUrl}/api/threads`);
    expect(create.request.method).toBe('POST');
    expect(create.request.body).toEqual({ title: 'foo' });
    create.flush({
      thread: { id: 't1', title: 'foo', createdAt: 0, updatedAt: 0, messageCount: 0 },
    });

    service.renameThread('t1', { title: 'bar' }).subscribe();
    const rename = http.expectOne(`${environment.apiBaseUrl}/api/threads/t1`);
    expect(rename.request.method).toBe('PATCH');
    rename.flush({ id: 't1', title: 'bar', createdAt: 0, updatedAt: 0, messageCount: 0 });

    service.deleteThread('t1').subscribe();
    const del = http.expectOne(`${environment.apiBaseUrl}/api/threads/t1`);
    expect(del.request.method).toBe('DELETE');
    del.flush(null);
  });

  it('returns the parsed capabilities payload', () => {
    const caps: CapabilitiesResponse = {
      access: {
        basis: 'default',
        roles: [],
        sources: ['filesystem'],
        features: { localChat: true, documents: true },
        unavailable: [],
      },
    };

    service.getCapabilities().subscribe((res) => expect(res).toEqual(caps));

    const req = http.expectOne(`${environment.apiBaseUrl}/api/config/capabilities`);
    expect(req.request.method).toBe('GET');
    req.flush(caps);
  });

  describe('policy 403s', () => {
    const DENIED: AccessDeniedBody = {
      statusCode: 403,
      code: 'feature_not_granted',
      message: 'Your role does not grant local questions.',
      feature: 'localChat',
    };

    function answerStreamWith(status: number, body: string): void {
      vi.spyOn(globalThis, 'fetch').mockImplementation(
        async () => new Response(body, { status, headers: { 'Content-Type': 'application/json' } }),
      );
    }

    async function streamError(): Promise<unknown> {
      return lastValueFrom(
        service.streamChat({ question: 'q' }, new AbortController().signal),
      ).then(
        () => {
          throw new Error('the stream should have failed');
        },
        (err: unknown) => err,
      );
    }

    it('reads the body of a 403 stream answer and throws a typed AccessDeniedError', async () => {
      answerStreamWith(403, JSON.stringify(DENIED));

      const err = await streamError();

      expect(err).toBeInstanceOf(AccessDeniedError);
      expect((err as AccessDeniedError).body).toEqual(DENIED);
      // Reported, so the capabilities load again.
      expect(TestBed.inject(ACCESS_DENIALS)()).toEqual({ seq: 1, body: DENIED });
    });

    it('keeps the generic error for a 403 without a policy code and for other statuses', async () => {
      answerStreamWith(403, JSON.stringify({ statusCode: 403, message: 'Forbidden resource' }));
      const forbidden = await streamError();
      expect(forbidden).toBeInstanceOf(StreamHttpError);
      expect((forbidden as Error).message).toBe('stream http 403');

      vi.restoreAllMocks();
      answerStreamWith(500, 'not json');
      const failed = await streamError();
      expect((failed as Error).message).toBe('stream http 500');
      expect((failed as StreamHttpError).body).toBeNull();

      expect(TestBed.inject(ACCESS_DENIALS)()).toBeNull();
    });

    it('turns a policy 403 on ask() into an AccessDeniedError', async () => {
      const asked = firstValueFrom(service.ask({ question: 'q' })).catch((err: unknown) => err);
      http
        .expectOne(`${environment.apiBaseUrl}/api/ask`)
        .flush(DENIED, { status: 403, statusText: 'Forbidden' });

      const err = await asked;
      expect(err).toBeInstanceOf(AccessDeniedError);
      expect((err as AccessDeniedError).body.feature).toBe('localChat');
      expect(TestBed.inject(ACCESS_DENIALS)()?.seq).toBe(1);
    });
  });
});
