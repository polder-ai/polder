/**
 * IncognitoService — incognito sessions (ADR 0020, #252), held in the gateway's memory only.
 *
 * A session is a set of files in the filesystem agent's ephemeral directory (its /ephemeral
 * routes, behind the projects token) plus an in-memory follow-up history. Nothing about it goes
 * to the database: no row, no thread, no message. This service never injects ThreadsService or
 * ProjectsService, so no code path from it can persist one.
 *
 * Rules:
 *   - **Bound to its user.** Every route checks the caller's user id; an unknown id, an ended
 *     session and a session of another user are all 404 `incognito_session_not_found`.
 *   - **One per user.** Starting a session ends the caller's previous one. One start per user
 *     runs at a time: a second start while the first is still on its way is refused (409
 *     `incognito_session_starting`), so two parallel starts never both leave a session.
 *   - **Bounded.** At most `incognito.maxSessions` at once (503
 *     `incognito_session_limit_reached`); at most `incognito.maxBytes` of files per session (409
 *     `incognito_storage_limit_reached`), counted before the agent call so parallel uploads
 *     cannot pass it together. Every file passes the checks of a project upload (size, type,
 *     magic bytes; the `project_*` codes).
 *   - **Ends** on leave (`end`), after `incognito.idleMinutes` without a question or upload,
 *     after `incognito.heartbeatGraceSeconds` without a heartbeat, and at shutdown. Ending
 *     drops the session from memory first (no new request reaches it), clears its history, and
 *     asks the agent to delete its directory. A failed delete is retried on every sweep until
 *     the agent confirms it; the agent's own wipe at start is the last resort.
 *   - **Wipe at start.** At bootstrap the service asks the agent to delete every session
 *     (`DELETE /ephemeral`), retrying while the agent is still starting. No session is created
 *     before that wipe has succeeded, so the wipe can never take a new session's files.
 *   - **Logs** carry session ids, upload ids, user ids, sizes and hashes; never a question, an
 *     answer or a file name.
 */

import { createHash, randomUUID } from 'node:crypto';

import {
  HttpException,
  Inject,
  Injectable,
  Logger,
  type OnApplicationBootstrap,
  type OnModuleDestroy,
} from '@nestjs/common';
import {
  PROJECT_ID_PATTERN,
  type IncognitoCapability,
  type IncognitoSession,
  type ProjectDocumentErrorCode,
  type ProjectDocumentExtension,
  type Snippet,
  type Upload,
  type UploadStatus,
} from '@polder-ai/shared-types';

import { readSetting, type SettingSource } from '../common/setting-source';
import {
  AGENT_TOP_K_MAX,
  type IncognitoConfig,
  type ProjectsConfig,
} from '../config/configuration';
import { contentMatchesExtension } from '../documents/magic-bytes';
import { projectDocumentDisplayName, projectDocumentExtension } from '../projects/project-names';
import {
  ProjectsAgentClient,
  ProjectsAgentUnavailableError,
  type ProjectsCallOptions,
} from '../projects/projects.client';
import {
  mapAgentError,
  projectAgentUnavailable,
  projectContentMismatch,
  projectError,
  projectFileTooLarge,
  projectTypeNotAllowed,
} from '../projects/projects.errors';
import { PROJECT_MAX_FILE_SIZE_MB, PROJECTS_CONFIG } from '../projects/projects.tokens';
import { stripCoverageNote } from '../common/answer-texts';
import { isRepeatQuestion } from '../threads/repeat-question';

import {
  incognitoDisabled,
  incognitoSessionLimitReached,
  incognitoSessionStarting,
  incognitoSessionNotFound,
  incognitoStorageLimitReached,
} from './incognito.errors';

/** Injection token of the `incognito` configuration section. */
export const INCOGNITO_CONFIG = Symbol('INCOGNITO_CONFIG');
/** Injection token of the clock (tests replace it). */
export const INCOGNITO_CLOCK = Symbol('INCOGNITO_CLOCK');
/** Injection token of the number of follow-up turns kept (`threads.followupContextTurns`). */
export const INCOGNITO_HISTORY_TURNS = Symbol('INCOGNITO_HISTORY_TURNS');

/** The labels of ThreadsService.buildThreadSummary, so fusion sees the same history format. */
const SUMMARY_QUESTION_LABEL = 'Previous question';
const SUMMARY_ANSWER_LABEL = 'Previous answer';

/** Wait between two attempts of the wipe at start, and how many attempts it makes. */
const WIPE_RETRY_MS = 2_000;
const WIPE_MAX_ATTEMPTS = 150;
/** Longest wait between two sweeps for ended sessions. */
const SWEEP_MAX_MS = 15_000;

const MIB = 1024 * 1024;

/** An uploaded file as the controller hands it over (multer's memory storage). */
export interface IncognitoFileInput {
  /** The client's file name: only its extension and a cleaned display name are kept. */
  originalName: string;
  buffer: Buffer;
}

interface SessionUpload {
  id: string;
  name: string;
  extension: ProjectDocumentExtension;
  sizeBytes: number;
  createdAt: number;
  status: UploadStatus;
  errorCode: ProjectDocumentErrorCode | null;
}

interface Turn {
  question: string;
  answer: string;
}

interface LiveSession {
  id: string;
  userId: string;
  createdAt: number;
  lastActivity: number;
  lastHeartbeat: number;
  uploads: SessionUpload[];
  /** Bytes of the stored files plus the uploads still on their way to the agent. */
  reservedBytes: number;
  history: Turn[];
}

/** Why a session ended, for the log line. */
export type EndReason = 'left' | 'replaced' | 'idle' | 'heartbeat' | 'shutdown';

@Injectable()
export class IncognitoService implements OnApplicationBootstrap, OnModuleDestroy {
  private readonly logger = new Logger(IncognitoService.name);
  private readonly sessions = new Map<string, LiveSession>();
  /** Sessions ended in memory whose files the agent has not confirmed deleting yet. */
  private readonly pendingDeletes = new Set<string>();
  /** Users whose session start is on its way (one at a time per user). */
  private readonly creating = new Set<string>();
  private wiped = false;
  private wipeInFlight: Promise<boolean> | null = null;
  private sweepTimer: NodeJS.Timeout | null = null;
  private stopped = false;

  constructor(
    @Inject(INCOGNITO_CONFIG) private readonly cfg: IncognitoConfig,
    @Inject(PROJECTS_CONFIG) private readonly projectsCfg: ProjectsConfig,
    @Inject(PROJECT_MAX_FILE_SIZE_MB) private readonly maxFileSize: SettingSource<number>,
    @Inject(INCOGNITO_HISTORY_TURNS) private readonly historyTurns: number,
    @Inject(INCOGNITO_CLOCK) private readonly now: () => number,
    private readonly agent: ProjectsAgentClient,
  ) {}

  /** `incognito.enabled` and `projects.enabled`: incognito depends on projects. */
  get enabled(): boolean {
    return this.cfg.enabled && this.projectsCfg.enabled;
  }

  /** 404 `incognito_disabled` while incognito or projects are turned off. */
  assertEnabled(): void {
    if (!this.enabled) throw incognitoDisabled();
  }

  /* ---- lifecycle --------------------------------------------------------------------------- */

  onApplicationBootstrap(): void {
    if (!this.enabled || !this.agent.configured) return;
    void this.wipeAtStart();
    const every = Math.min(this.cfg.heartbeatSeconds * 1000, SWEEP_MAX_MS);
    this.sweepTimer = setInterval(() => void this.sweep(), every);
    this.sweepTimer.unref();
  }

  async onModuleDestroy(): Promise<void> {
    this.stopped = true;
    if (this.sweepTimer) clearInterval(this.sweepTimer);
    this.sweepTimer = null;
    await Promise.all([...this.sessions.values()].map((s) => this.endSession(s, 'shutdown')));
  }

  /** Retries the wipe while the agent is still starting; see the module docstring. */
  async wipeAtStart(retryMs = WIPE_RETRY_MS, attempts = WIPE_MAX_ATTEMPTS): Promise<boolean> {
    for (let attempt = 1; attempt <= attempts && !this.stopped; attempt++) {
      if (await this.wipeOnce()) return true;
      await new Promise((resolve) => setTimeout(resolve, retryMs).unref());
    }
    if (!this.wiped) {
      this.logger.warn({ msg: 'incognito: the agent did not confirm the wipe at start' });
    }
    return this.wiped;
  }

  /** One wipe attempt; concurrent callers share it. True once a wipe has succeeded. */
  private wipeOnce(): Promise<boolean> {
    if (this.wiped) return Promise.resolve(true);
    this.wipeInFlight ??= this.agent
      .deleteAllSessions()
      .then((count) => {
        this.wiped = true;
        this.logger.log({ msg: 'incognito: every session deleted at start', sessions: count });
        return true;
      })
      .catch((err: unknown) => {
        if (!(err instanceof ProjectsAgentUnavailableError)) {
          this.logger.warn({ msg: 'incognito: the wipe at start failed', reason: reasonOf(err) });
        }
        return false;
      })
      .finally(() => {
        this.wipeInFlight = null;
      });
    return this.wipeInFlight;
  }

  /** Ends the sessions that went idle or lost their heartbeat; retries failed deletes. */
  async sweep(): Promise<void> {
    const now = this.now();
    const idleMs = this.cfg.idleMinutes * 60_000;
    const graceMs = this.cfg.heartbeatGraceSeconds * 1000;
    const ending: Promise<void>[] = [];
    for (const session of this.sessions.values()) {
      if (now - session.lastActivity >= idleMs) ending.push(this.endSession(session, 'idle'));
      else if (now - session.lastHeartbeat >= graceMs) {
        ending.push(this.endSession(session, 'heartbeat'));
      }
    }
    for (const id of [...this.pendingDeletes]) ending.push(this.deleteAtAgent(id));
    await Promise.all(ending);
  }

  /* ---- routes ------------------------------------------------------------------------------ */

  /** POST /api/incognito/sessions: a new session; the caller's previous one ends. */
  async create(userId: string, options: ProjectsCallOptions = {}): Promise<IncognitoSession> {
    this.assertEnabled();
    if (!this.agent.configured) throw projectAgentUnavailable();
    // Claimed before the first await, so a parallel start of the same user sees it.
    if (this.creating.has(userId)) {
      this.logger.warn({ msg: 'incognito: a session start is already on its way', userId });
      throw incognitoSessionStarting();
    }
    this.creating.add(userId);
    try {
      return await this.createOnce(userId, options);
    } finally {
      this.creating.delete(userId);
    }
  }

  private async createOnce(
    userId: string,
    options: ProjectsCallOptions,
  ): Promise<IncognitoSession> {
    if (!(await this.wipeOnce())) throw projectAgentUnavailable();
    for (const previous of [...this.sessions.values()]) {
      if (previous.userId === userId) await this.endSession(previous, 'replaced');
    }
    if (this.sessions.size >= this.cfg.maxSessions) {
      this.logger.warn({ msg: 'incognito: session limit reached', userId });
      throw incognitoSessionLimitReached();
    }
    const now = this.now();
    const session: LiveSession = {
      id: randomUUID(),
      userId,
      createdAt: now,
      lastActivity: now,
      lastHeartbeat: now,
      uploads: [],
      reservedBytes: 0,
      history: [],
    };
    // Held before the agent call, so parallel requests cannot pass the limit together.
    this.sessions.set(session.id, session);
    try {
      await this.agent.createSession(session.id, options);
    } catch (err) {
      this.sessions.delete(session.id);
      throw mapAgentError(err);
    }
    this.logger.log({ msg: 'incognito: session started', sessionId: session.id, userId });
    return this.view(session);
  }

  /** GET /api/incognito/sessions/:sid: the session with its files' live status. */
  async get(
    userId: string,
    sessionId: string,
    options: ProjectsCallOptions = {},
  ): Promise<IncognitoSession> {
    const session = this.owned(userId, sessionId);
    if (session.uploads.some((u) => isPending(u.status))) {
      try {
        const live = await this.agent.listSessionDocuments(session.id, options);
        const byId = new Map(live.map((d) => [d.id, d]));
        for (const upload of session.uploads) {
          const doc = byId.get(upload.id);
          if (doc) {
            upload.status = doc.status;
            upload.errorCode = doc.status === 'failed' ? doc.errorCode : null;
          }
        }
      } catch (err) {
        if (!(err instanceof ProjectsAgentUnavailableError)) throw mapAgentError(err);
      }
    }
    return this.view(session);
  }

  /** POST /api/incognito/sessions/:sid/heartbeat: the web app still has the session open. */
  heartbeat(userId: string, sessionId: string): IncognitoSession {
    const session = this.owned(userId, sessionId);
    session.lastHeartbeat = this.now();
    return this.view(session);
  }

  /** POST /api/incognito/sessions/:sid/uploads: check the file, have the agent store it. */
  async upload(
    userId: string,
    sessionId: string,
    file: IncognitoFileInput | undefined,
    options: ProjectsCallOptions = {},
  ): Promise<Upload> {
    const session = this.owned(userId, sessionId);
    if (!file || !file.buffer || file.buffer.length === 0) {
      throw projectError(400, 'project_file_missing', 'No file received.', 'file');
    }
    const size = file.buffer.length;
    const maxMb = this.maxFileSizeMb();
    const maxBytes = Math.floor(maxMb * MIB);
    if (size > maxBytes) throw projectFileTooLarge(maxMb);
    const extension = projectDocumentExtension(file.originalName);
    if (extension === null || !this.projectsCfg.allowedExtensions.includes(extension)) {
      throw projectTypeNotAllowed();
    }
    if (!contentMatchesExtension(file.buffer, extension)) throw projectContentMismatch();
    if (session.reservedBytes + size > this.cfg.maxBytes) throw incognitoStorageLimitReached();

    const id = randomUUID();
    const digest = createHash('sha256').update(file.buffer).digest('hex');
    session.reservedBytes += size;
    session.lastActivity = this.now();
    try {
      await this.agent.putSessionDocument(
        session.id,
        id,
        extension,
        file.buffer,
        maxBytes,
        options,
      );
    } catch (err) {
      session.reservedBytes -= size;
      this.logger.warn({
        msg: 'incognito: the agent did not store the file',
        sessionId: session.id,
        uploadId: id,
        sha256: digest,
        reason: reasonOf(err),
      });
      throw mapAgentError(err);
    }
    if (this.sessions.get(session.id) !== session) {
      // The session ended while the file was on its way: its directory is gone or going.
      throw incognitoSessionNotFound();
    }
    const upload: SessionUpload = {
      id,
      name: projectDocumentDisplayName(file.originalName, extension),
      extension,
      sizeBytes: size,
      createdAt: this.now(),
      status: 'queued',
      errorCode: null,
    };
    session.uploads.push(upload);
    session.lastActivity = this.now();
    this.logger.log({
      msg: 'incognito: file stored',
      sessionId: session.id,
      uploadId: id,
      size,
      sha256: digest,
    });
    return toUpload(upload);
  }

  /** DELETE /api/incognito/sessions/:sid/uploads/:id: one file out of the session. */
  async removeUpload(
    userId: string,
    sessionId: string,
    uploadId: string,
    options: ProjectsCallOptions = {},
  ): Promise<IncognitoSession> {
    const session = this.owned(userId, sessionId);
    const index = session.uploads.findIndex((u) => u.id === uploadId);
    if (index < 0) throw projectError(404, 'upload_not_found', 'Upload not found.');
    try {
      await this.agent.deleteSessionDocument(session.id, uploadId, options);
    } catch (err) {
      throw mapAgentError(err);
    }
    const [removed] = session.uploads.splice(index, 1);
    session.reservedBytes -= removed.sizeBytes;
    this.logger.log({ msg: 'incognito: file deleted', sessionId: session.id, uploadId });
    return this.view(session);
  }

  /**
   * DELETE /api/incognito/sessions/:sid (`strict`: 404 for an unknown session) and the
   * `pagehide` beacon (not strict: always quiet, so it reveals nothing).
   */
  async end(userId: string, sessionId: string, strict: boolean): Promise<void> {
    const session = this.sessions.get(sessionId);
    if (!session || session.userId !== userId) {
      if (strict) {
        this.assertEnabled();
        throw incognitoSessionNotFound();
      }
      return;
    }
    await this.endSession(session, 'left');
  }

  /** Throws the 404s of a session that is not the caller's (the upload guard, before buffering). */
  assertOwned(userId: string, sessionId: string): void {
    this.owned(userId, sessionId);
  }

  /* ---- for the question route -------------------------------------------------------------- */

  /** The caller's session for a question; counts as activity. */
  sessionForQuestion(userId: string, sessionId: string): string {
    const session = this.owned(userId, sessionId);
    session.lastActivity = this.now();
    return session.id;
  }

  /**
   * The session's files as snippets of source `incognito` (ADR 0020): id `inc-<n>-<chunk>`,
   * title the display name, url '', `metadata.uploadId`. Rejects with an Error whose message
   * is an ApiErrorCode only (it becomes the skipped reason). A session without files, or one
   * that ended meanwhile, yields nothing without asking the agent.
   */
  async search(
    sessionId: string,
    question: string,
    topK: number | undefined,
    options: ProjectsCallOptions = {},
  ): Promise<Snippet[]> {
    const session = this.sessions.get(sessionId);
    // The agent returns only files that are ready; the gateway's statuses may lag behind.
    if (!session || session.uploads.length === 0) return [];
    const k = Math.min(Math.max(Math.trunc(topK ?? this.projectsCfg.topK), 1), AGENT_TOP_K_MAX);
    let hits;
    try {
      hits = await this.agent.searchSession(session.id, question, k, options);
    } catch (err) {
      throw new Error(codeOf(mapAgentError(err)));
    }
    const names = new Map(session.uploads.map((u) => [u.id, u.name]));
    const snippets: Snippet[] = [];
    for (const hit of hits) {
      const title = names.get(hit.documentId);
      if (title === undefined) continue;
      const floor = this.projectsCfg.scoreFloor;
      if (floor !== null && hit.score < floor) continue;
      snippets.push({
        id: `inc-${snippets.length}-${chunkTail(hit.chunkId)}`,
        source: 'incognito',
        title,
        url: '',
        score: hit.score,
        text: hit.text,
        metadata: { uploadId: hit.documentId },
      });
    }
    return snippets;
  }

  /**
   * The follow-up history in the format of ThreadsService.buildThreadSummary; undefined when
   * empty, or when `question` repeats the previous question (#420, see repeat-question.ts).
   */
  historySummary(sessionId: string, question?: string): string | undefined {
    const session = this.sessions.get(sessionId);
    if (!session || session.history.length === 0 || this.historyTurns <= 0) return undefined;
    if (question !== undefined && isRepeatQuestion(question, session.history.at(-1)?.question)) {
      return undefined;
    }
    return session.history
      .slice(-this.historyTurns)
      .flatMap((t) => [
        `${SUMMARY_QUESTION_LABEL}: ${t.question}`,
        `${SUMMARY_ANSWER_LABEL}: ${stripCoverageNote(t.answer)}`,
      ])
      .join('\n');
  }

  /**
   * The session's turns in memory, oldest first, as copies: for rewriting a follow-up question
   * into a search query (#433). Reading them changes nothing in the session.
   */
  followupTurns(sessionId: string): { question: string; answer: string }[] {
    const session = this.sessions.get(sessionId);
    if (!session) return [];
    return session.history.map((t) => ({
      question: t.question,
      answer: stripCoverageNote(t.answer),
    }));
  }

  /** Keeps a finished turn in memory, for the next question's history (bounded). */
  recordTurn(sessionId: string, question: string, answer: string): void {
    const session = this.sessions.get(sessionId);
    if (!session || this.historyTurns <= 0) return;
    session.history.push({ question, answer });
    if (session.history.length > this.historyTurns) {
      session.history.splice(0, session.history.length - this.historyTurns);
    }
    session.lastActivity = this.now();
  }

  /* ---- capability -------------------------------------------------------------------------- */

  /**
   * CapabilitiesResponse.incognito: absent while incognito (or projects) are turned off;
   * `available` while projects are available and the user may chat and upload.
   */
  capability(projectsAvailable: boolean, granted: boolean): IncognitoCapability | undefined {
    if (!this.enabled) return undefined;
    return {
      available: projectsAvailable && granted && this.agent.configured,
      idleMinutes: this.cfg.idleMinutes,
      maxBytes: this.cfg.maxBytes,
    };
  }

  /** The upload cap that applies now, in bytes (the `projects.maxFileSizeMb` setting). */
  maxFileSizeBytes(): number {
    return Math.floor(this.maxFileSizeMb() * MIB);
  }

  /** How many sessions are open (tests and diagnostics). */
  get size(): number {
    return this.sessions.size;
  }

  /* ---- helpers ----------------------------------------------------------------------------- */

  private maxFileSizeMb(): number {
    return readSetting(this.maxFileSize);
  }

  private owned(userId: string, sessionId: string): LiveSession {
    this.assertEnabled();
    if (!PROJECT_ID_PATTERN.test(sessionId)) throw incognitoSessionNotFound();
    const session = this.sessions.get(sessionId);
    if (!session || session.userId !== userId) throw incognitoSessionNotFound();
    return session;
  }

  private async endSession(session: LiveSession, reason: EndReason): Promise<void> {
    if (this.sessions.get(session.id) !== session) return;
    this.sessions.delete(session.id);
    session.history.length = 0;
    session.uploads.length = 0;
    this.pendingDeletes.add(session.id);
    this.logger.log({
      msg: 'incognito: session ended',
      sessionId: session.id,
      userId: session.userId,
      reason,
    });
    await this.deleteAtAgent(session.id);
  }

  private async deleteAtAgent(sessionId: string): Promise<void> {
    try {
      await this.agent.deleteSession(sessionId);
      this.pendingDeletes.delete(sessionId);
    } catch (err) {
      this.logger.warn({
        msg: 'incognito: the agent did not delete the session yet; retried',
        sessionId,
        reason: reasonOf(err),
      });
    }
  }

  private view(session: LiveSession): IncognitoSession {
    const idleMs = this.cfg.idleMinutes * 60_000;
    const left = Math.max(0, Math.ceil((session.lastActivity + idleMs - this.now()) / 1000));
    return {
      id: session.id,
      createdAt: session.createdAt,
      idleSecondsLeft: left,
      heartbeatSeconds: this.cfg.heartbeatSeconds,
      uploads: session.uploads.map(toUpload),
      totalBytes: session.uploads.reduce((sum, u) => sum + u.sizeBytes, 0),
    };
  }
}

function toUpload(u: SessionUpload): Upload {
  return {
    id: u.id,
    target: 'incognito',
    name: u.name,
    extension: u.extension,
    sizeBytes: u.sizeBytes,
    createdAt: u.createdAt,
    status: u.status,
    errorCode: u.status === 'failed' ? u.errorCode : null,
  };
}

function isPending(status: UploadStatus): boolean {
  return status === 'queued' || status === 'parsing' || status === 'indexing';
}

function chunkTail(chunkId: string | number): string {
  const text = String(chunkId);
  return /^[0-9]{1,12}$/.test(text) ? text : '0';
}

/** The ApiErrorCode of a mapped error, else `project_agent_error`. */
function codeOf(err: HttpException): string {
  const body = err.getResponse();
  if (typeof body === 'object' && body !== null) {
    const code = (body as { code?: unknown }).code;
    if (typeof code === 'string') return code;
  }
  return 'project_agent_error';
}

/** A log-safe reason: an error class or the agent's detail code, never a message. */
function reasonOf(err: unknown): string {
  if (err instanceof ProjectsAgentUnavailableError) return 'agent_unavailable';
  if (err instanceof Error) {
    const detail = (err as Error & { detail?: unknown; status?: unknown }).detail;
    const status = (err as Error & { status?: unknown }).status;
    if (typeof detail === 'string' && detail) return detail;
    if (typeof status === 'number') return String(status);
    return err.name;
  }
  return 'unknown';
}
