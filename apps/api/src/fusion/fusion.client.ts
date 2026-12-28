/**
 * HTTP client of the fusion service (services/fusion, default port 8001).
 *
 * POSTs a FusionRequest to config.fusion.endpoint:
 *   - `/synthesize` returns a FusionResponse (`answer`, `citations`,
 *     `invalidCitations`); 503 when its inference server is unreachable;
 *   - `/synthesize/stream` emits `data: <json>\n\n` SSE frames with the
 *     FusionStreamChunk wire shape (`token`, then `done` or `error`).
 *
 * The service validates every `[id]` citation against the snippets it was
 * sent (any `[a-z][a-z0-9-]*` agent prefix) and strips the rest.
 *
 * `synthesize` throws FusionUnavailableError while fusion cannot answer at
 * all: it refuses the connection (not started yet, or restarting) or it
 * answers 503. It throws FusionFailedError when fusion answers 502: its model
 * gave no answer (#318), for the reason in `detail.code` (FusionErrorCode).
 * Both calls throw FusionBusyError when fusion answers 429: too many questions
 * wait for the model (#300). A stream that has started reports the same as an
 * `error` chunk with code `busy`. `streamErrorCode` and `streamErrorCodeOf`
 * give the code the gateway's clients see for each failure.
 */

import { Inject, Injectable, Logger } from '@nestjs/common';
import { Observable } from 'rxjs';
import {
  FUSION_ERROR_CODES,
  type FusionErrorCode,
  type FusionRequest,
  type FusionResponse,
  type FusionStreamChunk,
  type StreamErrorCode,
} from '@polder-ai/shared-types';

import { withRequestId } from '../common/request-context';
import { combineSignals } from '../common/abort-signals';
import { retryAfterSeconds } from '../common/retry-after';
import type { FusionConfig } from '../config/configuration';

import { FUSION_CONFIG } from './fusion.tokens';

/**
 * Fusion cannot answer now: nothing listens on its address (it is still
 * starting, restarting, or not running), or it answered 503 because its
 * inference server is not ready. `message` is for the gateway log and never
 * carries an upstream body; callers answer with their own text.
 */
export class FusionUnavailableError extends Error {
  constructor(message: string, cause?: unknown) {
    super(message);
    this.name = 'FusionUnavailableError';
    if (cause !== undefined) {
      (this as Error & { cause?: unknown }).cause = cause;
    }
  }
}

/** English fallback for a `context_overflow` (the web app shows its own text for the code). */
export const FUSION_CONTEXT_OVERFLOW_MESSAGE =
  'This question needs more text than the answer model can read at once. An administrator can give the model a larger context.';

/** English fallback for a busy model (the web app shows its own text for the code). */
export const FUSION_BUSY_MESSAGE =
  'The answer model is busy with other questions. Try again in a moment.';

/**
 * Fusion did not ask its model: too many questions already wait for it (HTTP 429, #300), or too
 * many of this user are there, and the gateway did not send this one (user-share.ts).
 * `retryAfterS` is fusion's `Retry-After`: the seconds after which trying again makes sense.
 */
export class FusionBusyError extends Error {
  constructor(
    readonly retryAfterS?: number,
    message = 'fusion is busy (HTTP 429)',
  ) {
    super(message);
    this.name = 'FusionBusyError';
  }
}

/**
 * Fusion's model gave no answer: the prompt did not fit its context
 * (`context_overflow`), or it failed or timed out. `message` is for the
 * gateway log and never carries an upstream body; callers answer with their
 * own text.
 */
export class FusionFailedError extends Error {
  constructor(
    message: string,
    readonly code: FusionErrorCode,
  ) {
    super(message);
    this.name = 'FusionFailedError';
  }
}

/** The stream error codes of a fusion failure; a thread stores the same code (#389). */
export type FusionStreamErrorCode = Extract<StreamErrorCode, `fusion_${string}`>;

/** The gateway's own text for the codes that have one, instead of the upstream message. */
export const FUSION_ERROR_MESSAGES: Partial<Record<FusionStreamErrorCode, string>> = {
  fusion_busy: FUSION_BUSY_MESSAGE,
  fusion_context_overflow: FUSION_CONTEXT_OVERFLOW_MESSAGE,
};

/** What the gateway calls a failure that fusion reported with `code`. */
export function streamErrorCode(code: FusionErrorCode | undefined): FusionStreamErrorCode {
  if (code === 'busy') return 'fusion_busy';
  if (code === 'context_overflow') return 'fusion_context_overflow';
  return 'fusion_error';
}

/** The same for an error this client threw; undefined for any other error. */
export function streamErrorCodeOf(err: unknown): FusionStreamErrorCode | undefined {
  if (err instanceof FusionBusyError) return 'fusion_busy';
  if (err instanceof FusionUnavailableError) return 'fusion_unavailable';
  if (err instanceof FusionFailedError) return streamErrorCode(err.code);
  return undefined;
}

/** The FusionErrorCode of fusion's 502 body (`{"detail": {"code": ...}}`), else `inference_failed`. */
async function failureCode(res: Response): Promise<FusionErrorCode> {
  try {
    const body = (await res.json()) as { detail?: { code?: unknown } } | null;
    const code = body?.detail?.code;
    if ((FUSION_ERROR_CODES as readonly unknown[]).includes(code)) {
      return code as FusionErrorCode;
    }
  } catch {
    /* not JSON: an unknown failure */
  }
  return 'inference_failed';
}

/**
 * The `timeoutMs` fusion gets for a call the gateway gives up after `limitMs`: up to a second
 * less, so that fusion's own answer (busy, or no answer in time) arrives before the gateway
 * stops waiting. A whole number, as fusion requires.
 */
function fusionBudgetMs(limitMs: number): number {
  return Math.max(1, Math.floor(limitMs - Math.min(1000, limitMs / 10)));
}

type CodedCause = { code?: unknown; errors?: unknown };

/**
 * The connection was refused: native fetch throws `TypeError: fetch failed`
 * with undici's socket error as `cause`. For `localhost` (IPv6 and IPv4
 * tried) the cause is an AggregateError whose `errors` hold one per address.
 * Every other "fetch failed" (a reset mid-request, an unknown host, a
 * headers timeout) is not "still starting".
 */
function isConnectionRefused(err: unknown): boolean {
  if (!(err instanceof Error) || err.name !== 'TypeError' || !/fetch failed/i.test(err.message)) {
    return false;
  }
  const cause = (err as Error & { cause?: unknown }).cause as CodedCause | undefined;
  if (!cause || typeof cause !== 'object') return false;
  if (cause.code === 'ECONNREFUSED') return true;
  const errors = Array.isArray(cause.errors) ? (cause.errors as CodedCause[]) : [];
  return errors.length > 0 && errors.every((e) => e?.code === 'ECONNREFUSED');
}

/** One earlier turn sent to fusion's `/rewrite` (#433): a question and its shortened answer. */
export interface FusionRewriteTurn {
  question: string;
  answer: string;
}

/** Body of fusion's `/rewrite` (#433); gateway-internal, so not in shared-types. */
export interface FusionRewriteRequest {
  question: string;
  /** One or two turns, oldest first. */
  turns: FusionRewriteTurn[];
  /** 100 to 10000; fusion cancels the model call after it, the gateway stops waiting. */
  timeoutMs: number;
}

@Injectable()
export class FusionClient {
  private readonly logger = new Logger(FusionClient.name);

  constructor(@Inject(FUSION_CONFIG) private readonly cfg: FusionConfig) {}

  async synthesize(req: FusionRequest, requestId?: string): Promise<FusionResponse> {
    const headers = withRequestId(
      { 'content-type': 'application/json', accept: 'application/json' },
      requestId,
    );
    let res: Response;
    try {
      res = await fetch(`${this.cfg.endpoint}/synthesize`, {
        method: 'POST',
        headers,
        body: JSON.stringify({ ...req, timeoutMs: fusionBudgetMs(this.cfg.timeoutMs) }),
        signal: AbortSignal.timeout(this.cfg.timeoutMs),
      });
    } catch (err) {
      // A timeout (AbortError, TimeoutError) is not "unavailable": fusion took the question.
      if (isConnectionRefused(err)) {
        throw new FusionUnavailableError(
          `fusion /synthesize is not reachable at ${this.cfg.endpoint} (ECONNREFUSED)`,
          err,
        );
      }
      throw err;
    }
    if (res.status === 503) {
      // Fusion logs its own reason; its body stays out of the gateway log.
      await res.body?.cancel().catch(() => undefined);
      throw new FusionUnavailableError('fusion /synthesize returned HTTP 503');
    }
    if (res.status === 429) throw await this.busyError(res);
    if (res.status === 502) {
      // Fusion's body has fixed text only; the code is all the gateway needs.
      const code = await failureCode(res);
      throw new FusionFailedError(`fusion /synthesize returned HTTP 502 (${code})`, code);
    }
    if (!res.ok) {
      await this.discardErrorBody(res);
      throw new Error(`fusion /synthesize returned HTTP ${res.status}`);
    }
    return (await res.json()) as FusionResponse;
  }

  /** The error for fusion's 429; its body holds nothing the header does not. */
  private async busyError(res: Response): Promise<FusionBusyError> {
    await this.discardErrorBody(res);
    return new FusionBusyError(retryAfterSeconds(res));
  }

  /**
   * Drops the body of an error answer. It never goes into the error message: that message reaches
   * the gateway log and the client, and a body can quote the request, which holds the question
   * and the snippets (a 422 validation error does, #397).
   */
  private async discardErrorBody(res: Response): Promise<void> {
    await res.body?.cancel().catch(() => undefined);
  }

  /**
   * Stream the fusion model's output as parsed FusionStreamChunks.
   *
   * Wire format (SSE):
   *   data: {"type":"token","text":"..."}\n\n
   *   data: {"type":"done","citations":[...],"invalidCitations":[...]}\n\n
   *
   * Two time limits apply. `streamTimeoutMs` caps the whole call, including
   * the wait for a place at the model (fusion's queue) and prompt prefill;
   * fusion gets it as the request's `timeoutMs`.
   * `streamIdleTimeoutMs` caps the silence between two chunks, and is armed
   * only once the first bytes arrived: waiting for a busy model is legitimate,
   * a model that stops mid-answer is not. A fixed cap alone used to cut
   * answers off halfway while tokens were still flowing.
   *
   * The returned Observable cancels the in-flight POST when unsubscribed:
   * the teardown calls AbortController.abort() which propagates through
   * fetch's signal to close the underlying socket.
   */
  synthesizeStream(
    req: FusionRequest,
    requestId?: string,
    upstreamSignal?: AbortSignal,
  ): Observable<FusionStreamChunk> {
    return new Observable<FusionStreamChunk>((subscriber) => {
      const controller = new AbortController();
      const idle = new AbortController();
      const total = AbortSignal.timeout(this.cfg.streamTimeoutMs);
      const signal = combineSignals(controller.signal, idle.signal, total, upstreamSignal);

      const idleMs = this.cfg.streamIdleTimeoutMs;
      let idleTimer: ReturnType<typeof setTimeout> | undefined;
      const armIdle = (): void => {
        clearTimeout(idleTimer);
        idleTimer = setTimeout(() => idle.abort(), idleMs);
      };

      const headers = withRequestId(
        { 'content-type': 'application/json', accept: 'text/event-stream' },
        requestId,
      );

      let cancelled = false;

      // Name the limit that fired, so the gateway log says what happened
      // instead of a bare "This operation was aborted".
      const describeFailure = (err: unknown): unknown => {
        if (idle.signal.aborted) {
          return new Error(`fusion stream stalled: no data for ${idleMs}ms`);
        }
        if (total.aborted) {
          return new Error(
            `fusion stream exceeded streamTimeoutMs (${this.cfg.streamTimeoutMs}ms)`,
          );
        }
        return err;
      };

      (async () => {
        let res: Response;
        try {
          res = await fetch(`${this.cfg.endpoint}/synthesize/stream`, {
            method: 'POST',
            headers,
            body: JSON.stringify({ ...req, timeoutMs: fusionBudgetMs(this.cfg.streamTimeoutMs) }),
            signal,
          });
        } catch (err) {
          if (!cancelled) {
            subscriber.error(describeFailure(err));
          }
          return;
        }
        if (res.status === 429) {
          subscriber.error(await this.busyError(res));
          return;
        }
        if (!res.ok) {
          await this.discardErrorBody(res);
          subscriber.error(new Error(`fusion /synthesize/stream returned HTTP ${res.status}`));
          return;
        }
        if (!res.body) {
          subscriber.error(new Error('fusion /synthesize/stream returned an empty body'));
          return;
        }

        const decoder = new TextDecoder('utf-8');
        const reader = res.body.getReader();
        // Unblock a pending read() on any abort. fetch already errors its own
        // body on abort, but this keeps the watchdogs effective for every
        // body implementation instead of relying on that coupling.
        const onAbort = (): void => {
          reader.cancel().catch(() => undefined);
        };
        signal.addEventListener('abort', onAbort, { once: true });
        let buffer = '';
        try {
          while (true) {
            const { value, done } = await reader.read();
            if (signal.aborted) {
              throw signal.reason ?? new Error('fusion stream aborted');
            }
            if (done) break;
            armIdle();
            buffer += decoder.decode(value, { stream: true });
            // SSE frame separator is `\n\n`. Process any complete frames.
            let sep = buffer.indexOf('\n\n');
            while (sep !== -1) {
              const frame = buffer.slice(0, sep);
              buffer = buffer.slice(sep + 2);
              const chunk = parseSseFrame(frame);
              if (chunk) {
                subscriber.next(chunk);
              }
              sep = buffer.indexOf('\n\n');
            }
          }
          // Flush a trailing frame without separator (best-effort).
          const tail = buffer.trim();
          if (tail.length > 0) {
            const chunk = parseSseFrame(tail);
            if (chunk) subscriber.next(chunk);
          }
          subscriber.complete();
        } catch (err) {
          if (!cancelled) subscriber.error(describeFailure(err));
        } finally {
          clearTimeout(idleTimer);
          signal.removeEventListener('abort', onAbort);
          try {
            reader.releaseLock();
          } catch {
            /* noop */
          }
        }
      })();

      return () => {
        cancelled = true;
        clearTimeout(idleTimer);
        controller.abort();
      };
    });
  }

  /**
   * Asks fusion's `/rewrite` for a standalone search query (#433). Resolves with the query, or
   * null when the model gave none that could be read. Rejects on any other answer (busy or
   * unreachable model: 503; timeout: 504; model error: 502), on `timeoutMs` without an answer,
   * and when `signal` aborts. The error message carries the status only, never a body.
   */
  async rewrite(
    req: FusionRewriteRequest,
    requestId?: string,
    signal?: AbortSignal,
  ): Promise<string | null> {
    const headers = withRequestId(
      { 'content-type': 'application/json', accept: 'application/json' },
      requestId,
    );
    const res = await fetch(`${this.cfg.endpoint}/rewrite`, {
      method: 'POST',
      headers,
      body: JSON.stringify(req),
      signal: combineSignals(AbortSignal.timeout(req.timeoutMs), signal),
    });
    if (!res.ok) {
      await this.discardErrorBody(res);
      throw new Error(`fusion /rewrite returned HTTP ${res.status}`);
    }
    const body = (await res.json()) as { query?: unknown };
    return typeof body.query === 'string' ? body.query : null;
  }
}

/**
 * Parse a single SSE frame of the form `data: <json>` (possibly multi-line).
 * Returns null for empty / comment-only frames.
 */
function parseSseFrame(frame: string): FusionStreamChunk | null {
  const lines = frame.split(/\r?\n/);
  const dataLines: string[] = [];
  for (const line of lines) {
    if (line.startsWith('data:')) {
      dataLines.push(line.slice(5).trimStart());
    }
  }
  if (dataLines.length === 0) return null;
  const payload = dataLines.join('\n').trim();
  if (payload.length === 0) return null;
  try {
    return JSON.parse(payload) as FusionStreamChunk;
  } catch {
    return null;
  }
}
