/**
 * Thin HttpClient wrapper for the Polder NestJS gateway.
 *
 * Every call carries a per-call `X-Request-ID` (uuid v4, echoed back via
 * `meta.requestId` on `/api/ask`), the `X-User-Id` of {@link IdentityService}
 * and the cookies. Those are added in one place, the API transport
 * (`http/api-transport.ts`): its interceptor for the HttpClient calls here,
 * its fetch helper for the SSE streams.
 *
 * Roles and permissions: the routes a role gates answer a refused request with a 403 whose JSON body carries a
 * `code` (AccessDeniedBody). Those calls here fail with a typed
 * {@link AccessDeniedError} instead of a generic error, and report the
 * denial (ACCESS_DENIALS), so the capabilities load again and the UI adapts.
 * The streams read the body of every non-2xx answer for this; a streaming
 * route sends its 403 before any SSE header.
 */

import { HttpClient, HttpErrorResponse } from '@angular/common/http';
import { Service, inject } from '@angular/core';
import { Observable, type OperatorFunction, catchError, throwError } from 'rxjs';
import {
  PROJECT_UPLOAD_FIELD,
  type AccessDeniedBody,
  type AskRequest,
  type AskResponse,
  type CapabilitiesResponse,
  type CommandsResponse,
  type CreateThreadRequest,
  type CreateThreadResponse,
  type CreateUploadResponse,
  type HealthResponse,
  type IncognitoAskRequest,
  type IncognitoSessionResponse,
  type ListThreadsResponse,
  type RenameThreadRequest,
  type StreamEvent,
  type SuggestionsResponse,
  type Thread,
  type ThreadDetailResponse,
} from '@polder-ai/shared-types';

import { environment } from '../../environments/environment';
import { injectApiFetch } from '../http/api-transport';
import { AccessDeniedError, accessDeniedBody, injectReportAccessDenied } from './access.util';
import { IdentityService } from './identity.service';

/**
 * A non-2xx answer of a stream route that is not a policy 403. The message
 * stays `stream http <status>`, as before the body was read.
 */
export class StreamHttpError extends Error {
  constructor(
    readonly status: number,
    /** The parsed JSON body, or null when there was none. */
    readonly body: unknown,
  ) {
    super(`stream http ${status}`);
    this.name = 'StreamHttpError';
  }
}

@Service()
export class ApiService {
  private readonly http = inject(HttpClient);
  private readonly apiFetch = injectApiFetch();
  // Side-effect: instantiates IdentityService, whose whoami bootstrap settles
  // the identity cookie as soon as the API is in use.
  private readonly _identity = inject(IdentityService);
  private readonly baseUrl = environment.apiBaseUrl;
  private readonly reportAccessDenied = injectReportAccessDenied();

  ask(req: AskRequest): Observable<AskResponse> {
    return this.http
      .post<AskResponse>(`${this.baseUrl}/api/ask`, req)
      .pipe(this.policyErrors<AskResponse>());
  }

  getCapabilities(): Observable<CapabilitiesResponse> {
    return this.http.get<CapabilitiesResponse>(`${this.baseUrl}/api/config/capabilities`);
  }

  /** GET /api/suggestions: what the example questions of the start screen can be about. */
  getSuggestions(): Observable<SuggestionsResponse> {
    return this.http.get<SuggestionsResponse>(`${this.baseUrl}/api/suggestions`);
  }

  /** GET /api/commands: the `@` sources and `/` actions of the chat box, for this user (#480). */
  getCommands(): Observable<CommandsResponse> {
    return this.http.get<CommandsResponse>(`${this.baseUrl}/api/commands`);
  }

  health(): Observable<HealthResponse> {
    return this.http.get<HealthResponse>(`${this.baseUrl}/healthz`);
  }

  /* ----------------------------------------------------------- threads */

  listThreads(): Observable<ListThreadsResponse> {
    return this.http.get<ListThreadsResponse>(`${this.baseUrl}/api/threads`);
  }

  getThread(id: string): Observable<ThreadDetailResponse> {
    return this.http.get<ThreadDetailResponse>(
      `${this.baseUrl}/api/threads/${encodeURIComponent(id)}`,
    );
  }

  createThread(body: CreateThreadRequest = {}): Observable<CreateThreadResponse> {
    return this.http.post<CreateThreadResponse>(`${this.baseUrl}/api/threads`, body);
  }

  renameThread(id: string, body: RenameThreadRequest): Observable<Thread> {
    return this.http.patch<Thread>(`${this.baseUrl}/api/threads/${encodeURIComponent(id)}`, body);
  }

  deleteThread(id: string): Observable<void> {
    return this.http.delete<void>(`${this.baseUrl}/api/threads/${encodeURIComponent(id)}`);
  }

  /**
   * Streams `/api/chat/stream` as a sequence of SSE events.
   *
   * Uses `fetch()` (not `EventSource`) because the gateway requires a POST
   * body with the question + per-call X-Request-ID header. Tear-down aborts
   * the underlying fetch so the gateway can release downstream resources.
   *
   * SSE framing: each event is `data: <json>\n\n`. We split on the blank-line
   * boundary, strip the `data: ` prefix, and JSON-parse each chunk.
   */
  streamChat(req: AskRequest, signal: AbortSignal): Observable<StreamEvent> {
    return this.streamSse(`${this.baseUrl}/api/chat/stream`, req, signal);
  }

  // ------------------------------------------------- incognito (ADR 0020, #252)

  /** POST /api/incognito/sessions: a new incognito session (201). */
  createIncognitoSession(): Observable<IncognitoSessionResponse> {
    return this.http
      .post<IncognitoSessionResponse>(this.incognitoUrl(), {})
      .pipe(this.policyErrors<IncognitoSessionResponse>());
  }

  /** GET /api/incognito/sessions/:sid: the session and its files. */
  getIncognitoSession(sid: string): Observable<IncognitoSessionResponse> {
    return this.http.get<IncognitoSessionResponse>(this.incognitoUrl(sid));
  }

  /** POST /api/incognito/sessions/:sid/heartbeat: the page that holds the session is still open. */
  incognitoHeartbeat(sid: string): Observable<IncognitoSessionResponse> {
    return this.http.post<IncognitoSessionResponse>(`${this.incognitoUrl(sid)}/heartbeat`, {});
  }

  /** POST /api/incognito/sessions/:sid/uploads (multipart): one file into the session (202). */
  uploadIncognitoFile(sid: string, file: File): Observable<CreateUploadResponse> {
    const form = new FormData();
    form.append(PROJECT_UPLOAD_FIELD, file, file.name);
    return this.http
      .post<CreateUploadResponse>(`${this.incognitoUrl(sid)}/uploads`, form)
      .pipe(this.policyErrors<CreateUploadResponse>());
  }

  /** DELETE /api/incognito/sessions/:sid/uploads/:id: deletes one of the session's files. */
  removeIncognitoFile(sid: string, id: string): Observable<IncognitoSessionResponse> {
    return this.http.delete<IncognitoSessionResponse>(
      `${this.incognitoUrl(sid)}/uploads/${encodeURIComponent(id)}`,
    );
  }

  /** DELETE /api/incognito/sessions/:sid: ends the session; its questions and files are deleted. */
  endIncognitoSession(sid: string): Observable<void> {
    return this.http.delete<void>(this.incognitoUrl(sid));
  }

  /** URL of POST …/:sid/end, for the `pagehide` beacon (a beacon cannot send DELETE). */
  incognitoEndBeaconUrl(sid: string): string {
    return `${this.incognitoUrl(sid)}/end`;
  }

  /**
   * POST /api/incognito/sessions/:sid/chat/stream: a question in the session. The body
   * carries the question, and the pick of the session's files: no thread, no project,
   * nothing that is saved.
   */
  streamIncognitoChat(
    sid: string,
    req: IncognitoAskRequest,
    signal: AbortSignal,
  ): Observable<StreamEvent> {
    return this.streamSse(`${this.incognitoUrl(sid)}/chat/stream`, req, signal);
  }

  private incognitoUrl(sid?: string): string {
    const base = `${this.baseUrl}/api/incognito/sessions`;
    return sid === undefined ? base : `${base}/${encodeURIComponent(sid)}`;
  }

  /** SSE-via-fetch transport of `streamChat`: framing, headers and abort tear-down. */
  private streamSse(url: string, body: unknown, signal: AbortSignal): Observable<StreamEvent> {
    return new Observable<StreamEvent>((subscriber) => {
      const ac = new AbortController();
      // Forward external aborts to our internal controller and vice versa.
      const onExternalAbort = () => ac.abort();
      if (signal.aborted) {
        ac.abort();
      } else {
        signal.addEventListener('abort', onExternalAbort);
      }

      (async () => {
        try {
          const res = await this.apiFetch(url, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json', Accept: 'text/event-stream' },
            body: JSON.stringify(body),
            signal: ac.signal,
          });
          if (!res.ok) {
            subscriber.error(this.httpFailure(res.status, await readJsonBody(res)));
            return;
          }
          if (!res.body) {
            subscriber.error(new StreamHttpError(res.status, null));
            return;
          }
          const reader = res.body.getReader();
          const decoder = new TextDecoder();
          let buffer = '';
          // Read the body and frame-split on the SSE event boundary `\n\n`.
          while (true) {
            const { value, done } = await reader.read();
            if (done) {
              break;
            }
            buffer += decoder.decode(value, { stream: true });
            let idx: number;
            while ((idx = buffer.indexOf('\n\n')) !== -1) {
              const raw = buffer.slice(0, idx);
              buffer = buffer.slice(idx + 2);
              const evt = parseSseChunk(raw);
              if (evt) {
                subscriber.next(evt);
              }
            }
          }
          // Drain any final unterminated chunk.
          if (buffer.trim().length > 0) {
            const evt = parseSseChunk(buffer);
            if (evt) {
              subscriber.next(evt);
            }
          }
          subscriber.complete();
        } catch (err) {
          if (ac.signal.aborted) {
            // Aborted by caller — complete cleanly rather than erroring.
            subscriber.complete();
            return;
          }
          subscriber.error(err);
        }
      })();

      return () => {
        signal.removeEventListener('abort', onExternalAbort);
        if (!ac.signal.aborted) {
          ac.abort();
        }
      };
    });
  }

  /**
   * Turns an HttpClient failure that is a policy 403 into an
   * {@link AccessDeniedError} (and reports it); any other failure passes
   * through unchanged.
   */
  private policyErrors<T>(): OperatorFunction<T, T> {
    return catchError((err: unknown) => {
      const denied =
        err instanceof HttpErrorResponse && err.status === 403 ? accessDeniedBody(err.error) : null;
      return throwError(() => (denied ? this.denied(denied) : err));
    });
  }

  /** The error for a non-2xx stream answer with body `body`. */
  private httpFailure(status: number, body: unknown): Error {
    const denied = status === 403 ? accessDeniedBody(body) : null;
    return denied ? this.denied(denied) : new StreamHttpError(status, body);
  }

  private denied(body: AccessDeniedBody): AccessDeniedError {
    this.reportAccessDenied(body);
    return new AccessDeniedError(body);
  }
}

/** The JSON body of a failed answer, or null when it has none or is not JSON. */
async function readJsonBody(res: Response): Promise<unknown> {
  try {
    const text = await res.text();
    return text ? (JSON.parse(text) as unknown) : null;
  } catch {
    return null;
  }
}

/**
 * Parse a single SSE event chunk (already split on `\n\n`).
 *
 * Tolerates leading whitespace, comment lines (`:`), and multi-line `data:`
 * fields per the SSE spec. Returns `null` for unparsable / non-data chunks.
 */
function parseSseChunk(raw: string): StreamEvent | null {
  const lines = raw.split(/\r?\n/);
  const dataParts: string[] = [];
  for (const line of lines) {
    if (line.startsWith('data:')) {
      dataParts.push(line.slice(5).replace(/^ /, ''));
    }
  }
  if (dataParts.length === 0) {
    return null;
  }
  const payload = dataParts.join('\n').trim();
  if (!payload) {
    return null;
  }
  try {
    return JSON.parse(payload) as StreamEvent;
  } catch {
    return null;
  }
}
