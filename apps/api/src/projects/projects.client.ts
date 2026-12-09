/**
 * HTTP client of the filesystem agent's /projects routes (ADR 0017): status, list, store,
 * list documents, delete a document or a project, and search; and of its /uploads routes
 * (ADR 0020): write one file into the shared documents folder, its status, and its deletion,
 * behind the same token. The base URL is
 * `agents.filesystem.endpoint`, the timeout `projects.timeoutMs`. Project and document ids are
 * UUIDv4 strings the gateway generated; the agent never sees a name or a user id.
 *
 * Every call carries the agent's per-run bearer token (POLDER_FILESYSTEM_PROJECTS_TOKEN,
 * PROJECTS_AGENT_AUTH). Without a token, or with an endpoint off loopback, no call is made at
 * all: the client throws ProjectsAgentUnavailableError, which the routes answer with 503
 * `project_agent_unavailable` (fail closed). Redirects are refused (`redirect: 'error'`), so
 * the header never follows one elsewhere.
 *
 * Errors:
 *   - connection refused, timeout, abort, or HTTP 503: ProjectsAgentUnavailableError;
 *   - any other non-2xx: ProjectsAgentHttpError with the status and the agent's `detail`;
 *   - a 2xx body that does not have the contract's shape: ProjectsAgentResponseError.
 * Nothing here logs a document's bytes, text, or name: ids, sizes and status codes only.
 */

import { Inject, Injectable, Logger, Optional } from '@nestjs/common';
import {
  type IndexPhase,
  type IndexStatus,
  type ProjectDocumentErrorCode,
  type ProjectDocumentStatus,
  type UploadStatus,
  isProjectDocumentErrorCode,
  isProjectDocumentStatus,
  isUploadStatus,
} from '@polder-ai/shared-types';

import { combineSignals } from '../common/abort-signals';
import { withRequestId } from '../common/request-context';
import {
  type AgentEndpointConfig,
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
  constructor(reason: string, cause?: unknown) {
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

@Injectable()
export class ProjectsAgentClient {
  private readonly logger = new Logger(ProjectsAgentClient.name);

  /** The agent's credential, or null: none configured, or an endpoint off loopback. */
  private readonly auth: ProjectsAgentAuth | null;

  /** Set after the one warning about a refused token (once per process). */
  private refusalWarned = false;

  constructor(
    @Inject(PROJECTS_CONFIG) private readonly cfg: ProjectsConfig,
    @Inject(PROJECTS_AGENT_CONFIG) private readonly agent: AgentEndpointConfig,
    @Optional() @Inject(PROJECTS_AGENT_AUTH) auth?: ProjectsAgentAuth | null,
  ) {
    const loopback = isLoopbackEndpoint(agent.endpoint);
    if (auth && !loopback) {
      this.logger.warn(
        'agents.filesystem.endpoint is not a loopback address: the gateway does not send the ' +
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
    try {
      const body = await this.call('GET', '/projects/status', {
        timeoutMs: Math.min(this.cfg.timeoutMs, STATUS_TIMEOUT_CAP_MS),
      });
      return isRecord(body) && body['available'] === true;
    } catch {
      return false;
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
    const query = new URLSearchParams({ ext: extension, max_bytes: String(Math.floor(maxBytes)) });
    const route = `${this.documentPath(projectId, documentId)}?${query.toString()}`;
    const body = await this.call('PUT', route, { ...options, bytes });
    if (
      !isRecord(body) ||
      body['id'] !== documentId ||
      !isProjectDocumentStatus(body['status']) ||
      typeof body['sha256'] !== 'string' ||
      typeof body['sizeBytes'] !== 'number'
    ) {
      throw new ProjectsAgentResponseError('PUT /projects/{pid}/documents/{did}');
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
    const body = await this.call('GET', `${this.projectPath(projectId)}/documents`, options);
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
    const body = await this.call('POST', `${this.projectPath(projectId)}/search`, {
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

  private uploadPath(uploadId: string): string {
    return `/uploads/${encodeURIComponent(uploadId)}`;
  }

  private projectPath(projectId: string): string {
    return `/projects/${encodeURIComponent(projectId)}`;
  }

  private documentPath(projectId: string, documentId: string): string {
    return `${this.projectPath(projectId)}/documents/${encodeURIComponent(documentId)}`;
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
      res = await fetch(`${this.agent.endpoint}${route}`, {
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
      if ((res.status === 401 || res.status === 403) && !this.refusalWarned) {
        this.refusalWarned = true;
        this.logger.warn(
          `the filesystem agent refused the gateway's projects token (HTTP ${res.status}). ` +
            'The agent and the gateway were not started with the same ' +
            'POLDER_FILESYSTEM_PROJECTS_TOKEN; start both from the same run-all run.',
        );
      }
      throw new ProjectsAgentHttpError(res.status, await detailOf(res));
    }
    try {
      return await res.json();
    } catch {
      throw new ProjectsAgentResponseError(`${method} ${route.split('?')[0]}`);
    }
  }
}

/** The agent's `detail` code of an error answer, cut short; '' when there is none. */
async function detailOf(res: Response): Promise<string> {
  try {
    const body: unknown = await res.json();
    const detail = isRecord(body) ? body['detail'] : undefined;
    return typeof detail === 'string' ? detail.slice(0, 64) : '';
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
