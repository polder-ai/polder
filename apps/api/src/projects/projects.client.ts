/**
 * HTTP client of the projects agent's /projects routes (ADR 0017): status, list, store,
 * list documents, delete a document or a project, search, and calculate (#319, ADR 0023: a
 * streamed NDJSON answer, read line by line); and of its /uploads routes
 * (ADR 0020): write one file into the shared documents folder, its status, and its deletion,
 * behind the same token. The agent is the one that declares the `projects` capability
 * (projects.module.ts); the base URL is its endpoint, the timeout `projects.timeoutMs`. Project and document ids are
 * UUIDv4 strings the gateway generated; the agent never sees a name or a user id.
 *
 * Every call carries the agent's per-run bearer token (POLDER_FILESYSTEM_PROJECTS_TOKEN,
 * PROJECTS_AGENT_AUTH). Without a token, or with an endpoint off loopback, no call is made at
 * all: the client throws ProjectsAgentUnavailableError, which the routes answer with 503
 * `project_agent_unavailable` (fail closed). Redirects are refused (`redirect: 'error'`), so
 * the header never follows one elsewhere.
 *
 * Errors:
 *   - connection refused, timeout, abort, or HTTP 503: ProjectsAgentUnavailableError (for
 *     startCalculation: 429 `calculation_busy` is ProjectsCalculationBusyError, its time limit
 *     ProjectsCalculationTimeoutError, and an abort by the caller is rethrown as it is);
 *   - any other non-2xx: ProjectsAgentHttpError with the status and the agent's `detail`;
 *   - a 2xx body that does not have the contract's shape: ProjectsAgentResponseError.
 * Nothing here logs a document's bytes, text, or name: ids, sizes and status codes only.
 */

import { Inject, Injectable, Logger, Optional } from '@nestjs/common';
import {
  type CalculationNote,
  type CalculationOperation,
  type CalculationRefusal,
  type CalculationResult,
  type CalculationRowStatus,
  type CalculationUnitKind,
  type IndexPhase,
  type IndexStatus,
  type ProjectDocumentErrorCode,
  type ProjectDocumentStatus,
  type UploadStatus,
  isCalculationNote,
  isCalculationOperation,
  isCalculationRefusal,
  isCalculationRowStatus,
  isCalculationUnitKind,
  isProjectDocumentErrorCode,
  isProjectDocumentStatus,
  isUploadStatus,
} from '@polder-ai/shared-types';

import { combineSignals } from '../common/abort-signals';
import { withRequestId } from '../common/request-context';
import { retryAfterSeconds } from '../common/retry-after';
import {
  type AgentEndpointConfig,
  DEFAULT_PROJECT_CALCULATE_TIMEOUT_MS,
  type ProjectsConfig,
  isLoopbackHost,
} from '../config/configuration';

import {
  PROJECTS_AGENT_AUTH,
  PROJECTS_AGENT_CONFIG,
  PROJECTS_CONFIG,
  type ProjectsAgentAuth,
} from './projects.tokens';

/** The agent cannot be reached, does not serve projects (503), or the gateway has no token. */
export class ProjectsAgentUnavailableError extends Error {
  constructor(
    /**
     * `no projects token` (nothing sent), `HTTP 503` (the agent answered and did nothing), or
     * `unreachable`: a refused or lost connection or a timeout, after which a change the request
     * asked for may or may not have happened.
     */
    public readonly reason: string,
    cause?: unknown,
  ) {
    super(`filesystem agent projects unavailable: ${reason}`);
    this.name = 'ProjectsAgentUnavailableError';
    if (cause !== undefined) {
      (this as Error & { cause?: unknown }).cause = cause;
    }
  }
}

/** The agent answered with a non-2xx status other than 503. */
export class ProjectsAgentHttpError extends Error {
  constructor(
    public readonly status: number,
    /** The agent's `detail` code (`too_large`, `type_not_allowed`, …), or '' when absent. */
    public readonly detail: string,
  ) {
    super(`filesystem agent projects returned HTTP ${status}${detail ? ` (${detail})` : ''}`);
    this.name = 'ProjectsAgentHttpError';
  }
}

/** The agent answered 2xx with a body that does not match the contract. */
export class ProjectsAgentResponseError extends Error {
  constructor(route: string) {
    super(`filesystem agent projects: unexpected answer of ${route}`);
    this.name = 'ProjectsAgentResponseError';
  }
}

/**
 * The agent runs another calculation (HTTP 429 `calculation_busy`): one at a time.
 * `retryAfterS` is the agent's `Retry-After`, when it sent one.
 */
export class ProjectsCalculationBusyError extends Error {
  constructor(readonly retryAfterS?: number) {
    super('filesystem agent projects: another calculation is running');
    this.name = 'ProjectsCalculationBusyError';
  }
}

/** The calculation took longer than `projects.calculateTimeoutMs`. */
export class ProjectsCalculationTimeoutError extends Error {
  constructor() {
    super('filesystem agent projects: the calculation took longer than its time limit');
    this.name = 'ProjectsCalculationTimeoutError';
  }
}

/** Body of `POST /projects/{pid}/calculate`. */
export interface AgentCalculationBody {
  /** The user's question: the agent's model reads it to know what to calculate. */
  question: string;
  language: 'en' | 'nl';
  /** The project's documents, in the order the rows come back (see calculation-order.ts). */
  documentIds: string[];
  /** `documentIds` are in the order of their periods: `change` may go from first to last. */
  ordered: boolean;
  /**
   * Per document, in the order of `documentIds`, the period or date read from its display name
   * (calculation-order.ts `periodKey`), or null: what a question about some periods is compared
   * with (#353). Never the name itself: the agent does not know names (ADR 0017).
   */
  periods?: (AgentPeriodKey | null)[];
}

/** A document's period as calculation-order.ts reads it: `date` [y, m, d] or `period:year` [y, n]. */
export interface AgentPeriodKey {
  kind: string;
  parts: number[];
}

/** What the agent understood the question to ask. */
export interface AgentCalculationRequest {
  item: string;
  measure: string | null;
  operations: CalculationOperation[];
}

/** One row of the agent's result: what one document gave. Text fields are document data. */
export interface AgentCalculationRow {
  documentId: string;
  status: CalculationRowStatus;
  /** The exact decimal ("0.214"), for a `used` row; else null. */
  value: string | null;
  unit: string | null;
  /** With a `unit`: a price per it (`per`) or an amount of it; absent when the agent sent none. */
  unitKind?: CalculationUnitKind;
  currency: string | null;
  /** Where the value was found (at most 200 characters), or null. */
  excerpt: string | null;
}

/** One figure of the agent's result: the contract's, plus the rounded percentage to show. */
export interface AgentCalculationFigure extends CalculationResult {
  /** For `change`: the percentage rounded, signed, in the answer's notation ("+3,4"). */
  percentDisplay?: string;
}

/** The agent's `result` line. */
export interface AgentCalculationResult {
  request: AgentCalculationRequest | null;
  /** In the order of AgentCalculationBody.documentIds. */
  rows: AgentCalculationRow[];
  results: AgentCalculationFigure[];
  /** Operations left out, and why. */
  notes: CalculationNote[];
  currency: string | null;
  unit: string | null;
  /** With a `unit`: a price per it (`per`) or an amount of it; absent when the agent sent none. */
  unitKind?: CalculationUnitKind;
  documentsUsed: number;
  documentsTotal: number;
  /** How many documents the question's periods selected (#353); absent or null: every one. */
  documentsSelected?: number | null;
  /**
   * A short text to add after the figures (checked by the agent), or null for none. It may
   * hold `{lowest_document}`, `{highest_document}`, `{first_document}` and `{last_document}`,
   * which the gateway replaces by display names: the agent never knows them.
   */
  explanation: string | null;
  refusal: CalculationRefusal | null;
}

/** One line of the agent's NDJSON answer to `POST /projects/{pid}/calculate`. */
export type AgentCalculationEvent =
  | { type: 'request'; request: AgentCalculationRequest }
  | { type: 'progress'; done: number; total: number }
  | { type: 'result'; result: AgentCalculationResult }
  | { type: 'error'; code: string };

/** Answer of `GET /projects/status`, as far as the gateway uses it. */
export interface AgentProjectsStatus {
  available: boolean;
  /** The agent has calculations turned on (`projects.calculation.enabled`). */
  calculate: boolean;
}

/** Answer of `PUT /projects/{pid}/documents/{did}`. */
export interface AgentStoredDocument {
  id: string;
  status: ProjectDocumentStatus;
  sha256: string;
  sizeBytes: number;
}

/** One entry of `GET /projects/{pid}/documents`. */
export interface AgentDocumentStatus {
  id: string;
  status: ProjectDocumentStatus;
  /** Null unless failed; an unknown code from a newer agent reads as null. */
  errorCode: ProjectDocumentErrorCode | null;
}

/** One hit of `POST /projects/{pid}/search`. */
export interface AgentProjectHit {
  documentId: string;
  chunkId: string | number;
  text: string;
  score: number;
}

/** Answer of `PUT /uploads/{id}`: what the agent wrote into the documents folder. */
export interface AgentStoredUpload {
  id: string;
  /** The file name the agent generated, inside its uploads folder. Never logged. */
  storedName: string;
  sha256: string;
  sizeBytes: number;
}

/** Answer of `GET /uploads/{id}`. */
export interface AgentUploadStatus {
  id: string;
  status: UploadStatus;
  /** Null unless failed; an unknown code from a newer agent reads as null. */
  errorCode: ProjectDocumentErrorCode | null;
  storedName: string;
  /** The shared index run's progress; null fields while no run is going. */
  index: Pick<IndexStatus, 'phase' | 'filesDone' | 'filesTotal'>;
}

/** Header that carries the upload's file name to the agent, percent-encoded UTF-8. */
export const UPLOAD_NAME_HEADER = 'x-polder-upload-name';

const INDEX_PHASES: ReadonlySet<unknown> = new Set(['scan', 'parse', 'classify', 'embed']);

function countOrNull(value: unknown): number | null {
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= 0 ? value : null;
}

/** Per-call options: the request id to forward and a signal that aborts the call. */
export interface ProjectsCallOptions {
  requestId?: string;
  signal?: AbortSignal;
}

/** Longest wait for `GET /projects/status`: the capabilities route must stay fast. */
const STATUS_TIMEOUT_CAP_MS = 5_000;

function isNetworkError(err: unknown): boolean {
  // Native fetch surfaces connection refused/DNS as `TypeError: fetch failed`; timeouts and
  // aborts as a DOMException named AbortError or TimeoutError. Checked by name, not by
  // `instanceof Error`: a DOMException from another realm is not an Error there.
  if (typeof err !== 'object' || err === null) return false;
  const { name, message } = err as { name?: unknown; message?: unknown };
  if (name === 'AbortError' || name === 'TimeoutError') return true;
  return name === 'TypeError' && typeof message === 'string' && /fetch failed/i.test(message);
}

/** True when the host of the URL `endpoint` is loopback (127.0.0.1, localhost, ::1). */
function isLoopbackEndpoint(endpoint: string): boolean {
  try {
    const host = new URL(endpoint).hostname.replace(/^\[(.*)\]$/, '$1');
    return isLoopbackHost(host);
  } catch {
    return false;
  }
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

/** Longest NDJSON line of a calculation, in characters: a result of 50 rows is far below. */
const MAX_CALCULATION_LINE = 1_000_000;

/** Longest text field the gateway keeps from a calculation line (item, unit, explanation …). */
const MAX_CALCULATION_TEXT = 4_000;

/**
 * An exact decimal as the agent writes it: optional minus, digits, optional fraction. An
 * average carries up to 50 significant digits, so the bound is well above that.
 */
const DECIMAL = /^-?[0-9]{1,80}(?:\.[0-9]{1,80})?$/;

/** A rounded figure as the agent shows it: digits with `.` and `,`, an optional sign. */
const DISPLAY = /^[+-]?[0-9][0-9.,]{0,60}$/;

const CALCULATION_ROUTE = 'POST /projects/{pid}/calculate';

function textOrNull(value: unknown): string | null | undefined {
  if (value === null || value === undefined) return null;
  return typeof value === 'string' && value.length <= MAX_CALCULATION_TEXT ? value : undefined;
}

/**
 * A unit kind; null when there is none (an agent before #452 sends none) or when it is a kind
 * this gateway does not know (a newer agent's), which then reads as no kind; undefined when it
 * is not a string at all.
 */
function unitKindOrNull(value: unknown): CalculationUnitKind | null | undefined {
  if (value === null || value === undefined) return null;
  if (typeof value !== 'string') return undefined;
  return isCalculationUnitKind(value) ? value : null;
}

function countOf(value: unknown): number | undefined {
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= 0 ? value : undefined;
}

function parseCalculationRequest(raw: unknown): AgentCalculationRequest | null | undefined {
  if (raw === null || raw === undefined) return null;
  if (!isRecord(raw)) return undefined;
  const item = raw['item'];
  const measure = textOrNull(raw['measure']);
  const operations = raw['operations'];
  if (
    typeof item !== 'string' ||
    item.length > MAX_CALCULATION_TEXT ||
    measure === undefined ||
    !Array.isArray(operations) ||
    !operations.every(isCalculationOperation)
  ) {
    return undefined;
  }
  return { item, measure, operations: [...operations] };
}

function parseCalculationRow(raw: unknown): AgentCalculationRow | undefined {
  if (!isRecord(raw)) return undefined;
  const documentId = raw['documentId'];
  const status = raw['status'];
  const value = raw['value'] ?? null;
  const unit = textOrNull(raw['unit']);
  const unitKind = unitKindOrNull(raw['unitKind']);
  const currency = textOrNull(raw['currency']);
  const excerpt = textOrNull(raw['excerpt']);
  if (
    typeof documentId !== 'string' ||
    !isCalculationRowStatus(status) ||
    (value !== null && (typeof value !== 'string' || !DECIMAL.test(value))) ||
    (status === 'used' && value === null) ||
    unit === undefined ||
    unitKind === undefined ||
    currency === undefined ||
    excerpt === undefined
  ) {
    return undefined;
  }
  const row: AgentCalculationRow = { documentId, status, value, unit, currency, excerpt };
  if (unitKind !== null) row.unitKind = unitKind;
  return row;
}

function idOrNull(value: unknown): string | null | undefined {
  if (value === null || value === undefined) return null;
  return typeof value === 'string' && value.length <= 64 ? value : undefined;
}

function parseCalculationResultFigure(raw: unknown): AgentCalculationFigure | undefined {
  if (!isRecord(raw)) return undefined;
  const operation = raw['operation'];
  const value = raw['value'];
  const display = raw['display'];
  const percent = raw['percent'] ?? null;
  const percentDisplay = raw['percentDisplay'] ?? null;
  const documentIds = raw['documentIds'] ?? [];
  const from = idOrNull(raw['fromDocumentId']);
  const to = idOrNull(raw['toDocumentId']);
  if (
    !isCalculationOperation(operation) ||
    typeof value !== 'string' ||
    !DECIMAL.test(value) ||
    typeof display !== 'string' ||
    !DISPLAY.test(display) ||
    (percent !== null && (typeof percent !== 'string' || !DECIMAL.test(percent))) ||
    (percentDisplay !== null &&
      (typeof percentDisplay !== 'string' || !DISPLAY.test(percentDisplay))) ||
    !Array.isArray(documentIds) ||
    documentIds.length > 1000 ||
    !documentIds.every((id) => typeof id === 'string' && id.length <= 64) ||
    from === undefined ||
    to === undefined
  ) {
    return undefined;
  }
  const figure: AgentCalculationFigure = { operation, value, display };
  if (documentIds.length > 0) figure.documentIds = [...(documentIds as string[])];
  if (from !== null) figure.fromDocumentId = from;
  if (to !== null) figure.toDocumentId = to;
  if (percent !== null) figure.percent = percent as string;
  if (percentDisplay !== null) figure.percentDisplay = percentDisplay as string;
  return figure;
}

function parseCalculationResult(raw: Record<string, unknown>): AgentCalculationResult | undefined {
  const request = parseCalculationRequest(raw['request']);
  const rows = Array.isArray(raw['rows']) ? raw['rows'].map(parseCalculationRow) : undefined;
  const results = Array.isArray(raw['results'])
    ? raw['results'].map(parseCalculationResultFigure)
    : undefined;
  const currency = textOrNull(raw['currency']);
  const unit = textOrNull(raw['unit']);
  const unitKind = unitKindOrNull(raw['unitKind']);
  const explanation = textOrNull(raw['explanation']);
  const refusal = raw['refusal'] ?? null;
  const notes = raw['notes'] ?? [];
  const documentsUsed = countOf(raw['documentsUsed']);
  const documentsTotal = countOf(raw['documentsTotal']);
  // Absent from an agent before #353; null without a selection.
  const selected = raw['documentsSelected'] ?? null;
  const documentsSelected = selected === null ? null : countOf(selected);
  if (
    request === undefined ||
    rows === undefined ||
    rows.some((r) => r === undefined) ||
    results === undefined ||
    results.some((r) => r === undefined) ||
    currency === undefined ||
    unit === undefined ||
    unitKind === undefined ||
    explanation === undefined ||
    (refusal !== null && !isCalculationRefusal(refusal)) ||
    !Array.isArray(notes) ||
    !notes.every(isCalculationNote) ||
    documentsUsed === undefined ||
    documentsTotal === undefined ||
    documentsSelected === undefined
  ) {
    return undefined;
  }
  const result: AgentCalculationResult = {
    request,
    rows: rows as AgentCalculationRow[],
    results: results as AgentCalculationFigure[],
    notes: [...(notes as CalculationNote[])],
    currency,
    unit,
    documentsUsed,
    documentsTotal,
    explanation,
    refusal: refusal as CalculationRefusal | null,
  };
  if (unitKind !== null) result.unitKind = unitKind;
  if (documentsSelected !== null) result.documentsSelected = documentsSelected;
  return result;
}

/**
 * One NDJSON line of a calculation as an event; null for a line of a type this gateway does not
 * know (a newer agent), which is skipped. Throws ProjectsAgentResponseError for a line that is
 * not JSON or breaks the contract.
 */
export function parseCalculationLine(line: string): AgentCalculationEvent | null {
  let raw: unknown;
  try {
    raw = JSON.parse(line);
  } catch {
    throw new ProjectsAgentResponseError(CALCULATION_ROUTE);
  }
  if (!isRecord(raw)) throw new ProjectsAgentResponseError(CALCULATION_ROUTE);
  switch (raw['type']) {
    case 'request': {
      const request = parseCalculationRequest(raw['request']);
      if (!request) throw new ProjectsAgentResponseError(CALCULATION_ROUTE);
      return { type: 'request', request };
    }
    case 'progress': {
      const done = countOf(raw['done']);
      const total = countOf(raw['total']);
      if (done === undefined || total === undefined || done > total) {
        throw new ProjectsAgentResponseError(CALCULATION_ROUTE);
      }
      return { type: 'progress', done, total };
    }
    case 'result': {
      const result = parseCalculationResult(raw);
      if (!result) throw new ProjectsAgentResponseError(CALCULATION_ROUTE);
      return { type: 'result', result };
    }
    case 'error': {
      const code = raw['code'];
      if (typeof code !== 'string') throw new ProjectsAgentResponseError(CALCULATION_ROUTE);
      return { type: 'error', code: code.slice(0, 64) };
    }
    default:
      return null;
  }
}

/**
 * The lines of an NDJSON body, decoded as UTF-8 across chunk boundaries: a line split over two
 * chunks (or a character split inside one) comes out whole. Blank lines are skipped, a trailing
 * `\r` is dropped, and a last line without a newline still counts. A line longer than
 * MAX_CALCULATION_LINE throws ProjectsAgentResponseError.
 */
export async function* ndjsonLines(
  body: ReadableStream<Uint8Array>,
  route = CALCULATION_ROUTE,
): AsyncGenerator<string> {
  const reader = body.getReader();
  const decoder = new TextDecoder('utf-8');
  let buffer = '';
  try {
    for (;;) {
      const { done, value } = await reader.read();
      buffer += done ? decoder.decode() : decoder.decode(value, { stream: true });
      let newline = buffer.indexOf('\n');
      while (newline >= 0) {
        const line = buffer.slice(0, newline).replace(/\r$/, '');
        buffer = buffer.slice(newline + 1);
        if (line.trim().length > 0) yield line;
        newline = buffer.indexOf('\n');
      }
      if (buffer.length > MAX_CALCULATION_LINE) throw new ProjectsAgentResponseError(route);
      if (done) break;
    }
    const last = buffer.replace(/\r$/, '');
    if (last.trim().length > 0) yield last;
  } finally {
    // Stops the body when the reader leaves early (abort, error, or a consumer that stopped).
    reader.cancel().catch(() => undefined);
  }
}

/** The events of a calculation's NDJSON body; errors pass through `failure` first. */
async function* calculationEvents(
  body: ReadableStream<Uint8Array>,
  failure: (err: unknown) => unknown,
): AsyncGenerator<AgentCalculationEvent> {
  try {
    for await (const line of ndjsonLines(body)) {
      const event = parseCalculationLine(line);
      if (event) yield event;
    }
  } catch (err) {
    throw failure(err);
  }
}

@Injectable()
export class ProjectsAgentClient {
  private readonly logger = new Logger(ProjectsAgentClient.name);

  /** The agent's credential, or null: none configured, or an endpoint off loopback. */
  private readonly auth: ProjectsAgentAuth | null;

  /** Set after the one warning about a refused token (once per process). */
  private refusalWarned = false;

  /** The projects agent's endpoint; only used while `auth` is set. */
  private readonly endpoint: string;

  constructor(
    @Inject(PROJECTS_CONFIG) private readonly cfg: ProjectsConfig,
    /** Null when no agent serves projects (ADR 0025): projects are unavailable. */
    @Inject(PROJECTS_AGENT_CONFIG) agent: AgentEndpointConfig | null,
    @Optional() @Inject(PROJECTS_AGENT_AUTH) auth?: ProjectsAgentAuth | null,
  ) {
    this.endpoint = agent?.endpoint ?? '';
    if (agent === null) {
      if (auth) {
        this.logger.warn('no agent serves projects, so projects are unavailable');
      }
      this.auth = null;
      return;
    }
    const loopback = isLoopbackEndpoint(agent.endpoint);
    if (auth && !loopback) {
      this.logger.warn(
        'the projects agent endpoint is not a loopback address: the gateway does not send the ' +
          'projects token there, so projects are unavailable',
      );
    }
    this.auth = auth && loopback ? auth : null;
  }

  /** True when the gateway holds a token it may send: without one every call fails closed. */
  get configured(): boolean {
    return this.auth !== null;
  }

  /** `GET /projects/status`: true when the agent serves projects. Never throws. */
  async status(): Promise<boolean> {
    return (await this.features()).available;
  }

  /**
   * `GET /projects/status`: whether the agent serves projects, and whether it calculates
   * (`calculate: true`, only while it serves projects). Never throws: a failure is neither.
   */
  async features(): Promise<AgentProjectsStatus> {
    try {
      const body = await this.call('GET', '/projects/status', {
        timeoutMs: Math.min(this.cfg.timeoutMs, STATUS_TIMEOUT_CAP_MS),
      });
      const available = isRecord(body) && body['available'] === true;
      return { available, calculate: available && body['calculate'] === true };
    } catch {
      return { available: false, calculate: false };
    }
  }

  /** `GET /projects`: the ids of every project the agent holds files for. */
  async listProjects(options: ProjectsCallOptions = {}): Promise<string[]> {
    const body = await this.call('GET', '/projects', options);
    const ids = isRecord(body) ? body['projects'] : undefined;
    if (!Array.isArray(ids) || !ids.every((id) => typeof id === 'string')) {
      throw new ProjectsAgentResponseError('GET /projects');
    }
    return ids as string[];
  }

  /**
   * `PUT /projects/{pid}/documents/{did}?ext=&max_bytes=`: stores the raw bytes; the agent queues
   * them. `maxBytes` is the size cap that applies (the `projects.maxFileSizeMb` setting, in
   * bytes): the agent checks the body against it instead of its own config.yaml value, so the
   * two cannot disagree.
   */
  async putDocument(
    projectId: string,
    documentId: string,
    extension: string,
    bytes: Buffer,
    maxBytes: number,
    options: ProjectsCallOptions = {},
  ): Promise<AgentStoredDocument> {
    return this.putDocumentAt(
      this.projectPath(projectId),
      documentId,
      extension,
      bytes,
      maxBytes,
      options,
    );
  }

  private async putDocumentAt(
    base: string,
    documentId: string,
    extension: string,
    bytes: Buffer,
    maxBytes: number,
    options: ProjectsCallOptions,
  ): Promise<AgentStoredDocument> {
    const query = new URLSearchParams({ ext: extension, max_bytes: String(Math.floor(maxBytes)) });
    const route = `${base}/documents/${encodeURIComponent(documentId)}?${query.toString()}`;
    const body = await this.call('PUT', route, { ...options, bytes });
    if (
      !isRecord(body) ||
      body['id'] !== documentId ||
      !isProjectDocumentStatus(body['status']) ||
      typeof body['sha256'] !== 'string' ||
      typeof body['sizeBytes'] !== 'number'
    ) {
      throw new ProjectsAgentResponseError('PUT {base}/documents/{did}');
    }
    return {
      id: documentId,
      status: body['status'],
      sha256: body['sha256'],
      sizeBytes: body['sizeBytes'],
    };
  }

  /** `GET /projects/{pid}/documents`: the live status of each stored document. */
  async listDocuments(
    projectId: string,
    options: ProjectsCallOptions = {},
  ): Promise<AgentDocumentStatus[]> {
    return this.listDocumentsAt(this.projectPath(projectId), options);
  }

  private async listDocumentsAt(
    base: string,
    options: ProjectsCallOptions,
  ): Promise<AgentDocumentStatus[]> {
    const body = await this.call('GET', `${base}/documents`, options);
    const docs = isRecord(body) ? body['documents'] : undefined;
    if (!Array.isArray(docs)) {
      throw new ProjectsAgentResponseError('GET /projects/{pid}/documents');
    }
    return docs.map((doc: unknown) => {
      if (
        !isRecord(doc) ||
        typeof doc['id'] !== 'string' ||
        !isProjectDocumentStatus(doc['status'])
      ) {
        throw new ProjectsAgentResponseError('GET /projects/{pid}/documents');
      }
      const code = doc['errorCode'];
      return {
        id: doc['id'],
        status: doc['status'],
        errorCode: isProjectDocumentErrorCode(code) ? code : null,
      };
    });
  }

  /**
   * `DELETE /projects/{pid}/documents/{did}`: true when the agent deleted it, false when it did
   * not know it (404 `not_found`), so a retry of a half-done delete succeeds.
   */
  async deleteDocument(
    projectId: string,
    documentId: string,
    options: ProjectsCallOptions = {},
  ): Promise<boolean> {
    try {
      await this.call('DELETE', this.documentPath(projectId, documentId), options);
      return true;
    } catch (err) {
      if (err instanceof ProjectsAgentHttpError && err.status === 404) return false;
      throw err;
    }
  }

  /** `DELETE /projects/{pid}`: removes the whole project (idempotent). Returns the agent's count. */
  async deleteProject(projectId: string, options: ProjectsCallOptions = {}): Promise<number> {
    const body = await this.call('DELETE', this.projectPath(projectId), options);
    const count = isRecord(body) ? body['deletedDocuments'] : undefined;
    return typeof count === 'number' ? count : 0;
  }

  /** `POST /projects/{pid}/search`: the best `topK` chunks of the project's ready documents. */
  async search(
    projectId: string,
    query: string,
    topK: number,
    options: ProjectsCallOptions = {},
  ): Promise<AgentProjectHit[]> {
    return this.searchAt(this.projectPath(projectId), query, topK, options);
  }

  private async searchAt(
    base: string,
    query: string,
    topK: number,
    options: ProjectsCallOptions,
  ): Promise<AgentProjectHit[]> {
    const body = await this.call('POST', `${base}/search`, {
      ...options,
      json: { query, topK },
    });
    const hits = isRecord(body) ? body['hits'] : undefined;
    if (!Array.isArray(hits)) {
      throw new ProjectsAgentResponseError('POST /projects/{pid}/search');
    }
    const out: AgentProjectHit[] = [];
    for (const hit of hits as unknown[]) {
      if (
        !isRecord(hit) ||
        typeof hit['documentId'] !== 'string' ||
        typeof hit['text'] !== 'string' ||
        typeof hit['score'] !== 'number' ||
        (typeof hit['chunkId'] !== 'string' && typeof hit['chunkId'] !== 'number')
      ) {
        throw new ProjectsAgentResponseError('POST /projects/{pid}/search');
      }
      out.push({
        documentId: hit['documentId'],
        chunkId: hit['chunkId'],
        text: hit['text'],
        score: hit['score'],
      });
    }
    return out;
  }

  /**
   * `PUT /uploads/{id}?ext=&max_bytes=`: the agent writes the bytes into the shared documents
   * folder under a name it generates from `fileName` (a suggestion, sent percent-encoded in
   * UPLOAD_NAME_HEADER, never in the URL) and queues an index run. `maxBytes` as in putDocument.
   */
  async putUpload(
    uploadId: string,
    extension: string,
    bytes: Buffer,
    maxBytes: number,
    fileName: string,
    options: ProjectsCallOptions = {},
  ): Promise<AgentStoredUpload> {
    const query = new URLSearchParams({ ext: extension, max_bytes: String(Math.floor(maxBytes)) });
    const route = `${this.uploadPath(uploadId)}?${query.toString()}`;
    const body = await this.call('PUT', route, {
      ...options,
      bytes,
      headers: { [UPLOAD_NAME_HEADER]: encodeURIComponent(fileName) },
    });
    if (
      !isRecord(body) ||
      body['id'] !== uploadId ||
      typeof body['storedName'] !== 'string' ||
      body['storedName'].length === 0 ||
      typeof body['sha256'] !== 'string' ||
      typeof body['sizeBytes'] !== 'number'
    ) {
      throw new ProjectsAgentResponseError('PUT /uploads/{id}');
    }
    return {
      id: uploadId,
      storedName: body['storedName'],
      sha256: body['sha256'],
      sizeBytes: body['sizeBytes'],
    };
  }

  /** `GET /uploads/{id}`: the upload's status and the index run's progress. */
  async getUpload(uploadId: string, options: ProjectsCallOptions = {}): Promise<AgentUploadStatus> {
    const body = await this.call('GET', this.uploadPath(uploadId), options);
    const index = isRecord(body) ? body['index'] : undefined;
    if (
      !isRecord(body) ||
      body['id'] !== uploadId ||
      !isUploadStatus(body['status']) ||
      typeof body['storedName'] !== 'string' ||
      !isRecord(index)
    ) {
      throw new ProjectsAgentResponseError('GET /uploads/{id}');
    }
    const code = body['errorCode'];
    const phase = index['phase'];
    return {
      id: uploadId,
      status: body['status'],
      errorCode: isProjectDocumentErrorCode(code) ? code : null,
      storedName: body['storedName'],
      index: {
        phase: INDEX_PHASES.has(phase) ? (phase as IndexPhase) : null,
        filesDone: countOrNull(index['filesDone']),
        filesTotal: countOrNull(index['filesTotal']),
      },
    };
  }

  /**
   * `DELETE /uploads/{id}`: true when the agent removed the file, false when it was gone already
   * or the agent did not know the upload (404). A file someone changed stays: the agent answers
   * 409 `changed`, thrown as ProjectsAgentHttpError.
   */
  async deleteUpload(uploadId: string, options: ProjectsCallOptions = {}): Promise<boolean> {
    try {
      const body = await this.call('DELETE', this.uploadPath(uploadId), options);
      return isRecord(body) && body['fileRemoved'] === true;
    } catch (err) {
      if (err instanceof ProjectsAgentHttpError && err.status === 404) return false;
      throw err;
    }
  }

  /**
   * `POST /projects/{pid}/calculate`: starts the calculation and resolves once the agent
   * accepted it (its answer's status is in), so a refusal (busy, off) arrives before the
   * caller has sent anything to its own client. The result iterates the agent's NDJSON
   * answer, one event per line, as it arrives; lines of an unknown type are skipped.
   *
   * The whole call, reading included, has `projects.calculateTimeoutMs`; aborting
   * `options.signal` (the user pressed Stop) aborts the request to the agent, and so does a
   * consumer that stops iterating.
   *
   * Throws (starting): ProjectsCalculationBusyError (429 `calculation_busy`),
   * ProjectsAgentUnavailableError (unreachable, 503), ProjectsAgentHttpError (e.g. 404, or 409
   * `calculation_unavailable`), the caller's abort reason as it is. Throws (reading):
   * ProjectsCalculationTimeoutError (the time limit), ProjectsAgentUnavailableError,
   * ProjectsAgentResponseError (a line that breaks the contract), the caller's abort reason.
   */
  async startCalculation(
    projectId: string,
    body: AgentCalculationBody,
    options: ProjectsCallOptions = {},
  ): Promise<AsyncGenerator<AgentCalculationEvent>> {
    if (this.auth === null) {
      throw new ProjectsAgentUnavailableError('no projects token');
    }
    const timeout = AbortSignal.timeout(
      this.cfg.calculateTimeoutMs ?? DEFAULT_PROJECT_CALCULATE_TIMEOUT_MS,
    );
    const signal = combineSignals(timeout, options.signal);
    const failure = (err: unknown): unknown => {
      if (options.signal?.aborted) return options.signal.reason ?? err;
      if (timeout.aborted) return new ProjectsCalculationTimeoutError();
      if (isNetworkError(err)) return new ProjectsAgentUnavailableError('unreachable', err);
      return err;
    };
    const headers: Record<string, string> = withRequestId(
      {
        accept: 'application/x-ndjson',
        'content-type': 'application/json',
        Authorization: this.auth.header(),
      },
      options.requestId,
    );
    let res: Response;
    try {
      res = await fetch(`${this.endpoint}${this.projectPath(projectId)}/calculate`, {
        method: 'POST',
        headers,
        body: JSON.stringify(body),
        signal,
        redirect: 'error',
      });
    } catch (err) {
      throw failure(err);
    }
    if (!res.ok) {
      const detail = await detailOf(res);
      if (res.status === 429 && detail === 'calculation_busy') {
        throw new ProjectsCalculationBusyError(retryAfterSeconds(res));
      }
      if (res.status === 503) throw new ProjectsAgentUnavailableError('HTTP 503');
      this.warnRefused(res.status);
      throw new ProjectsAgentHttpError(res.status, detail);
    }
    if (!res.body) throw new ProjectsAgentResponseError(CALCULATION_ROUTE);
    return calculationEvents(res.body, failure);
  }

  /* ---- incognito sessions (ADR 0020): the agent's /ephemeral routes ---------------------- */

  /** `PUT /ephemeral/{sid}`: creates the session's directory; an upload never creates one. */
  async createSession(sessionId: string, options: ProjectsCallOptions = {}): Promise<void> {
    await this.call('PUT', this.sessionPath(sessionId), options);
  }

  /** `PUT /ephemeral/{sid}/documents/{did}?ext=&max_bytes=`: as putDocument, into the session. */
  async putSessionDocument(
    sessionId: string,
    documentId: string,
    extension: string,
    bytes: Buffer,
    maxBytes: number,
    options: ProjectsCallOptions = {},
  ): Promise<AgentStoredDocument> {
    return this.putDocumentAt(
      this.sessionPath(sessionId),
      documentId,
      extension,
      bytes,
      maxBytes,
      options,
    );
  }

  /** `GET /ephemeral/{sid}/documents`: the live status of each of the session's files. */
  async listSessionDocuments(
    sessionId: string,
    options: ProjectsCallOptions = {},
  ): Promise<AgentDocumentStatus[]> {
    return this.listDocumentsAt(this.sessionPath(sessionId), options);
  }

  /** `DELETE /ephemeral/{sid}/documents/{did}`: false when the agent did not know it (404). */
  async deleteSessionDocument(
    sessionId: string,
    documentId: string,
    options: ProjectsCallOptions = {},
  ): Promise<boolean> {
    try {
      await this.call(
        'DELETE',
        `${this.sessionPath(sessionId)}/documents/${encodeURIComponent(documentId)}`,
        options,
      );
      return true;
    } catch (err) {
      if (err instanceof ProjectsAgentHttpError && err.status === 404) return false;
      throw err;
    }
  }

  /** `POST /ephemeral/{sid}/search`: the best `topK` chunks of the session's ready files. */
  async searchSession(
    sessionId: string,
    query: string,
    topK: number,
    options: ProjectsCallOptions = {},
  ): Promise<AgentProjectHit[]> {
    return this.searchAt(this.sessionPath(sessionId), query, topK, options);
  }

  /** `DELETE /ephemeral/{sid}`: removes the session and all its files (idempotent). */
  async deleteSession(sessionId: string, options: ProjectsCallOptions = {}): Promise<void> {
    await this.call('DELETE', this.sessionPath(sessionId), options);
  }

  /** `DELETE /ephemeral`: removes every session; the agent's count of removed sessions. */
  async deleteAllSessions(options: ProjectsCallOptions = {}): Promise<number> {
    const body = await this.call('DELETE', '/ephemeral', options);
    const count = isRecord(body) ? body['deletedSessions'] : undefined;
    return typeof count === 'number' ? count : 0;
  }

  private sessionPath(sessionId: string): string {
    return `/ephemeral/${encodeURIComponent(sessionId)}`;
  }

  private uploadPath(uploadId: string): string {
    return `/uploads/${encodeURIComponent(uploadId)}`;
  }

  private projectPath(projectId: string): string {
    return `/projects/${encodeURIComponent(projectId)}`;
  }

  private documentPath(projectId: string, documentId: string): string {
    return `${this.projectPath(projectId)}/documents/${encodeURIComponent(documentId)}`;
  }

  /** Warns once per process when the agent refuses the token (401, 403). */
  private warnRefused(status: number): void {
    if ((status === 401 || status === 403) && !this.refusalWarned) {
      this.refusalWarned = true;
      this.logger.warn(
        `the filesystem agent refused the gateway's projects token (HTTP ${status}). ` +
          'The agent and the gateway were not started with the same ' +
          'POLDER_FILESYSTEM_PROJECTS_TOKEN; start both from the same run-all run.',
      );
    }
  }

  /** One call; the parsed JSON body of a 2xx answer, else one of the errors above. */
  private async call(
    method: 'GET' | 'PUT' | 'POST' | 'DELETE',
    route: string,
    options: ProjectsCallOptions & {
      bytes?: Buffer;
      json?: unknown;
      timeoutMs?: number;
      headers?: Record<string, string>;
    },
  ): Promise<unknown> {
    if (this.auth === null) {
      throw new ProjectsAgentUnavailableError('no projects token');
    }
    const headers: Record<string, string> = withRequestId(
      { ...options.headers, accept: 'application/json', Authorization: this.auth.header() },
      options.requestId,
    );
    let body: BodyInit | undefined;
    if (options.bytes !== undefined) {
      headers['content-type'] = 'application/octet-stream';
      // Upload buffers are never backed by a SharedArrayBuffer; the cast satisfies the stricter
      // BodyInit typing without copying the file. fetch sets Content-Length for it.
      body = options.bytes as Uint8Array<ArrayBuffer>;
    } else if (options.json !== undefined) {
      headers['content-type'] = 'application/json';
      body = JSON.stringify(options.json);
    }
    const signal = combineSignals(
      AbortSignal.timeout(options.timeoutMs ?? this.cfg.timeoutMs),
      options.signal,
    );
    let res: Response;
    try {
      res = await fetch(`${this.endpoint}${route}`, {
        method,
        headers,
        body,
        signal,
        redirect: 'error',
      });
    } catch (err) {
      if (isNetworkError(err)) throw new ProjectsAgentUnavailableError('unreachable', err);
      throw err;
    }
    if (res.status === 503) {
      await discard(res);
      throw new ProjectsAgentUnavailableError('HTTP 503');
    }
    if (!res.ok) {
      this.warnRefused(res.status);
      throw new ProjectsAgentHttpError(res.status, await detailOf(res));
    }
    try {
      return await res.json();
    } catch {
      throw new ProjectsAgentResponseError(`${method} ${route.split('?')[0]}`);
    }
  }
}

/** What an agent `detail` code looks like (`too_large`, `name_taken`, …). */
const DETAIL_CODE = /^[A-Za-z0-9_.-]{1,64}$/;

/**
 * The agent's `detail` code of an error answer; '' when there is none or it is not a code. The
 * code goes into error messages and logs, so free text (which could quote a file name or a
 * question) is dropped (#397).
 */
async function detailOf(res: Response): Promise<string> {
  try {
    const body: unknown = await res.json();
    const detail = isRecord(body) ? body['detail'] : undefined;
    return typeof detail === 'string' && DETAIL_CODE.test(detail) ? detail : '';
  } catch {
    return '';
  }
}

async function discard(res: Response): Promise<void> {
  try {
    await res.body?.cancel();
  } catch {
    // Nothing to release.
  }
}
