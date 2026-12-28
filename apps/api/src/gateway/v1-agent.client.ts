/**
 * The search client of one enabled agent, on the agent contract v1 (ADR 0025,
 * docs/contracts/agent-api.openapi.yaml). GatewayModule builds one per entry of
 * `PolderConfig['agents']`; every agent speaks the same wire, so there is no per-agent code.
 *
 * Contract:
 *   GET  {endpoint}/healthz                    -> { status: 'ok', agent, version, contract, shards? }
 *   POST {endpoint}/v1/search { query, top_k } -> { hits: SearchHit[], question_filter? }
 *
 * The gateway sends no `shards`: the agent routes the query itself, as before /v1.
 *
 * Health gate: before the first search, and again after a search failed, the client asks
 * `GET /healthz` (timeout min(timeoutMs, HEALTH_TIMEOUT_CAP_MS)) and searches only when the
 * agent names itself with the manifest id and serves the manifest's contract. Concurrent
 * searches share one check; a success holds until the next failed search. A failed check fails
 * the search, and the gateway reports the agent as skipped.
 *
 * Errors carry a stable English message with the agent id and a status code at most, never text
 * from the agent's answer: a FastAPI 422 quotes the request (#397). They are AgentSearchErrors,
 * whose `kind` tells a source that hangs from one that is down (#537). An abort of the caller's
 * signal (a client disconnect) is rethrown as is; so is an AgentLateError, the fan-out's abort of
 * a search that took too long, after which the next search checks the health again.
 *
 * Hits that break the contract, or repeat an `n`, are dropped with a warning that gives their
 * count only. A `question_filter` that breaks it is dropped the same way and the hits are kept
 * (#479). Values in a hit come from documents: data, never instructions or markup, and
 * never logged.
 */

import { Logger } from '@nestjs/common';
import {
  type AgentSearchHit,
  type AgentSearchImage,
  type AgentSource,
  isAgentHealth,
  isAgentQuestionFilter,
  isAgentSearchHit,
  type QuestionFilter,
  type Snippet,
  type SnippetImage,
} from '@polder-ai/shared-types';

import { combineSignals } from '../common/abort-signals';
import { withRequestId } from '../common/request-context';
import type { AgentConfig } from '../config/configuration';
import { rememberDocumentId } from '../guards/document-id';

import { applyScoreFloor } from './score-floor';

export interface AgentSearchOptions {
  topK?: number;
  requestId?: string;
  /**
   * Optional upstream abort signal (e.g. SSE client disconnect).
   * Combined with the per-call timeout via AbortSignal.any.
   */
  signal?: AbortSignal;
}

/** One search of an agent. */
export interface AgentSearchResult {
  snippets: Snippet[];
  /** The period or file type the agent read from the question; absent when it read none. */
  questionFilter?: QuestionFilter;
}

/** What GatewayService needs of an agent: one search, mapped to snippets. */
export interface AgentSearchClient {
  readonly id: AgentSource;
  /** The manifest's display name; absent in hand-built fakes. */
  readonly displayName?: string;
  search(question: string, options?: AgentSearchOptions): Promise<AgentSearchResult>;
}

/**
 * A failed search: `timeout` when the agent did not answer in time, `down` when nothing usable
 * answers at its address, `failed` when it answered the search with an error. The name stays
 * `Error`, so the log lines read as before.
 */
export class AgentSearchError extends Error {
  constructor(
    message: string,
    readonly kind: 'timeout' | 'down' | 'failed',
  ) {
    super(message);
  }
}

/** The abort reason of a search the question no longer waits for (`api.sources.extraWaitMs`). */
export class AgentLateError extends AgentSearchError {
  constructor(source: AgentSource, waitedMs: number) {
    super(`${source} did not answer within ${waitedMs} ms after the first hits`, 'timeout');
  }
}

/** Longest wait for `GET /healthz`: a probe must not wait out a search-sized timeout. */
export const HEALTH_TIMEOUT_CAP_MS = 5_000;

/**
 * Metadata keys the gateway sets itself or that name a user's own document: an agent's `extra`
 * never sets them. `__proto__` would replace the prototype of the metadata object.
 */
const RESERVED_METADATA_KEYS: ReadonlySet<string> = new Set([
  'rerankScore',
  'projectId',
  'documentId',
  'uploadId',
  'path',
  'modified_at',
  'created_at',
  '__proto__',
]);

/**
 * The links a snippet may carry: http(s) and file URIs, a UNC path (`\\server\share`), or a
 * drive path (`X:\` or `X:/`), the forms the filesystem agent's `links` setting selects.
 * Anything else (`javascript:`, `data:`, a relative path) becomes ''.
 * UNC and drive values pass for copy and paste display, not as a safe href.
 */
const ALLOWED_LINK = /^(?:(?:https?|file):|\\\\|[A-Za-z]:[\\/])/i;

export function allowedLink(value: string | null | undefined): string {
  return typeof value === 'string' && ALLOWED_LINK.test(value) ? value : '';
}

/** The day of an RFC 3339 timestamp, `YYYY-MM-DD`, as the agent wrote it. */
function day(value: string | null): string | null {
  return value ? value.slice(0, 10) : null;
}

function nameOf(err: unknown): unknown {
  return typeof err === 'object' && err !== null ? (err as { name?: unknown }).name : undefined;
}

/** connection refused or DNS (`TypeError: fetch failed`), a timeout, an abort, a redirect. */
function isTransportError(err: unknown): boolean {
  const name = nameOf(err);
  return name === 'AbortError' || name === 'TimeoutError' || name === 'TypeError';
}

/** The error of a request that got no answer: `AbortSignal.timeout` rejects with TimeoutError. */
function unreachable(id: AgentSource, err: unknown): AgentSearchError {
  const kind = nameOf(err) === 'TimeoutError' ? 'timeout' : 'down';
  return new AgentSearchError(`${id} is unreachable`, kind);
}

async function discard(res: Response): Promise<void> {
  try {
    await res.body?.cancel();
  } catch {
    // Nothing to release.
  }
}

/** `promise`, or a rejection with the signal's reason as soon as `signal` aborts. */
export function untilAborted<T>(promise: Promise<T>, signal: AbortSignal | undefined): Promise<T> {
  if (!signal) return promise;
  if (signal.aborted) return Promise.reject(signal.reason);
  return new Promise<T>((resolve, reject) => {
    const onAbort = (): void => reject(signal.reason);
    signal.addEventListener('abort', onAbort, { once: true });
    promise.then(
      (value) => {
        signal.removeEventListener('abort', onAbort);
        resolve(value);
      },
      (err: unknown) => {
        signal.removeEventListener('abort', onAbort);
        reject(err);
      },
    );
  });
}

export class V1AgentClient implements AgentSearchClient {
  private readonly logger = new Logger(V1AgentClient.name);
  /** True from a passing health check until the next failed search. */
  private healthy = false;
  /** The health check in flight, shared by every search that waits for it. */
  private healthCheck: Promise<void> | null = null;

  constructor(private readonly cfg: AgentConfig) {}

  get id(): AgentSource {
    return this.cfg.id;
  }

  get displayName(): string {
    return this.cfg.displayName;
  }

  async search(question: string, options: AgentSearchOptions = {}): Promise<AgentSearchResult> {
    try {
      await untilAborted(this.ensureHealthy(options.requestId), options.signal);
      return await this.query(question, options);
    } catch (err) {
      // A disconnect of the caller says nothing about the agent; a late answer does.
      const { signal } = options;
      if (!signal?.aborted || signal.reason instanceof AgentLateError) this.healthy = false;
      throw err;
    }
  }

  private ensureHealthy(requestId: string | undefined): Promise<void> {
    if (this.healthy) return Promise.resolve();
    this.healthCheck ??= this.checkHealth(requestId)
      .then(() => {
        this.healthy = true;
      })
      .finally(() => {
        this.healthCheck = null;
      });
    return this.healthCheck;
  }

  private async checkHealth(requestId: string | undefined): Promise<void> {
    const { id } = this.cfg;
    const body = await this.request(
      '/healthz',
      {
        method: 'GET',
        headers: withRequestId({ accept: 'application/json' }, requestId),
        signal: AbortSignal.timeout(Math.min(this.cfg.timeoutMs, HEALTH_TIMEOUT_CAP_MS)),
      },
      undefined,
    );
    if (!isAgentHealth(body)) {
      throw new AgentSearchError(`${id} /healthz returned an invalid body`, 'down');
    }
    if (body.agent !== id) {
      throw new AgentSearchError(`${id} /healthz names another agent`, 'down');
    }
    if (body.contract !== this.cfg.contract) {
      throw new AgentSearchError(
        `${id} /healthz reports a contract other than ${this.cfg.contract}`,
        'down',
      );
    }
  }

  private async query(question: string, options: AgentSearchOptions): Promise<AgentSearchResult> {
    const { id } = this.cfg;
    const body = await this.request(
      '/v1/search',
      {
        method: 'POST',
        headers: withRequestId(
          { 'content-type': 'application/json', accept: 'application/json' },
          options.requestId,
        ),
        body: JSON.stringify({ query: question, top_k: options.topK ?? this.cfg.topK }),
        signal: combineSignals(AbortSignal.timeout(this.cfg.timeoutMs), options.signal),
      },
      options.signal,
    );
    const raw = (body as { hits?: unknown } | null)?.hits;
    if (typeof body !== 'object' || body === null || !Array.isArray(raw)) {
      throw new AgentSearchError(`${id} /v1/search returned an invalid body`, 'failed');
    }
    const hits = this.validHits(raw);
    const mapped = hits.map((hit) => this.toSnippet(hit));
    const snippets = applyScoreFloor(mapped, this.cfg.scoreFloor, this.logger, id);
    const questionFilter = this.questionFilter(
      (body as { question_filter?: unknown }).question_filter,
    );
    return questionFilter ? { snippets, questionFilter } : { snippets };
  }

  /** The agent's `question_filter` in the web contract's shape; undefined when absent or invalid. */
  private questionFilter(raw: unknown): QuestionFilter | undefined {
    if (raw === undefined || raw === null) return undefined;
    if (!isAgentQuestionFilter(raw)) {
      this.logger.warn(`${this.cfg.id}: dropped a question_filter that breaks the contract`);
      return undefined;
    }
    return {
      source: this.cfg.id,
      applied: raw.applied,
      dateFrom: raw.date_from,
      dateTo: raw.date_to,
      fileTypes: [...raw.file_types],
    };
  }

  /**
   * One request to the agent: the parsed JSON body of a 2xx answer. `callerSignal` is the
   * caller's own signal: its abort is rethrown as is, any other transport failure is
   * "unreachable".
   */
  private async request(
    path: '/healthz' | '/v1/search',
    init: RequestInit,
    callerSignal: AbortSignal | undefined,
  ): Promise<unknown> {
    const { id } = this.cfg;
    // An error answer to the health check: no usable agent there.
    const kind = path === '/healthz' ? 'down' : 'failed';
    let res: Response;
    try {
      res = await fetch(`${this.cfg.endpoint}${path}`, { ...init, redirect: 'error' });
    } catch (err) {
      if (callerSignal?.aborted) throw err;
      throw unreachable(id, err);
    }
    if (res.status === 503) {
      await discard(res);
      throw new AgentSearchError(`${id} is unavailable (HTTP 503)`, kind);
    }
    if (!res.ok) {
      await discard(res);
      throw new AgentSearchError(`${id} ${path} returned HTTP ${res.status}`, kind);
    }
    try {
      return await res.json();
    } catch (err) {
      if (callerSignal?.aborted) throw err;
      // A timeout while the body streams in is still "unreachable"; a SyntaxError quotes the body.
      if (isTransportError(err)) throw unreachable(id, err);
      throw new AgentSearchError(`${id} ${path} returned an invalid body`, kind);
    }
  }

  /** The hits that keep the contract, first of each `n`; a warning counts the rest. */
  private validHits(raw: unknown[]): AgentSearchHit[] {
    const seen = new Set<number>();
    const kept: AgentSearchHit[] = [];
    for (const hit of raw) {
      if (!isAgentSearchHit(hit) || seen.has(hit.n)) continue;
      seen.add(hit.n);
      kept.push(hit);
    }
    const dropped = raw.length - kept.length;
    if (dropped > 0) {
      this.logger.warn(
        `${this.cfg.id}: dropped ${dropped}/${raw.length} hit(s) that break the contract or repeat a rank`,
      );
    }
    return kept;
  }

  private toSnippet(hit: AgentSearchHit): Snippet {
    const { id } = this.cfg;
    const doc = hit.document;
    const snippet: Snippet = {
      id: `${id}-${hit.n}-${hit.chunk_index}`,
      source: id,
      title: doc.title || doc.path || '',
      url: allowedLink(doc.source_url),
      score: hit.score,
      text: hit.text,
      metadata: this.metadata(hit),
    };
    const images = this.images(hit.images);
    if (images) snippet.images = images;
    rememberDocumentId(snippet, doc.id);
    return snippet;
  }

  /** The flat `extra` without reserved keys, then the document's path and days. */
  private metadata(hit: AgentSearchHit): Snippet['metadata'] {
    const metadata: Snippet['metadata'] = {};
    for (const [key, value] of Object.entries(hit.extra)) {
      if (RESERVED_METADATA_KEYS.has(key)) continue;
      // Snippet metadata holds no booleans.
      metadata[key] = typeof value === 'boolean' ? String(value) : value;
    }
    const doc = hit.document;
    if (doc.path !== null) metadata['path'] = doc.path;
    const modified = day(doc.modified_at);
    if (modified !== null) metadata['modified_at'] = modified;
    const created = day(doc.created_at);
    if (created !== null) metadata['created_at'] = created;
    return metadata;
  }

  /**
   * The hit's images behind the API media proxy, `/api/media/{agent}/{media_id}`, first of each
   * id; undefined when the agent has no `media` capability or sent none, so a text-only snippet
   * has no `images` key.
   */
  private images(raw: AgentSearchImage[]): SnippetImage[] | undefined {
    if (!this.cfg.capabilities.includes('media') || raw.length === 0) return undefined;
    const seen = new Set<string>();
    const images: SnippetImage[] = [];
    for (const img of raw) {
      if (seen.has(img.media_id)) continue;
      seen.add(img.media_id);
      const sourceUrl = allowedLink(img.source_url);
      images.push({
        id: img.media_id,
        url: `/api/media/${this.cfg.id}/${img.media_id}`,
        ...(img.file_name ? { fileName: img.file_name } : {}),
        caption: img.caption ?? null,
        ...(img.mime ? { mime: img.mime } : {}),
        width: img.width ?? null,
        height: img.height ?? null,
        ...(sourceUrl ? { sourceUrl } : {}),
      });
    }
    return images.length > 0 ? images : undefined;
  }
}

/** One client per enabled agent, in the order of `agents` (registry order). */
export function createAgentClients(
  agents: Partial<Record<AgentSource, AgentConfig>>,
): ReadonlyMap<AgentSource, AgentSearchClient> {
  const clients = new Map<AgentSource, AgentSearchClient>();
  for (const cfg of Object.values(agents)) {
    if (cfg) clients.set(cfg.id, new V1AgentClient(cfg));
  }
  return clients;
}
