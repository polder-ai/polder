/**
 * ControlChannelClient: the gateway as a client of run-all's loopback control channel
 * (ADR 0015, tools/control_channel.py), for the setup wizard (issue #48).
 *
 * run-all sets two variables for the gateway service only, in single-user mode:
 *
 *   - `POLDER_CONTROL_URL`: `http://127.0.0.1:<port>`. Anything else (another host, https, a
 *     path, credentials) is refused, so a changed environment cannot send the token elsewhere.
 *   - `POLDER_CONTROL_TOKEN`: the run's token (`secrets.token_urlsafe`).
 *
 * The scheme is the one `polder_launcher.client` uses:
 *
 *   - Before the token is ever sent, the client asks `GET /status` without it and with a random
 *     `X-Polder-Nonce`; the answer (a 401) must carry `X-Polder-Proof`, the HMAC-SHA256 of
 *     `polder-control:<nonce>` under the token, as hex. A program that took over the port of a
 *     run that is gone cannot give it, and never sees the token.
 *   - Every request then carries `Authorization: Bearer <token>` and a fresh nonce, and every
 *     answer must prove itself the same way.
 *   - Requests go straight to the loopback port through `node:http`: no proxy, no redirect, no
 *     `Origin` header (the channel refuses one). Bodies are JSON and at most
 *     CONTROL_MAX_BODY_BYTES (the channel's limit); answers are read up to
 *     CONTROL_MAX_ANSWER_BYTES. Each request has an overall deadline.
 *
 * Errors are typed (unavailable, timeout, untrusted, HTTP status) so the setup service can map
 * them. The token never reaches a log line, an error message, or `toString()`.
 */

import { createHmac, randomBytes, timingSafeEqual } from 'node:crypto';
import { request as httpRequest, type IncomingHttpHeaders } from 'node:http';

/** Environment variables run-all sets for the gateway (single-user mode only). */
export const CONTROL_URL_ENV = 'POLDER_CONTROL_URL';
export const CONTROL_TOKEN_ENV = 'POLDER_CONTROL_TOKEN';

/** polder_sdk.runfile: the auth scheme, the challenge and the answer headers. */
const AUTH_SCHEME = 'Bearer';
const NONCE_HEADER = 'x-polder-nonce';
const PROOF_HEADER = 'x-polder-proof';

/** The channel refuses larger bodies unread (tools/control_channel.py MAX_BODY_BYTES). */
export const CONTROL_MAX_BODY_BYTES = 16 * 1024;
/** Answers are small; a larger one is not the channel's. */
export const CONTROL_MAX_ANSWER_BYTES = 1024 * 1024;
/** Overall deadline of one request; the channel itself gives a client 15 s to send it. */
export const CONTROL_TIMEOUT_MS = 10_000;

const TOKEN_PATTERN = /^[A-Za-z0-9_-]{16,256}$/;

/** Where the channel listens and how to prove it is run-all's; built from the environment. */
export interface ControlChannelEndpoint {
  port: number;
  token: string;
}

/** Why the environment names no usable channel, or the endpoint. Never contains the token. */
export type ControlChannelLookup =
  | { endpoint: ControlChannelEndpoint; problem?: undefined }
  | { endpoint: null; problem: string | null };

/**
 * The channel from `POLDER_CONTROL_URL` and `POLDER_CONTROL_TOKEN`. `problem` is null when
 * neither is set (the gateway was not started by run-all), else what is wrong (no token text).
 */
export function controlChannelFromEnv(env: NodeJS.ProcessEnv): ControlChannelLookup {
  const rawUrl = (env[CONTROL_URL_ENV] ?? '').trim();
  const token = (env[CONTROL_TOKEN_ENV] ?? '').trim();
  if (!rawUrl && !token) return { endpoint: null, problem: null };
  if (!rawUrl || !token) {
    return {
      endpoint: null,
      problem: `${CONTROL_URL_ENV} and ${CONTROL_TOKEN_ENV} must be set together`,
    };
  }
  if (!TOKEN_PATTERN.test(token)) {
    return { endpoint: null, problem: `${CONTROL_TOKEN_ENV} is not a control-channel token` };
  }
  const port = loopbackPort(rawUrl);
  if (port === null) {
    return {
      endpoint: null,
      problem: `${CONTROL_URL_ENV} must be http://127.0.0.1:<port>, got ${JSON.stringify(rawUrl.slice(0, 100))}`,
    };
  }
  return { endpoint: { port, token } };
}

/** The port of `http://127.0.0.1:<port>` (a trailing `/` allowed), else null. */
export function loopbackPort(raw: string): number | null {
  let url: URL;
  try {
    url = new URL(raw);
  } catch {
    return null;
  }
  if (url.protocol !== 'http:' || url.hostname !== '127.0.0.1') return null;
  if (url.username || url.password || url.search || url.hash) return null;
  if (url.pathname !== '/' || !/^http:\/\/127\.0\.0\.1:\d+\/?$/i.test(raw)) return null;
  const port = Number(url.port);
  return Number.isInteger(port) && port > 0 && port < 65536 ? port : null;
}

/** HMAC-SHA256 of the nonce under the token, as hex (polder_sdk.runfile.channel_proof). */
export function channelProof(token: string, nonce: string): string {
  return createHmac('sha256', token).update(`polder-control:${nonce}`, 'utf8').digest('hex');
}

/** No control channel is configured, or it did not answer. */
export class ControlChannelUnavailableError extends Error {
  override name = 'ControlChannelUnavailableError';
}

/** The control channel did not answer within the deadline. */
export class ControlChannelTimeoutError extends Error {
  override name = 'ControlChannelTimeoutError';
}

/** The answer did not prove it came from this run, or is not one the channel gives. */
export class ControlChannelUntrustedError extends Error {
  override name = 'ControlChannelUntrustedError';
}

/**
 * The channel answered with an error status; `channelMessage` is its `error` text, capped, and
 * `channelBody` its whole answer (the `code` and `params` of a refusal, #261).
 */
export class ControlChannelHttpError extends Error {
  override name = 'ControlChannelHttpError';

  constructor(
    readonly status: number,
    readonly channelMessage: string,
    readonly channelBody: Record<string, unknown> = {},
  ) {
    super(`control channel answered HTTP ${status}`);
  }
}

/** A JSON answer of the channel. */
export interface ControlAnswer {
  status: number;
  body: Record<string, unknown>;
}

export interface ControlChannelClientOptions {
  timeoutMs?: number;
}

export class ControlChannelClient {
  private readonly timeoutMs: number;
  private verified = false;

  constructor(
    private readonly endpoint: ControlChannelEndpoint,
    options: ControlChannelClientOptions = {},
  ) {
    this.timeoutMs = options.timeoutMs ?? CONTROL_TIMEOUT_MS;
  }

  /** Never shows the token. */
  toString(): string {
    return `ControlChannelClient(127.0.0.1:${this.endpoint.port})`;
  }

  /** Same for util.inspect and console.log. */
  [Symbol.for('nodejs.util.inspect.custom')](): string {
    return this.toString();
  }

  toJSON(): string {
    return this.toString();
  }

  /** `GET /status`. */
  status(): Promise<Record<string, unknown>> {
    return this.call('GET', '/status');
  }

  /** `POST /jobs {kind, args}`: 202 `{id, kind, state}`; 409 while another job runs. */
  startJob(kind: string, args: Record<string, unknown>): Promise<Record<string, unknown>> {
    return this.call('POST', '/jobs', { kind, args });
  }

  /** `GET /jobs/<id>`. */
  getJob(id: string): Promise<Record<string, unknown>> {
    return this.call('GET', `/jobs/${encodeURIComponent(id)}`);
  }

  /** `POST /jobs/<id>/cancel`. */
  cancelJob(id: string): Promise<Record<string, unknown>> {
    return this.call('POST', `/jobs/${encodeURIComponent(id)}/cancel`);
  }

  /** `POST /reload`. */
  reload(): Promise<Record<string, unknown>> {
    return this.call('POST', '/reload');
  }

  /**
   * `POST /index`: 202 started, 200 already running, 409 nothing to index (all answers). With
   * `retryFailed` the body is `{retry_failed: true}` (issue #402) and the answer says
   * `retry_failed: true` back; a plain run sends no body, as before.
   */
  index(options: { retryFailed?: boolean } = {}): Promise<ControlAnswer> {
    return options.retryFailed === true
      ? this.request('POST', '/index', { retry_failed: true })
      : this.request('POST', '/index');
  }

  /** A request whose answer must be 2xx; anything else is a ControlChannelHttpError. */
  private async call(
    method: 'GET' | 'POST',
    path: string,
    body?: Record<string, unknown>,
  ): Promise<Record<string, unknown>> {
    const answer = await this.request(method, path, body);
    if (answer.status < 200 || answer.status >= 300) {
      throw new ControlChannelHttpError(answer.status, errorText(answer.body), answer.body);
    }
    return answer.body;
  }

  /** An authorized request; the first one checks the listener's proof without the token. */
  async request(
    method: 'GET' | 'POST',
    path: string,
    body?: Record<string, unknown>,
  ): Promise<ControlAnswer> {
    if (!this.verified) {
      await this.send('GET', '/status', undefined, false);
      this.verified = true;
    }
    return this.send(method, path, body, true);
  }

  private send(
    method: 'GET' | 'POST',
    path: string,
    body: Record<string, unknown> | undefined,
    authorized: boolean,
  ): Promise<ControlAnswer> {
    const payload = body === undefined ? null : Buffer.from(JSON.stringify(body), 'utf8');
    if (payload !== null && payload.length > CONTROL_MAX_BODY_BYTES) {
      return Promise.reject(new ControlChannelUntrustedError('request body too large'));
    }
    const nonce = randomBytes(16).toString('hex');
    const headers: Record<string, string> = {
      Host: `127.0.0.1:${this.endpoint.port}`,
      Accept: 'application/json',
      [NONCE_HEADER]: nonce,
      Connection: 'close',
      'Content-Length': String(payload?.length ?? 0),
    };
    if (payload !== null) headers['Content-Type'] = 'application/json';
    if (authorized) headers['Authorization'] = `${AUTH_SCHEME} ${this.endpoint.token}`;

    return new Promise<ControlAnswer>((resolve, reject) => {
      let settled = false;
      const finish = (error: Error | null, answer?: ControlAnswer): void => {
        if (settled) return;
        settled = true;
        clearTimeout(deadline);
        if (error) {
          // A listener that failed may be another program next time: prove it again.
          this.verified = false;
          reject(error);
        } else {
          resolve(answer as ControlAnswer);
        }
      };
      const req = httpRequest(
        {
          host: '127.0.0.1',
          port: this.endpoint.port,
          method,
          path,
          headers,
          agent: false,
        },
        (res) => {
          const chunks: Buffer[] = [];
          let size = 0;
          res.on('data', (chunk: Buffer) => {
            size += chunk.length;
            if (size > CONTROL_MAX_ANSWER_BYTES) {
              finish(new ControlChannelUntrustedError("the channel's answer is too large"));
              res.destroy();
              return;
            }
            chunks.push(chunk);
          });
          res.on('error', () =>
            finish(new ControlChannelUnavailableError('the control channel dropped the answer')),
          );
          res.on('end', () => {
            try {
              finish(
                null,
                this.answer(res.statusCode ?? 0, res.headers, Buffer.concat(chunks), nonce),
              );
            } catch (err) {
              finish(err as Error);
            }
          });
        },
      );
      const deadline = setTimeout(() => {
        finish(new ControlChannelTimeoutError('the control channel did not answer in time'));
        req.destroy();
      }, this.timeoutMs);
      req.on('error', (err: NodeJS.ErrnoException) =>
        finish(
          new ControlChannelUnavailableError(
            `the control channel did not answer (${err.code ?? err.name})`,
          ),
        ),
      );
      req.end(payload ?? undefined);
    });
  }

  /** Checks the proof first: nothing of an unproven answer is used. */
  private answer(
    status: number,
    headers: IncomingHttpHeaders,
    raw: Buffer,
    nonce: string,
  ): ControlAnswer {
    const proof = headers[PROOF_HEADER];
    const expected = channelProof(this.endpoint.token, nonce);
    if (typeof proof !== 'string' || !sameText(proof, expected)) {
      throw new ControlChannelUntrustedError(
        "the program on the control port is not this Polder's supervisor",
      );
    }
    if (status >= 300 && status < 400) {
      throw new ControlChannelUntrustedError(`the channel answered with a redirect (${status})`);
    }
    let body: unknown = {};
    if (raw.length > 0) {
      try {
        body = JSON.parse(raw.toString('utf8'));
      } catch {
        throw new ControlChannelUntrustedError('the channel answered something that is not JSON');
      }
    }
    if (typeof body !== 'object' || body === null || Array.isArray(body)) {
      throw new ControlChannelUntrustedError(
        'the channel answered something that is not an object',
      );
    }
    return { status, body: body as Record<string, unknown> };
  }
}

/** Constant-time comparison of two strings of possibly different lengths. */
function sameText(a: string, b: string): boolean {
  const left = Buffer.from(a, 'utf8');
  const right = Buffer.from(b, 'utf8');
  return left.length === right.length && timingSafeEqual(left, right);
}

/** The longest error text taken from a channel answer. */
const ERROR_TEXT_MAX = 300;
/** At most this many `results` entries are read for an error text. */
const ERROR_RESULTS_MAX = 16;

/**
 * The channel's reason for a refusal: printable, capped at 300 characters. That is its
 * `error` text; without one (an older run-all's `POST /index` answers only
 * `{"results": [{service, status, error}]}`), the services' own reasons, as
 * `<service>: <error>` joined with `; `. Empty when the answer gives neither.
 */
export function errorText(body: Record<string, unknown>): string {
  const own = typeof body['error'] === 'string' ? printable(body['error']) : '';
  if (own.trim()) return capped(own, ERROR_TEXT_MAX);
  const results = body['results'];
  if (!Array.isArray(results)) return '';
  const reasons = results.slice(0, ERROR_RESULTS_MAX).flatMap((result: unknown): string[] => {
    if (typeof result !== 'object' || result === null || Array.isArray(result)) return [];
    const entry = result as Record<string, unknown>;
    const error = typeof entry['error'] === 'string' ? printable(entry['error']).trim() : '';
    if (!error) return [];
    const service =
      typeof entry['service'] === 'string' ? capped(printable(entry['service']).trim(), 64) : '';
    return [service ? `${service}: ${error}` : error];
  });
  return capped(reasons.join('; '), ERROR_TEXT_MAX);
}

/**
 * Characters that must not reach a page or a log line as they are: C0 and C1 controls, every
 * format character (`\p{Cf}`: bidi marks and overrides, zero-width characters, U+2060–U+2064,
 * U+FEFF, the tag characters U+E0000–U+E007F), the line and paragraph separators (U+2028,
 * U+2029), the Hangul fillers that render blank (U+115F, U+1160, U+3164), and the variation
 * selectors U+FE00–U+FE0F. Matched by code point (`u`), so a pair is replaced whole.
 */
const UNPRINTABLE =
  /[\u0000-\u001f\u007f-\u009f\p{Cf}\u2028\u2029\u115f\u1160\u3164\ufe00-\ufe0f]+/gu;

/** Unprintable characters (UNPRINTABLE) replaced by a space. */
export function printable(text: string): string {
  return text.replace(UNPRINTABLE, ' ');
}

/** At most `max` code points, so a cut never splits a surrogate pair. */
export function capped(text: string, max: number): string {
  return Array.from(text).slice(0, max).join('');
}
