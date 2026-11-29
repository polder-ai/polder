/**
 * HTTP client of the document-tools service (services/document-tools).
 *
 * Thin wrapper around Node's native `fetch` + `FormData`, following the
 * same pattern as RerankClient: X-Request-ID propagation, AbortSignal
 * composition, and per-call timeout from config. The service binds
 * 127.0.0.1:8007 by default and exposes /tools, /extract (multipart),
 * /jobs/{id} and /healthz — see the "Document tools" section of
 * shared-types for the wire contract. `GET /tools` returns each tool's
 * `label`, `description` and result description in the service's configured
 * language; a job's result carries the tool's own `payload`. Both pass
 * through unchanged, so a new tool needs no gateway change.
 *
 * Connection failures (ECONNREFUSED / timeout / DNS) bubble up to the
 * caller, who maps them to HTTP 503 `document_service_unavailable`.
 *
 * Every call except /healthz needs the service's per-run bearer token (#120,
 * DOCUMENT_TOOLS_AUTH). It is sent only when the configured endpoint is on
 * loopback, so a misconfigured host never receives it, and redirects are
 * refused (`redirect: 'error'`), so the header never follows one elsewhere.
 */

import { Inject, Injectable, Logger, Optional } from '@nestjs/common';
import type {
  DocumentExtractResponse,
  DocumentJobStatus,
  DocumentToolsRegistryResponse,
} from '@polder-ai/shared-types';

import { combineSignals } from '../common/abort-signals';
import { withRequestId } from '../common/request-context';
import { type DocumentToolsConfig, isLoopbackHost } from '../config/configuration';

import {
  DOCUMENT_TOOLS_AUTH,
  DOCUMENT_TOOLS_CONFIG,
  type DocumentToolsAuth,
} from './documents.tokens';

export class DocumentsSidecarUnreachableError extends Error {
  constructor(cause?: unknown) {
    super('document-tools service unreachable');
    this.name = 'DocumentsSidecarUnreachableError';
    if (cause !== undefined) {
      (this as Error & { cause?: unknown }).cause = cause;
    }
  }
}

export class DocumentsSidecarHttpError extends Error {
  constructor(
    public readonly status: number,
    public readonly bodyText: string,
  ) {
    super(`document-tools service returned HTTP ${status}`);
    this.name = 'DocumentsSidecarHttpError';
  }
}

function isNetworkError(err: unknown): boolean {
  // Native fetch surfaces connection refused/DNS/timeout as `TypeError: fetch failed`
  // (with a `cause` of UND_ERR_*). AbortError wraps timeouts.
  if (err instanceof Error) {
    if (err.name === 'AbortError' || err.name === 'TimeoutError') return true;
    if (err.name === 'TypeError' && /fetch failed/i.test(err.message)) return true;
  }
  return false;
}

/** True when the host of the URL `endpoint` is loopback (127.0.0.1, localhost, ::1). */
function isLoopbackEndpoint(endpoint: string): boolean {
  try {
    // An IPv6 literal keeps its brackets in `hostname` ([::1]).
    const host = new URL(endpoint).hostname.replace(/^\[(.*)\]$/, '$1');
    return isLoopbackHost(host);
  } catch {
    return false;
  }
}

@Injectable()
export class DocumentsClient {
  private readonly logger = new Logger(DocumentsClient.name);

  /** The service's credential, or null: none configured, or an endpoint off loopback. */
  private readonly auth: DocumentToolsAuth | null;

  /** Set after the one warning about a refused token (once per process, never reset). */
  private refusalWarned = false;

  constructor(
    @Inject(DOCUMENT_TOOLS_CONFIG) private readonly cfg: DocumentToolsConfig,
    @Optional() @Inject(DOCUMENT_TOOLS_AUTH) auth?: DocumentToolsAuth | null,
  ) {
    this.auth = auth && isLoopbackEndpoint(cfg.endpoint) ? auth : null;
  }

  /** Accept, X-Request-ID when known, and the bearer token when it may be sent. */
  private headers(requestId: string | undefined): Record<string, string> {
    const headers = withRequestId({ accept: 'application/json' }, requestId);
    return this.auth === null ? headers : { ...headers, Authorization: this.auth.header() };
  }

  /**
   * The error for a non-2xx answer. The first 401 or 403 also logs one warning (without the
   * token): the service and the gateway then most likely hold different tokens.
   */
  private async httpError(res: Response): Promise<DocumentsSidecarHttpError> {
    const status = res.status;
    if ((status === 401 || status === 403) && !this.refusalWarned) {
      this.refusalWarned = true;
      this.logger.warn(
        `document-tools refused the gateway's token (HTTP ${status}). The service and the ` +
          'gateway were not started with the same POLDER_DOCUMENT_TOOLS_TOKEN, which happens ' +
          'after a split with --only or a hand-started gateway. Start both from the same ' +
          'run-all run, or set the same POLDER_DOCUMENT_TOOLS_TOKEN for both.',
      );
    }
    return new DocumentsSidecarHttpError(status, await safeBody(res));
  }

  async listTools(
    requestId?: string,
    upstreamSignal?: AbortSignal,
  ): Promise<DocumentToolsRegistryResponse> {
    const signal = combineSignals(AbortSignal.timeout(this.cfg.timeoutMs), upstreamSignal);
    const headers = this.headers(requestId);
    let res: Response;
    try {
      res = await fetch(`${this.cfg.endpoint}/tools`, {
        method: 'GET',
        headers,
        signal,
        redirect: 'error',
      });
    } catch (err) {
      if (isNetworkError(err)) throw new DocumentsSidecarUnreachableError(err);
      throw err;
    }
    if (!res.ok) {
      throw await this.httpError(res);
    }
    return (await res.json()) as DocumentToolsRegistryResponse;
  }

  async extract(
    args: {
      toolId: string;
      filename: string;
      mimeType: string;
      buffer: Buffer;
      options?: string;
    },
    requestId?: string,
    upstreamSignal?: AbortSignal,
  ): Promise<DocumentExtractResponse> {
    const form = new FormData();
    form.append('tool_id', args.toolId);
    if (args.options !== undefined) {
      form.append('options', args.options);
    }
    // Use a generic blob name to avoid leaking the original filename to
    // the service or downstream logs. The service identifies uploads by
    // SHA-256, never by name. Upload buffers are never backed by a
    // SharedArrayBuffer; the cast satisfies the stricter `BlobPart` typing
    // of TypeScript 5.9+ without copying the file.
    const blob = new Blob([args.buffer as Uint8Array<ArrayBuffer>], {
      type: args.mimeType,
    });
    form.append('file', blob, 'upload.bin');

    const signal = combineSignals(AbortSignal.timeout(this.cfg.timeoutMs), upstreamSignal);
    const headers = this.headers(requestId);

    let res: Response;
    try {
      res = await fetch(`${this.cfg.endpoint}/extract`, {
        method: 'POST',
        headers,
        body: form,
        signal,
        redirect: 'error',
      });
    } catch (err) {
      if (isNetworkError(err)) throw new DocumentsSidecarUnreachableError(err);
      throw err;
    }
    if (!res.ok) {
      throw await this.httpError(res);
    }
    return (await res.json()) as DocumentExtractResponse;
  }

  async getJob(
    jobId: string,
    requestId?: string,
    upstreamSignal?: AbortSignal,
  ): Promise<DocumentJobStatus> {
    const signal = combineSignals(AbortSignal.timeout(this.cfg.timeoutMs), upstreamSignal);
    const headers = this.headers(requestId);

    let res: Response;
    try {
      res = await fetch(`${this.cfg.endpoint}/jobs/${encodeURIComponent(jobId)}`, {
        method: 'GET',
        headers,
        signal,
        redirect: 'error',
      });
    } catch (err) {
      if (isNetworkError(err)) throw new DocumentsSidecarUnreachableError(err);
      throw err;
    }
    if (!res.ok) {
      throw await this.httpError(res);
    }
    return (await res.json()) as DocumentJobStatus;
  }
}

async function safeBody(res: Response): Promise<string> {
  try {
    return (await res.text()).slice(0, 512);
  } catch {
    return '';
  }
}
