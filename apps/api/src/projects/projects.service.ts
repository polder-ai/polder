/**
 * ProjectsService — private, user-uploaded document collections (ADR 0017).
 *
 * The gateway owns the names, the owner and the limits (tables `projects` and
 * `project_documents`); the filesystem agent owns the files, their parsing and the index
 * (ProjectsAgentClient). Rules:
 *   - Ownership: every method takes the caller's userId and answers 404 `project_not_found`
 *     for an unknown id, a malformed one, and a project of another user alike.
 *   - The size cap is the runtime setting `projects.maxFileSizeMb` (PROJECT_MAX_FILE_SIZE_MB,
 *     read per upload; polder.yaml is its default): multer's cap, the check below, the
 *     capability and the cap sent to the agent with the bytes all read it, so they agree.
 *   - Upload order (after the route's auth, feature and ownership guards and multer's size
 *     cap): size → extension allow-list → content sniff → name-conflict choice and
 *     replace ids → (one user at a time:) same content already in the project → same
 *     name → per-project and per-user limits → document id (UUIDv4) → row → raw bytes
 *     to the agent → replaced documents deleted → limits again when a replaced document
 *     stayed. A refused or failed store removes the row again. A replace never leaves the
 *     project with less than it held (#384): the new document is only removed again while
 *     the agent refused every old version's delete, so none of them can still go; a delete
 *     that timed out is sent once more and never counts as refused, even when the old
 *     version is still listed (#456, see replaceOld).
 *   - Duplicates (#314), within one project only: an upload whose sha256 a document of the
 *     project already has is not stored again (outcome `duplicate`), unless every such
 *     document has failed: then it is stored and replaces them. One with the name of a
 *     document (NFKC, case-folded) but other content is refused with 409
 *     `project_document_name_conflict` (with those documents' ids) unless the client chose
 *     `replace` (only the ids it names in `replaceIds`, when it names any) or `keep`. The
 *     check and the row insert run in the per-user queue, so two parallel uploads of one file
 *     cannot both get in.
 *   - Delete project or document: the agent first (unreachable → 503, nothing deleted), then
 *     the project's (or the document's) snippets in the caller's stored messages, then the rows.
 *   - An answer that finishes after such a delete stores only the snippets that still exist
 *     (persistLiveSnippets); the snippet purge and that store never interleave.
 *   - Changes of one user (create, upload, deletes) run one at a time, so two parallel uploads
 *     cannot both slip under a limit.
 *   - Logs carry ids, sizes and sha256 only: never a project or document name, never text.
 *   - Personal inbox (ADR 0020): `inbox` finds or creates the caller's one inbox project (the
 *     per-user queue and the unique index `uq_projects_user_inbox` keep racing calls to one).
 *     It does not count toward `maxProjectsPerUser`, renaming it is refused (409
 *     `project_inbox_rename_refused`), and deleting it works like for any project.
 *   - Files of a chat (#413, ADR 0024): `conversation` finds or creates the hidden project bound
 *     to one of the caller's threads (`thread_id`; the per-user queue and the unique index
 *     `uq_projects_thread` keep racing calls to one; another user's thread is 404
 *     `thread_not_found`). It is left out of `list`, does not count toward
 *     `maxProjectsPerUser`, and obeys every other limit; uploads, status and document deletes
 *     go through the ordinary `:pid` methods (an upload or a search once the chat is gone is
 *     404 `thread_not_found`). It is no regular project: requireProject, rename, remove and
 *     calculationTargets answer 404 `project_not_found` for it. It lives as long as the thread:
 *     a thread delete (ThreadsService removal listener) deletes it and then the thread in one
 *     turn of the caller's queue, as `remove` does (agent unreachable → 503 and the thread
 *     stays; best effort while projects are turned off); a prune deletes it in the background,
 *     best effort; what is left is removed by sweepConversations (at startup, then hourly, also
 *     while projects are off) and no longer counts toward `maxBytesPerUser`. Its snippets have
 *     source `conversation` and ids `cnv-<n>-<chunk>`, and are purged and filtered like
 *     project snippets.
 *
 * With the agent's token, at startup the service removes the chat projects whose thread is
 * gone, then (while projects are on) the agent's projects that have no row any more (best
 * effort, in the background; the latter skipped when the gateway has no projects at all or
 * when more than half of the agent's projects would go; see sweepConversations and
 * cleanupOrphans).
 *
 * For the chat and ask integration: `requireProject` (the 404 checks, before any SSE header),
 * `searchProject` (the project's best chunks as Snippets), and for a calculation (#319, ADR
 * 0023) `calculationAvailable` (the agent says it calculates) and `calculationTargets` (every
 * document of the project).
 */

import { createHash, randomUUID } from 'node:crypto';

import {
  HttpException,
  Inject,
  Injectable,
  Logger,
  OnApplicationBootstrap,
  OnModuleDestroy,
  OnModuleInit,
} from '@nestjs/common';
import {
  PROJECT_ID_PATTERN,
  PROJECT_NAME_CONFLICT_PARAM,
  PROJECT_REPLACE_IDS_PARAM,
  isProjectNameConflictChoice,
  type Project,
  type ProjectDetailResponse,
  type ProjectDocument,
  type ProjectDocumentExtension,
  type ProjectNameConflictChoice,
  type ProjectsCapability,
  type Snippet,
  type UploadProjectDocumentResponse,
  type DeleteProjectDocumentResponse,
  type DeleteProjectResponse,
} from '@polder-ai/shared-types';
import { In, IsNull, Repository } from 'typeorm';

import { readSetting, type SettingSource } from '../common/setting-source';
import { AGENT_TOP_K_MAX, type ProjectsConfig } from '../config/configuration';
import { applyScoreFloor } from '../gateway/score-floor';
import { contentMatchesExtension } from '../documents/magic-bytes';
import { ProjectDocumentEntity } from '../persistence/entities/project-document.entity';
import { ProjectEntity } from '../persistence/entities/project.entity';
import { ThreadEntity } from '../persistence/entities/thread.entity';
import { PROJECT_DOCUMENT_REPOSITORY, PROJECT_REPOSITORY } from '../persistence/persistence.module';
import { ThreadsService } from '../threads/threads.service';

import {
  normalizeProjectName,
  projectDocumentDisplayName,
  projectDocumentExtension,
} from './project-names';
import {
  type AgentDocumentStatus,
  ProjectsAgentClient,
  ProjectsAgentHttpError,
  ProjectsAgentUnavailableError,
  type ProjectsCallOptions,
} from './projects.client';
import {
  mapAgentError,
  projectAgentUnavailable,
  projectContentMismatch,
  projectDocumentNameConflict,
  projectDocumentNotFound,
  projectError,
  projectFileTooLarge,
  projectNotFound,
  projectsDisabled,
  projectTypeNotAllowed,
} from './projects.errors';
import { PROJECT_MAX_FILE_SIZE_MB, PROJECTS_CONFIG } from './projects.tokens';

/** An uploaded file as the controller hands it over (multer's memory storage). */
export interface ProjectUpload {
  /** The client's file name: only its extension and a cleaned display name are kept. */
  originalName: string;
  buffer: Buffer;
}

/** A document a calculation reads: its id, and the display name the answer shows. */
export interface CalculationTarget {
  id: string;
  name: string;
}

/**
 * Natural order of display names: digits compare as numbers ("period 2" before "period 10"),
 * case and accents do not count. A fixed locale, so every machine sorts the same.
 */
const NATURAL_ORDER = new Intl.Collator('en', { numeric: true, sensitivity: 'base' });

/** How long the agent's `GET /projects/status` answer is reused for the capability. */
export const PROJECTS_STATUS_CACHE_MS = 15_000;

/** Startup orphan cleanup: tries while the agent is still starting, then gives up. */
const ORPHAN_CLEANUP_ATTEMPTS = 5;
const ORPHAN_CLEANUP_RETRY_MS = 10_000;

/** How often the projects of deleted chats are swept while the gateway runs (#413). */
export const CONVERSATION_SWEEP_INTERVAL_MS = 60 * 60_000;

const MIB = 1024 * 1024;

/** Runs the tasks of one key one after the other; different keys run in parallel. */
class KeyedQueue {
  private readonly tails = new Map<string, Promise<unknown>>();

  run<T>(key: string, task: () => Promise<T>): Promise<T> {
    const previous = this.tails.get(key) ?? Promise.resolve();
    const next = previous.then(task, task);
    const tail = next.catch(() => undefined);
    this.tails.set(key, tail);
    void tail.then(() => {
      if (this.tails.get(key) === tail) this.tails.delete(key);
    });
    return next;
  }
}

function sha256(buf: Buffer): string {
  return createHash('sha256').update(buf).digest('hex');
}

/**
 * Two display names are the same document name when they match after compatibility
 * normalization (NFKC: an NFD name matches its NFC form, a ligature its letters) and without
 * regard to case (upper- then lower-case, so `ß` matches `SS`).
 */
function nameKey(displayName: string): string {
  return displayName.normalize('NFKC').toUpperCase().toLowerCase();
}

/** The upload's name-conflict choice: `ask` when absent, else 400 `invalid_request`. */
function conflictChoice(raw: unknown): ProjectNameConflictChoice {
  if (raw === undefined || raw === null || raw === '') return 'ask';
  if (isProjectNameConflictChoice(raw)) return raw;
  throw projectError(
    400,
    'invalid_request',
    'onNameConflict must be ask, replace or keep.',
    PROJECT_NAME_CONFLICT_PARAM,
  );
}

/**
 * The ids of PROJECT_REPLACE_IDS_PARAM: null when absent; 400 `invalid_request` when the value
 * is not a comma-separated list of 1…`max` document ids, or comes without `replace`.
 */
function replaceIdsOf(
  raw: unknown,
  choice: ProjectNameConflictChoice,
  max: number,
): Set<string> | null {
  if (raw === undefined) return null;
  const ids = typeof raw === 'string' ? raw.split(',').map((id) => id.trim()) : [];
  if (
    choice !== 'replace' ||
    ids.length === 0 ||
    ids.length > max ||
    !ids.every((id) => PROJECT_ID_PATTERN.test(id))
  ) {
    throw projectError(
      400,
      'invalid_request',
      `replaceIds must be 1 to ${max} comma-separated document ids, with onNameConflict=replace.`,
      PROJECT_REPLACE_IDS_PARAM,
    );
  }
  return new Set(ids);
}

/** A document's live status, as the agent reports it (or as the gateway infers it). */
interface LiveState {
  status: ProjectDocument['status'];
  errorCode: ProjectDocument['errorCode'];
}

/** The numeric tail of a snippet id for an agent chunk id: its digits, else 0. */
function chunkTail(chunkId: string | number): string {
  const text = String(chunkId);
  return /^[0-9]{1,12}$/.test(text) ? text : '0';
}

/** The inbox's stored name (ADR 0020); never shown, the web app localizes Project.inbox. */
export const INBOX_STORED_NAME = 'Inbox';

/**
 * The stored name of a chat's project (#413). Never shown while it is bound to a thread; after
 * a downgrade (migration 000015 `down()`) it is the name of an ordinary project.
 */
export const CONVERSATION_STORED_NAME = 'Chat files';

/** A snippet that comes from a project's documents: a `project` or a chat's `conversation`. */
function fromProjectDocument(s: Snippet): boolean {
  return s.source === 'project' || s.source === 'conversation';
}

/** True for the agent's "cannot be reached" failure, raw or mapped (503). */
function agentUnreachable(err: unknown): boolean {
  return (
    err instanceof ProjectsAgentUnavailableError ||
    (err instanceof HttpException && err.getStatus() === 503)
  );
}

/**
 * True when the agent definitely did not carry out a delete: it refused it (a 4xx; an unknown
 * document is no error, see ProjectsAgentClient.deleteDocument), answered 503, or was never
 * asked (no token). A timeout, a lost connection, a 5xx or an unexpected answer leave it open.
 */
function agentRefused(err: unknown): boolean {
  if (err instanceof ProjectsAgentHttpError) return err.status >= 400 && err.status < 500;
  if (err instanceof ProjectsAgentUnavailableError) {
    return err.reason === 'HTTP 503' || err.reason === 'no projects token';
  }
  return false;
}

@Injectable()
export class ProjectsService implements OnModuleInit, OnApplicationBootstrap, OnModuleDestroy {
  private readonly logger = new Logger(ProjectsService.name);

  private readonly queue = new KeyedQueue();

  /**
   * Per user: the snippet purge plus row delete of `remove` and `removeDocument`, and the
   * check plus store of `persistLiveSnippets`. Separate from `queue`, so storing an answer
   * never waits for an upload.
   */
  private readonly purges = new KeyedQueue();

  /** Documents whose bytes are on their way to the agent: `queued` until it lists them. */
  private readonly storing = new Set<string>();

  /** The periodic sweep of the projects of deleted chats; cleared on shutdown. */
  private sweepTimer: ReturnType<typeof setInterval> | null = null;

  /** True while a sweep runs, so the periodic one never overlaps the one at boot. */
  private sweeping = false;

  private statusCache: {
    at: number;
    ready: Promise<{ available: boolean; calculate: boolean }>;
  } | null = null;

  constructor(
    @Inject(PROJECTS_CONFIG) private readonly cfg: ProjectsConfig,
    @Inject(PROJECT_REPOSITORY) private readonly projects: Repository<ProjectEntity>,
    @Inject(PROJECT_DOCUMENT_REPOSITORY)
    private readonly documents: Repository<ProjectDocumentEntity>,
    private readonly agent: ProjectsAgentClient,
    private readonly threads: ThreadsService,
    @Inject(PROJECT_MAX_FILE_SIZE_MB) private readonly maxFileSize: SettingSource<number>,
  ) {}

  /** The largest upload in MiB that applies now: the `projects.maxFileSizeMb` setting. */
  maxFileSizeMb(): number {
    return readSetting(this.maxFileSize);
  }

  /** maxFileSizeMb() in bytes: the cap of multer, of the check in `upload`, and of the agent. */
  maxFileSizeBytes(): number {
    return Math.floor(this.maxFileSizeMb() * MIB);
  }

  /** `projects.enabled` in polder.yaml. */
  get enabled(): boolean {
    return this.cfg.enabled;
  }

  /** 404 `projects_disabled` while projects are turned off. */
  assertEnabled(): void {
    if (!this.cfg.enabled) throw projectsDisabled();
  }

  /* ---- reads ---------------------------------------------------------------------------- */

  /** The caller's projects, newest change first; without the hidden projects of chats. */
  async list(userId: string): Promise<Project[]> {
    this.assertEnabled();
    const rows = await this.projects.find({
      where: { userId, threadId: IsNull() },
      order: { updatedAt: 'DESC' },
    });
    return this.toProjects(rows);
  }

  /**
   * The caller's project `projectId`, or 404 `project_not_found` (also for a malformed id and
   * for a project of another user), or 404 `projects_disabled`. For the chat and ask routes,
   * before any SSE header.
   */
  async requireProject(userId: string, projectId: string): Promise<Project> {
    return (await this.toProjects([await this.owned(userId, projectId, 'regular')]))[0];
  }

  /**
   * The 404s of requireProject, but the hidden project of a chat (#413) passes too: for the
   * routes that serve both (the upload guard). Resolves when the caller owns `projectId`.
   */
  async requireOwnedProject(userId: string, projectId: string): Promise<void> {
    await this.owned(userId, projectId);
  }

  /** The project with its documents (oldest upload first) and their live status. */
  async detail(
    userId: string,
    projectId: string,
    options: ProjectsCallOptions = {},
  ): Promise<ProjectDetailResponse> {
    const project = await this.owned(userId, projectId);
    const rows = await this.documents.find({
      where: { projectId },
      order: { createdAt: 'ASC' },
    });
    let live: Map<
      string,
      { status: ProjectDocument['status']; errorCode: ProjectDocument['errorCode'] }
    >;
    try {
      live = new Map((await this.agent.listDocuments(projectId, options)).map((d) => [d.id, d]));
    } catch (err) {
      throw mapAgentError(err);
    }
    const documents = rows.map((row) => {
      const state =
        live.get(row.id) ??
        (this.storing.has(row.id)
          ? { status: 'queued' as const, errorCode: null }
          : { status: 'failed' as const, errorCode: 'file_missing' as const });
      return toDocument(row, state.status, state.errorCode);
    });
    return { project: this.toProject(project, rows), documents };
  }

  /* ---- writes ----------------------------------------------------------------------------- */

  async create(userId: string, rawName: unknown): Promise<Project> {
    this.assertEnabled();
    const name = this.validName(rawName);
    return this.queue.run(userId, async () => {
      const count = await this.projects.count({
        where: { userId, inbox: false, threadId: IsNull() },
      });
      if (count >= this.cfg.maxProjectsPerUser) {
        throw projectError(
          409,
          'project_limit_reached',
          `You already have the maximum of ${this.cfg.maxProjectsPerUser} projects.`,
        );
      }
      const now = Date.now();
      const row = Object.assign(new ProjectEntity(), {
        id: randomUUID(),
        userId,
        name,
        createdAt: now,
        updatedAt: now,
      });
      await this.projects.insert(row);
      this.logger.log({ msg: 'project created', userId, projectId: row.id });
      return this.toProject(row, []);
    });
  }

  /**
   * The caller's personal inbox (ADR 0020), created when there is none: `created` is false when
   * it already existed. Not limited by `maxProjectsPerUser`. The stored name is a fixed
   * placeholder; the web app shows its own localized name for `Project.inbox`.
   */
  async inbox(userId: string): Promise<{ project: Project; created: boolean }> {
    this.assertEnabled();
    return this.queue.run(userId, async () => {
      const existing = await this.projects.findOne({ where: { userId, inbox: true } });
      if (existing) return { project: (await this.toProjects([existing]))[0], created: false };
      const now = Date.now();
      const row = Object.assign(new ProjectEntity(), {
        id: randomUUID(),
        userId,
        name: INBOX_STORED_NAME,
        createdAt: now,
        updatedAt: now,
        inbox: true,
      });
      try {
        await this.projects.insert(row);
      } catch (err) {
        // Another gateway process won the race: the unique index kept it to one inbox.
        const winner = await this.projects.findOne({ where: { userId, inbox: true } });
        if (!winner) throw err;
        return { project: (await this.toProjects([winner]))[0], created: false };
      }
      this.logger.log({ msg: 'project inbox created', userId, projectId: row.id });
      return { project: this.toProject(row, []), created: true };
    });
  }

  /**
   * The hidden project that holds the files of the caller's thread `threadId` (#413), created
   * when there is none: `created` is false when it already existed. 404 `thread_not_found` for
   * an unknown thread and for a thread of another user. Not limited by `maxProjectsPerUser`.
   */
  async conversation(
    userId: string,
    threadId: string,
  ): Promise<{ project: Project; created: boolean }> {
    this.assertEnabled();
    return this.queue.run(userId, async () => {
      await this.threads.getOwned(userId, threadId);
      const existing = await this.projects.findOne({ where: { userId, threadId } });
      if (existing) return { project: (await this.toProjects([existing]))[0], created: false };
      const now = Date.now();
      const row = Object.assign(new ProjectEntity(), {
        id: randomUUID(),
        userId,
        name: CONVERSATION_STORED_NAME,
        createdAt: now,
        updatedAt: now,
        inbox: false,
        threadId,
      });
      try {
        await this.projects.insert(row);
      } catch (err) {
        // Another gateway process won the race: the unique index kept it to one per thread.
        const winner = await this.projects.findOne({ where: { userId, threadId } });
        if (!winner) throw err;
        return { project: (await this.toProjects([winner]))[0], created: false };
      }
      this.logger.log({ msg: 'project of a chat created', userId, threadId, projectId: row.id });
      return { project: this.toProject(row, []), created: true };
    });
  }

  /**
   * The project of the caller's thread `threadId` with its documents and their live status, as
   * `detail`. 404 `thread_not_found` as `conversation`; 404 `project_not_found` while the thread
   * has no project.
   */
  async conversationDetail(
    userId: string,
    threadId: string,
    options: ProjectsCallOptions = {},
  ): Promise<ProjectDetailResponse> {
    this.assertEnabled();
    await this.threads.getOwned(userId, threadId);
    const row = await this.projects.findOne({ select: { id: true }, where: { userId, threadId } });
    if (!row) throw projectNotFound();
    return this.detail(userId, row.id, options);
  }

  /**
   * For a question in the caller's thread `threadId`: the id of the thread's project when it
   * holds at least one document (whatever its status), else null. Null while projects are
   * turned off. The caller checked the thread's owner and the `documents` feature.
   */
  async conversationProjectId(userId: string, threadId: string): Promise<string | null> {
    if (!this.cfg.enabled) return null;
    const row = await this.projects.findOne({ select: { id: true }, where: { userId, threadId } });
    if (!row) return null;
    return (await this.documentCount(row.id)) > 0 ? row.id : null;
  }

  /** 404 `project_not_found` for the hidden project of a chat too (#413). */
  async rename(userId: string, projectId: string, rawName: unknown): Promise<Project> {
    const project = await this.owned(userId, projectId, 'regular');
    if (project.inbox) {
      throw projectError(
        409,
        'project_inbox_rename_refused',
        'Your personal inbox cannot be renamed.',
      );
    }
    const name = this.validName(rawName);
    project.name = name;
    project.updatedAt = Date.now();
    await this.projects.update({ id: project.id }, { name, updatedAt: project.updatedAt });
    return (await this.toProjects([project]))[0];
  }

  /**
   * Deletes the project: the agent first (cancels its jobs, removes files and index), then the
   * project's snippets in the caller's stored thread messages (the answers stay), then the
   * rows. Agent unreachable → 503 and nothing is deleted. Snippets go before the rows so a
   * failure there leaves the project in place and the delete can simply be repeated. The
   * hidden project of a chat is 404 `project_not_found` here (#413): it goes with its chat.
   */
  async remove(
    userId: string,
    projectId: string,
    options: ProjectsCallOptions = {},
  ): Promise<DeleteProjectResponse> {
    await this.owned(userId, projectId, 'regular');
    return this.queue.run(userId, async () => {
      await this.owned(userId, projectId, 'regular');
      const deletedDocuments = await this.dropProject(userId, projectId, options);
      return { id: projectId, deletedDocuments };
    });
  }

  /**
   * Deletes project `projectId` of `userId`, inside the caller's queue: the agent first (a
   * failure is the mapped error, 503 while it cannot be reached, and nothing is deleted), then
   * the project's snippets in the caller's stored messages, then the rows. Returns how many
   * documents it held.
   */
  private async dropProject(
    userId: string,
    projectId: string,
    options: ProjectsCallOptions,
  ): Promise<number> {
    const deletedDocuments = await this.documents.count({ where: { projectId } });
    try {
      await this.agent.deleteProject(projectId, options);
    } catch (err) {
      this.logger.warn({ msg: 'project delete refused: agent failed', userId, projectId });
      throw mapAgentError(err);
    }
    const messages = await this.purges.run(userId, async () => {
      const purged = await this.threads.purgeProjectSnippets(userId, projectId);
      await this.documents.delete({ projectId });
      await this.projects.delete({ id: projectId });
      return purged;
    });
    this.logger.log({
      msg: 'project deleted',
      userId,
      projectId,
      documents: deletedDocuments,
      messagesPurged: messages,
    });
    return deletedDocuments;
  }

  /* ---- the lifetime of a chat's project (#413) ------------------------------------------- */

  /** Ties the projects of chats to their threads (ThreadsService removal listener). */
  onModuleInit(): void {
    this.threads.onRemoval({
      remove: (userId, threadId, next) => this.removeConversation(userId, threadId, next),
      afterPrune: (userId, threadIds) => this.pruneConversations(userId, threadIds),
    });
  }

  /**
   * The explicit delete of thread `threadId`: in the caller's queue, looks up its project,
   * deletes it as `remove` does, then deletes the thread (`next`), so no `conversation` or
   * upload of the same user can slip in between. Agent unreachable → 503 and the thread is not
   * deleted either. While projects are turned off the project's delete is best effort (a
   * failure is logged, the sweep removes the project later), so a chat can always be deleted.
   */
  private async removeConversation(
    userId: string,
    threadId: string,
    next: () => Promise<void>,
  ): Promise<void> {
    await this.queue.run(userId, async () => {
      const row = await this.projects.findOne({
        select: { id: true },
        where: { userId, threadId },
      });
      if (row) {
        try {
          await this.dropProject(userId, row.id, {});
        } catch (err) {
          if (this.cfg.enabled) throw err;
          this.logger.warn({
            msg: 'project of a deleted chat left for the sweep: projects are turned off',
            userId,
            threadId,
            projectId: row.id,
            outcome: err instanceof Error ? err.name : 'unknown',
          });
        }
      }
      await next();
    });
  }

  /**
   * After threads were pruned: deletes their projects, best effort, in the background
   * (ThreadsService does not await it, so a slow agent never delays a new chat; the deletes
   * run in the caller's queue). A project that cannot be deleted is logged (ids only) and left
   * for the startup sweep.
   */
  private async pruneConversations(userId: string, threadIds: string[]): Promise<void> {
    if (threadIds.length === 0) return;
    // The lookup runs in the queue too: a `conversation` that passed its thread check just
    // before the prune has inserted its row by then.
    await this.queue.run(userId, async () => {
      const rows = await this.projects.find({
        select: { id: true, threadId: true },
        where: { userId, threadId: In(threadIds) },
      });
      for (const row of rows) {
        try {
          await this.dropProject(userId, row.id, {});
        } catch (err) {
          this.logger.warn({
            msg: 'project of a pruned chat left for the sweep',
            userId,
            threadId: row.threadId,
            projectId: row.id,
            outcome: err instanceof Error ? err.name : 'unknown',
          });
        }
      }
    });
  }

  /**
   * Deletes the projects of chats whose thread is gone (left by a failed prune, a delete while
   * projects were off, or a crash), as `remove` does. Best effort per project; throws when the
   * agent cannot be reached, so the startup job can try again. Returns how many went (0 at once
   * while another sweep runs).
   */
  async sweepConversations(): Promise<number> {
    if (this.sweeping) return 0;
    this.sweeping = true;
    try {
      return await this.sweepOnce();
    } finally {
      this.sweeping = false;
    }
  }

  private async sweepOnce(): Promise<number> {
    const rows = await this.projects
      .createQueryBuilder('p')
      .leftJoin(ThreadEntity, 't', 't.id = p.threadId')
      .where('p.threadId IS NOT NULL')
      .andWhere('t.id IS NULL')
      .getMany();
    let removed = 0;
    for (const row of rows) {
      try {
        await this.queue.run(row.userId, () => this.dropProject(row.userId, row.id, {}));
        removed += 1;
      } catch (err) {
        if (agentUnreachable(err)) throw err;
        this.logger.warn({
          msg: 'project of a deleted chat could not be removed',
          userId: row.userId,
          projectId: row.id,
          outcome: err instanceof Error ? err.name : 'unknown',
        });
      }
    }
    if (rows.length > 0) {
      this.logger.log({ msg: 'projects of deleted chats swept', found: rows.length, removed });
    }
    return removed;
  }

  /**
   * Stores an uploaded document and hands its bytes to the agent, which queues it for parsing
   * and indexing. 202 with the document (normally `queued`) and the project's new counts.
   *
   * Content that the project already holds is not stored again: outcome `duplicate` with the
   * earliest such document that has not failed. When all of them failed, the upload is stored
   * and they are deleted (outcome `replaced`). A name the project already holds with other
   * content follows `onNameConflict` (PROJECT_NAME_CONFLICT_PARAM): `ask` (default) → 409
   * `project_document_name_conflict` with their ids, `keep` → added next to them, `replace` →
   * added, then the documents named in `replaceIds` (PROJECT_REPLACE_IDS_PARAM; all of that
   * name when absent) deleted as removeDocument does (outcome `replaced`). Ids that are not
   * such documents → 409 again, nothing stored.
   *
   * A document that cannot be deleted stays and is listed in `notReplacedDocumentIds`. The
   * limits were checked as if the replaced documents were gone; when one stayed and the
   * project or the user is now above a limit, the new document is removed again and the
   * limit's 409 is the answer, but only when every replaced document is known to have stayed
   * (the agent refused its delete): when some were deleted, or whether they were is unknown
   * (a timeout, even with the old version still listed: #456, replaceOld), removing the new
   * version could leave the project with less than before (#384), so it stays, the answer lists
   * what stayed in `notReplacedDocumentIds` (outcome `replaced` when one was deleted), and the
   * project or the user is above the limit (no more uploads fit) until they delete what stayed.
   */
  async upload(
    userId: string,
    projectId: string,
    file: ProjectUpload | undefined,
    options: ProjectsCallOptions = {},
    onNameConflict?: unknown,
    replaceIds?: unknown,
  ): Promise<UploadProjectDocumentResponse> {
    await this.owned(userId, projectId);
    if (!file || !file.buffer || file.buffer.length === 0) {
      throw projectError(400, 'project_file_missing', 'No file received.', 'file');
    }
    const size = file.buffer.length;
    const maxMb = this.maxFileSizeMb();
    const maxBytes = Math.floor(maxMb * MIB);
    if (size > maxBytes) throw projectFileTooLarge(maxMb);
    const extension = projectDocumentExtension(file.originalName);
    if (extension === null || !this.cfg.allowedExtensions.includes(extension)) {
      throw projectTypeNotAllowed();
    }
    if (!contentMatchesExtension(file.buffer, extension)) {
      throw projectContentMismatch();
    }
    if (!this.agent.configured) throw projectAgentUnavailable();
    const choice = conflictChoice(onNameConflict);
    const chosenIds = replaceIdsOf(replaceIds, choice, this.cfg.maxDocumentsPerProject);
    const displayName = projectDocumentDisplayName(file.originalName, extension);
    const digest = sha256(file.buffer);

    return this.queue.run(userId, async () => {
      const project = await this.owned(userId, projectId);
      // A chat deleted or pruned since: its project takes no more files (#413).
      await this.assertChatAlive(userId, project);
      const existing = await this.documents.find({
        where: { projectId },
        order: { createdAt: 'ASC' },
      });
      const sameContent = existing.filter((d) => d.sha256 === digest);
      if (sameContent.length > 0) {
        const stateOf = await this.liveStates(projectId, options);
        const earlier = sameContent.find((d) => stateOf(d).status !== 'failed');
        if (earlier) return this.duplicateOf(userId, project, earlier, stateOf(earlier));
        // Every copy failed: store this one and let it replace them.
        this.logger.log({
          msg: 'project upload: same content already in the project but failed, stored again',
          userId,
          projectId,
          sha256: digest,
          failed: sameContent.length,
        });
      }
      const key = nameKey(displayName);
      const named = existing.filter((d) => d.sha256 !== digest && nameKey(d.displayName) === key);
      let chosen: ProjectDocumentEntity[] = [];
      if (named.length > 0 && choice !== 'keep') {
        const stale =
          chosenIds !== null && [...chosenIds].some((id) => !named.some((d) => d.id === id));
        if (choice === 'ask' || stale) {
          this.logger.log({
            msg:
              choice === 'ask'
                ? 'project upload: name conflict, client to choose'
                : 'project upload: replace ids are not the documents of that name, client to choose again',
            userId,
            projectId,
            sha256: digest,
            sameName: named.length,
          });
          throw projectDocumentNameConflict(named.map((d) => d.id));
        }
        chosen = chosenIds === null ? named : named.filter((d) => chosenIds.has(d.id));
      }
      const replacing = [...sameContent, ...chosen];
      await this.assertRoomFor(userId, projectId, size, replacing);
      const row = Object.assign(new ProjectDocumentEntity(), {
        id: randomUUID(),
        projectId,
        displayName,
        extension,
        size,
        sha256: digest,
        createdAt: Date.now(),
      });
      await this.documents.insert(row);
      this.storing.add(row.id);
      const startedAt = Date.now();
      let stored;
      try {
        stored = await this.agent.putDocument(
          projectId,
          row.id,
          extension,
          file.buffer,
          maxBytes,
          options,
        );
      } catch (err) {
        await this.documents.delete({ id: row.id });
        this.forgetOnAgent(projectId, row.id, err);
        this.logger.warn({
          msg: 'project upload failed',
          userId,
          projectId,
          documentId: row.id,
          sizeBytes: size,
          sha256: digest,
          durationMs: Date.now() - startedAt,
          outcome: err instanceof Error ? err.name : 'unknown',
        });
        throw mapAgentError(err);
      } finally {
        this.storing.delete(row.id);
      }
      if (stored.sha256 !== digest || stored.sizeBytes !== size) {
        this.logger.warn({
          msg: 'project upload: the agent stored different bytes',
          projectId,
          documentId: row.id,
          sizeBytes: size,
          agentSizeBytes: stored.sizeBytes,
        });
      }
      const { replaced, notReplaced, unsure } = await this.replaceOld(
        userId,
        projectId,
        replacing,
        options,
      );
      project.updatedAt = Date.now();
      await this.projects.update({ id: projectId }, { updatedAt: project.updatedAt });
      // The limits counted the replaced documents as gone; one stayed. Removing the new document
      // again is only safe while no old version is gone, or may be: otherwise the project could
      // end up with less than it held before the upload (#384).
      const broken = notReplaced.length > 0 ? await this.limitBroken(userId, projectId) : null;
      if (broken && (replaced.length > 0 || unsure)) {
        this.logger.warn({
          msg:
            replaced.length > 0
              ? 'project upload kept above a limit: a replaced document stayed and another is gone'
              : 'project upload kept above a limit: whether a replaced document is gone is unknown',
          userId,
          projectId,
          documentId: row.id,
          sizeBytes: size,
          sha256: digest,
          replaced: replaced.length,
          notReplaced: notReplaced.length,
          limit: (broken.getResponse() as { code?: unknown }).code,
        });
      } else if (broken) {
        // Every old version stayed: without the new one the project is as it was.
        await this.discardStored(userId, projectId, row.id, options);
        this.logger.warn({
          msg: 'project upload removed again: a replaced document stayed and a limit is broken',
          userId,
          projectId,
          documentId: row.id,
          sizeBytes: size,
          sha256: digest,
          replaced: replaced.length,
          notReplaced: notReplaced.length,
        });
        throw broken;
      }
      this.logger.log({
        msg: 'project upload accepted',
        userId,
        projectId,
        documentId: row.id,
        extension,
        sizeBytes: size,
        sha256: digest,
        replaced: replaced.length,
        notReplaced: notReplaced.length,
        durationMs: Date.now() - startedAt,
      });
      return {
        document: toDocument(row, stored.status, null),
        project: (await this.toProjects([project]))[0],
        outcome: replaced.length > 0 ? 'replaced' : 'added',
        ...(replaced.length > 0 ? { replacedDocumentIds: replaced } : {}),
        ...(notReplaced.length > 0 ? { notReplacedDocumentIds: notReplaced } : {}),
      };
    });
  }

  /**
   * The live status of the project's documents, as `detail` merges it: the agent's, else
   * `queued` while the bytes are on their way, else `failed`/`file_missing`. Agent
   * unreachable → the mapped error (503), as every upload.
   */
  private async liveStates(
    projectId: string,
    options: ProjectsCallOptions,
  ): Promise<(doc: ProjectDocumentEntity) => LiveState> {
    let live: Map<string, LiveState>;
    try {
      live = new Map((await this.agent.listDocuments(projectId, options)).map((d) => [d.id, d]));
    } catch (err) {
      throw mapAgentError(err);
    }
    return (doc) =>
      live.get(doc.id) ??
      (this.storing.has(doc.id)
        ? { status: 'queued', errorCode: null }
        : { status: 'failed', errorCode: 'file_missing' });
  }

  /**
   * The answer to an upload whose content the project already holds in `doc`: nothing stored,
   * the earlier document with its live status.
   */
  private async duplicateOf(
    userId: string,
    project: ProjectEntity,
    doc: ProjectDocumentEntity,
    state: LiveState,
  ): Promise<UploadProjectDocumentResponse> {
    this.logger.log({
      msg: 'project upload: same content already in the project, not stored again',
      userId,
      projectId: project.id,
      documentId: doc.id,
      sha256: doc.sha256,
    });
    return {
      document: toDocument(doc, state.status, state.errorCode),
      project: (await this.toProjects([project]))[0],
      outcome: 'duplicate',
    };
  }

  /**
   * Deletes one document: the agent first (an unknown one there is fine), then the document's
   * snippets in the caller's stored thread messages (the answers stay), then the row. Snippets
   * go before the row for the reason given at `remove`: a failure leaves the row, and the
   * delete can be repeated.
   */
  async removeDocument(
    userId: string,
    projectId: string,
    documentId: string,
    options: ProjectsCallOptions = {},
  ): Promise<DeleteProjectDocumentResponse> {
    await this.owned(userId, projectId);
    return this.queue.run(userId, async () => {
      const project = await this.owned(userId, projectId);
      const doc = PROJECT_ID_PATTERN.test(documentId)
        ? await this.documents.findOne({ where: { id: documentId, projectId } })
        : null;
      if (!doc) throw projectDocumentNotFound();
      const messages = await this.dropDocument(userId, projectId, documentId, options);
      project.updatedAt = Date.now();
      await this.projects.update({ id: projectId }, { updatedAt: project.updatedAt });
      this.logger.log({
        msg: 'project document deleted',
        userId,
        projectId,
        documentId,
        messagesPurged: messages,
      });
      return { id: documentId, project: (await this.toProjects([project]))[0] };
    });
  }

  /**
   * Deletes one document of a project the caller owns, inside the caller's queue: the agent
   * first (unreachable → the mapped error, nothing deleted), then its snippets in the caller's
   * stored messages, then the row. Returns how many messages lost snippets.
   */
  private async dropDocument(
    userId: string,
    projectId: string,
    documentId: string,
    options: ProjectsCallOptions,
  ): Promise<number> {
    try {
      await this.agent.deleteDocument(projectId, documentId, options);
    } catch (err) {
      throw mapAgentError(err);
    }
    return this.dropRow(userId, projectId, documentId);
  }

  /** A deleted document's snippets in the caller's stored messages, then its row. */
  private dropRow(userId: string, projectId: string, documentId: string): Promise<number> {
    return this.purges.run(userId, async () => {
      const purged = await this.threads.purgeProjectSnippets(userId, projectId, documentId);
      await this.documents.delete({ id: documentId });
      return purged;
    });
  }

  /**
   * The replace step of an upload (#384): deletes the old versions in `replacing`, each on the
   * agent first. A document counts as
   *   - replaced once the agent deleted it. A failure to drop its snippets and row afterwards
   *     is retried once, then logged: the row then shows the document as `file_missing` and
   *     the user can delete it, but the old version is gone either way;
   *   - not replaced when the agent definitely did not delete it (agentRefused);
   *   - after a timeout or another failure that leaves it open, the delete is sent once more
   *     (#456). The agent runs one project's changes one at a time and answers a delete of an
   *     unknown document as done, so a success means the old version is gone, whether the first
   *     delete got there or not. When that fails too, the agent's document list decides: one
   *     missing there, or listed as `file_missing`, is gone and counts as replaced. One listed
   *     otherwise counts as not replaced, but `unsure` is true: the first delete may still be
   *     running, or not have arrived yet, and remove it after this answer, so the caller keeps
   *     the new version. The same when the list cannot be read either.
   *
   * `unsure` false thus means every document in `notReplaced` was refused by the agent and
   * stays: only then may the caller remove the new version again.
   */
  private async replaceOld(
    userId: string,
    projectId: string,
    replacing: readonly ProjectDocumentEntity[],
    options: ProjectsCallOptions,
  ): Promise<{ replaced: string[]; notReplaced: string[]; unsure: boolean }> {
    const replaced: string[] = [];
    const notReplaced: string[] = [];
    const undecided: string[] = [];
    for (const old of replacing) {
      try {
        await this.agent.deleteDocument(projectId, old.id, options);
      } catch (err) {
        // The new version is stored; the old one may stay and the user can delete it.
        const refused = agentRefused(err);
        this.logger.warn({
          msg: 'project upload: a replaced document could not be deleted',
          userId,
          projectId,
          documentId: old.id,
          outcome: err instanceof Error ? err.name : 'unknown',
        });
        if (refused || !(await this.deleteAgain(userId, projectId, old.id, options))) {
          (refused ? notReplaced : undecided).push(old.id);
          continue;
        }
      }
      replaced.push(old.id);
      await this.dropRowAfterAgentDelete(userId, projectId, old.id);
    }
    if (undecided.length === 0) return { replaced, notReplaced, unsure: false };
    let live: Map<string, AgentDocumentStatus>;
    try {
      live = new Map((await this.agent.listDocuments(projectId, options)).map((d) => [d.id, d]));
    } catch (err) {
      this.logger.warn({
        msg: 'project upload: whether a replaced document is gone is unknown, the new one stays',
        userId,
        projectId,
        undecided: undecided.length,
        outcome: err instanceof Error ? err.name : 'unknown',
      });
      return { replaced, notReplaced: [...notReplaced, ...undecided], unsure: true };
    }
    let unsure = false;
    for (const id of undecided) {
      const doc = live.get(id);
      if (doc === undefined || doc.errorCode === 'file_missing') {
        replaced.push(id);
        await this.dropRowAfterAgentDelete(userId, projectId, id);
      } else {
        // Still listed, yet a delete of it may still land (#456): never proof that it stays.
        notReplaced.push(id);
        unsure = true;
      }
    }
    if (unsure) {
      this.logger.warn({
        msg: 'project upload: whether a replaced document is gone is unknown, the new one stays',
        userId,
        projectId,
        undecided: undecided.length,
        outcome: 'still listed',
      });
    }
    return { replaced, notReplaced, unsure };
  }

  /**
   * The second delete of an old version whose first one ended open (#456): true once the agent
   * answered it, which proves the document gone. Any failure is false; the caller then cannot
   * tell whether the first delete still lands.
   */
  private async deleteAgain(
    userId: string,
    projectId: string,
    documentId: string,
    options: ProjectsCallOptions,
  ): Promise<boolean> {
    try {
      await this.agent.deleteDocument(projectId, documentId, options);
      return true;
    } catch (err) {
      this.logger.warn({
        msg: 'project upload: a replaced document could not be deleted on the second try',
        userId,
        projectId,
        documentId,
        outcome: err instanceof Error ? err.name : 'unknown',
      });
      return false;
    }
  }

  /** dropRow for a document the agent no longer has: retried once, then logged, never thrown. */
  private async dropRowAfterAgentDelete(
    userId: string,
    projectId: string,
    documentId: string,
  ): Promise<void> {
    for (let attempt = 1; ; attempt += 1) {
      try {
        await this.dropRow(userId, projectId, documentId);
        return;
      } catch (err) {
        if (attempt < 2) continue;
        this.logger.warn({
          msg: 'project upload: a replaced document is gone from the agent but its row stayed',
          userId,
          projectId,
          documentId,
          outcome: err instanceof Error ? err.name : 'unknown',
        });
        return;
      }
    }
  }

  /* ---- search (chat and ask) ---------------------------------------------------------------- */

  /**
   * The best chunks of the caller's project for `query`, as Snippets: ids `prj-<n>-<chunk>`,
   * source `project`, title the document's display name, url '', metadata `{projectId,
   * documentId}`; below `projects.scoreFloor` dropped. Hits of documents the gateway no longer
   * knows are dropped too. With `source` `conversation` (the project of a chat, #413) the
   * snippets have that source and ids `cnv-<n>-<chunk>`. With `project` the hidden project of a
   * chat is 404 `project_not_found`; with `conversation` only such a project is searched, and
   * 404 `thread_not_found` once its chat is gone.
   *
   * Throws the 404s of requireProject before the agent is called; a failing agent call throws
   * the client's error (ProjectsAgentUnavailableError, ProjectsAgentHttpError,
   * ProjectsAgentResponseError), which mapAgentError turns into an HTTP error if needed.
   */
  async searchProject(
    userId: string,
    projectId: string,
    query: string,
    topK?: number,
    options: ProjectsCallOptions = {},
    source: 'project' | 'conversation' = 'project',
  ): Promise<Snippet[]> {
    const row = await this.owned(userId, projectId, source === 'project' ? 'regular' : 'chat');
    await this.assertChatAlive(userId, row);
    const prefix = source === 'project' ? 'prj' : 'cnv';
    const requested = topK ?? (await this.defaultTopK(projectId));
    const k = Math.min(Math.max(Math.trunc(requested), 1), AGENT_TOP_K_MAX);
    const hits = await this.agent.search(projectId, query, k, options);
    if (hits.length === 0) return [];
    const docs = await this.documents.find({
      where: { projectId, id: In([...new Set(hits.map((h) => h.documentId))]) },
    });
    const names = new Map(docs.map((d) => [d.id, d.displayName]));
    const snippets: Snippet[] = [];
    for (const hit of hits) {
      const title = names.get(hit.documentId);
      if (title === undefined) continue;
      snippets.push({
        id: `${prefix}-${snippets.length}-${chunkTail(hit.chunkId)}`,
        source,
        title,
        url: '',
        score: hit.score,
        text: hit.text,
        metadata: { projectId, documentId: hit.documentId },
      });
    }
    return applyScoreFloor(snippets, this.cfg.scoreFloor, this.logger, source);
  }

  /**
   * Every document of the caller's project, whatever its status (the agent reports the ones
   * that are not ready), sorted by display name in natural order ("period 2" before "period
   * 10"; then by upload time, then id, so equal names keep a fixed order). The calculation
   * puts them in period order when their names allow it (chat/calculation-order.ts). Throws
   * the 404s of requireProject.
   */
  async calculationTargets(userId: string, projectId: string): Promise<CalculationTarget[]> {
    await this.owned(userId, projectId, 'regular');
    const rows = await this.documents.find({
      where: { projectId },
      order: { createdAt: 'ASC', id: 'ASC' },
    });
    return rows
      .map((row) => ({ id: row.id, name: row.displayName }))
      .sort((a, b) => NATURAL_ORDER.compare(a.name, b.name));
  }

  /**
   * The documents of `projectId`, whatever their status. The base of "this answer uses N of M
   * documents": a document that is still being read or failed counts too, so the note never
   * suggests that the answer saw everything while some of it is missing.
   */
  async documentCount(projectId: string): Promise<number> {
    return this.documents.countBy({ projectId });
  }

  /**
   * Hits for a project question without an explicit topK: `projects.topK`, raised to the number
   * of documents so each can be represented, up to `projects.maxSources`.
   */
  private async defaultTopK(projectId: string): Promise<number> {
    const { topK, maxSources } = this.cfg;
    if (maxSources <= topK) return topK;
    return Math.min(Math.max(topK, await this.documentCount(projectId)), maxSources);
  }

  /* ---- storing an answer ------------------------------------------------------------------- */

  /**
   * `snippets` without the project snippets whose document is gone: every snippet of another
   * source stays; a `project` or `conversation` snippet stays only while its project (owned by
   * `userId`) and its document still have their rows. Such a snippet without string ids in its
   * metadata goes too. Logs counts only.
   */
  async liveSnippets(userId: string, snippets: Snippet[]): Promise<Snippet[]> {
    const fromProjects = snippets.filter(fromProjectDocument);
    if (fromProjects.length === 0) return snippets;
    const ids = (key: 'projectId' | 'documentId'): string[] => [
      ...new Set(
        fromProjects
          .map((s) => s.metadata?.[key])
          .filter((id): id is string => typeof id === 'string' && PROJECT_ID_PATTERN.test(id)),
      ),
    ];
    const projectIds = ids('projectId');
    const documentIds = ids('documentId');
    const owned =
      projectIds.length === 0
        ? []
        : await this.projects.find({
            select: { id: true },
            where: { id: In(projectIds), userId },
          });
    const rows =
      owned.length === 0 || documentIds.length === 0
        ? []
        : await this.documents.find({
            select: { id: true, projectId: true },
            where: { id: In(documentIds), projectId: In(owned.map((p) => p.id)) },
          });
    const live = new Set(rows.map((d) => `${d.projectId}/${d.id}`));
    const kept = snippets.filter(
      (s) =>
        !fromProjectDocument(s) ||
        live.has(`${String(s.metadata?.['projectId'])}/${String(s.metadata?.['documentId'])}`),
    );
    if (kept.length < snippets.length) {
      this.logger.log({
        msg: 'snippets of deleted project documents not stored',
        userId,
        dropped: snippets.length - kept.length,
      });
    }
    return kept;
  }

  /**
   * Stores an answer's snippets through `persist`, with liveSnippets applied: for the chat and
   * ask routes, whose answers can finish after a project or document delete purged the stored
   * snippets. Runs after (or before) a running purge of the same user, never in between, so a
   * deleted document's text cannot come back into a thread. Without project snippets,
   * `persist` runs at once. The answer's citations are the caller's: one whose snippet was
   * dropped stays, as after a purge.
   */
  persistLiveSnippets<T>(
    userId: string,
    snippets: Snippet[],
    persist: (snippets: Snippet[]) => Promise<T>,
  ): Promise<T> {
    if (!snippets.some(fromProjectDocument)) return persist(snippets);
    return this.purges.run(userId, async () => persist(await this.liveSnippets(userId, snippets)));
  }

  /* ---- capability --------------------------------------------------------------------------- */

  /**
   * CapabilitiesResponse.projects for a user: absent while projects are turned off; else
   * available when the user has the `documents` feature, the gateway holds the agent's token,
   * and the agent says it serves projects (cached for PROJECTS_STATUS_CACHE_MS). `calculate:
   * true` is added while available and the agent says it calculates (#319).
   */
  async capability(documentsGranted: boolean): Promise<ProjectsCapability | undefined> {
    if (!this.cfg.enabled) return undefined;
    const limits = {
      maxFileSizeMb: this.maxFileSizeMb(),
      allowedExtensions: [...this.cfg.allowedExtensions],
    };
    if (!documentsGranted || !this.agent.configured) return { available: false, ...limits };
    const agent = await this.agentReady();
    return agent.available && agent.calculate
      ? { available: true, ...limits, calculate: true }
      : { available: agent.available, ...limits };
  }

  /**
   * True while a calculation can be asked: projects on, the gateway holds the agent's token,
   * and the agent reports `calculate: true` in `GET /projects/status` (cached for
   * PROJECTS_STATUS_CACHE_MS). False is a 409 `calculation_unavailable` before any SSE header.
   */
  async calculationAvailable(): Promise<boolean> {
    if (!this.cfg.enabled || !this.agent.configured) return false;
    const agent = await this.agentReady();
    return agent.available && agent.calculate;
  }

  private agentReady(): Promise<{ available: boolean; calculate: boolean }> {
    const now = Date.now();
    if (this.statusCache && now - this.statusCache.at < PROJECTS_STATUS_CACHE_MS) {
      return this.statusCache.ready;
    }
    const ready = this.agent.features();
    this.statusCache = { at: now, ready };
    return ready;
  }

  /* ---- startup orphan cleanup --------------------------------------------------------------- */

  /**
   * With the agent's token: the sweep of the projects of deleted chats (also while projects are
   * turned off, when a chat delete leaves them behind), at boot and then every
   * CONVERSATION_SWEEP_INTERVAL_MS; and, while projects are on, the orphan cleanup after it.
   */
  onApplicationBootstrap(): void {
    if (!this.agent.configured) return;
    this.scheduleOrphanCleanup(1);
    this.sweepTimer = setInterval(() => this.periodicSweep(), CONVERSATION_SWEEP_INTERVAL_MS);
    this.sweepTimer.unref();
  }

  onModuleDestroy(): void {
    if (this.sweepTimer) clearInterval(this.sweepTimer);
    this.sweepTimer = null;
  }

  private periodicSweep(): void {
    this.sweepConversations().catch((err: unknown) => {
      this.logger.warn({
        msg: 'sweep of the projects of deleted chats skipped',
        outcome: err instanceof Error ? err.name : 'unknown',
      });
    });
  }

  private scheduleOrphanCleanup(attempt: number): void {
    // The chats' projects first: what the sweep removes is no orphan for cleanupOrphans.
    const run = async (): Promise<void> => {
      await this.sweepConversations();
      if (this.cfg.enabled) await this.cleanupOrphans();
    };
    run().catch((err: unknown) => {
      if (agentUnreachable(err) && attempt < ORPHAN_CLEANUP_ATTEMPTS) {
        setTimeout(() => this.scheduleOrphanCleanup(attempt + 1), ORPHAN_CLEANUP_RETRY_MS).unref();
        return;
      }
      this.logger.warn(
        `project orphan cleanup skipped: ${err instanceof Error ? err.name : 'unknown error'}`,
      );
    });
  }

  /**
   * Deletes the agent's projects that have no row in the gateway's database (left behind by a
   * crash between the agent's store and the row, or a restored database). Best effort: one
   * failing delete is logged and the rest go on. Returns how many were deleted, and logs it.
   * Throws when the agent cannot list its projects.
   *
   * Does nothing (and warns, with counts only) when the gateway has no project rows at all
   * while the agent has projects, or when more than half of the agent's projects have no row:
   * that is a gateway started against an empty, older (a backup) or different database, not a
   * set of orphans, and deleting would destroy uploads that are newer than the database.
   */
  async cleanupOrphans(): Promise<number> {
    const listed = (await this.agent.listProjects()).filter((id) => PROJECT_ID_PATTERN.test(id));
    if (listed.length === 0) {
      this.logger.log({ msg: 'project orphan cleanup done', agentProjects: 0, removed: 0 });
      return 0;
    }
    const gatewayProjects = await this.projects.count();
    if (gatewayProjects === 0) {
      this.logger.warn({
        msg: 'project orphan cleanup skipped: the gateway has no projects but the agent has some',
        agentProjects: listed.length,
        gatewayProjects,
      });
      return 0;
    }
    const known = new Set(
      (await this.projects.find({ select: { id: true }, where: { id: In(listed) } })).map(
        (p) => p.id,
      ),
    );
    const orphans = listed.length - known.size;
    if (orphans * 2 > listed.length) {
      this.logger.warn({
        msg: 'project orphan cleanup skipped: most of the agent projects are unknown here',
        agentProjects: listed.length,
        gatewayProjects,
        orphans,
      });
      return 0;
    }
    let deleted = 0;
    for (const projectId of listed) {
      if (known.has(projectId)) continue;
      try {
        await this.agent.deleteProject(projectId);
        deleted += 1;
        this.logger.log({ msg: 'orphan project removed from the agent', projectId });
      } catch (err) {
        this.logger.warn({
          msg: 'orphan project could not be removed',
          projectId,
          outcome: err instanceof Error ? err.name : 'unknown',
        });
      }
    }
    this.logger.log({
      msg: 'project orphan cleanup done',
      agentProjects: listed.length,
      orphans,
      removed: deleted,
    });
    return deleted;
  }

  /* ---- helpers ------------------------------------------------------------------------------ */

  /**
   * The caller's project row, or the 404s. `kind` `regular` also answers 404
   * `project_not_found` for the hidden project of a chat (#413), which is no project the user
   * can pick, rename or delete; `chat` only accepts such a project.
   */
  private async owned(
    userId: string,
    projectId: string,
    kind: 'any' | 'regular' | 'chat' = 'any',
  ): Promise<ProjectEntity> {
    this.assertEnabled();
    if (typeof projectId !== 'string' || !PROJECT_ID_PATTERN.test(projectId)) {
      throw projectNotFound();
    }
    const row = await this.projects.findOne({ where: { id: projectId } });
    if (!row || row.userId !== userId) throw projectNotFound();
    if (kind === 'regular' && row.threadId !== null) throw projectNotFound();
    if (kind === 'chat' && row.threadId === null) throw projectNotFound();
    return row;
  }

  /**
   * For the project of a chat: 404 `thread_not_found` when its thread is gone (deleted or
   * pruned while the project still waits for its own delete), so nothing is added to it or
   * read from it any more. A regular project passes.
   */
  private async assertChatAlive(userId: string, row: ProjectEntity): Promise<void> {
    if (row.threadId !== null) await this.threads.getOwned(userId, row.threadId);
  }

  private validName(raw: unknown): string {
    const name = normalizeProjectName(raw);
    if (name === null) {
      throw projectError(
        400,
        'project_name_invalid',
        'A project name needs 1 to 80 characters and no control characters.',
        'name',
      );
    }
    return name;
  }

  /**
   * 409 when one more document of `size` bytes would break a per-project or per-user limit.
   * The documents in `replacing` go once the upload is stored, so they do not count.
   */
  private async assertRoomFor(
    userId: string,
    projectId: string,
    size: number,
    replacing: ProjectDocumentEntity[] = [],
  ): Promise<void> {
    const freed = replacing.reduce((sum, d) => sum + d.size, 0);
    const used = await this.usage(userId, projectId);
    if (used.documents - replacing.length >= this.cfg.maxDocumentsPerProject) {
      throw this.documentLimitReached();
    }
    if (used.bytes - freed + size > this.cfg.maxBytesPerUser) {
      throw this.storageLimitReached();
    }
  }

  /** The limit's 409 when the project or the user is above a limit now, else null. */
  private async limitBroken(userId: string, projectId: string): Promise<HttpException | null> {
    const used = await this.usage(userId, projectId);
    if (used.documents > this.cfg.maxDocumentsPerProject) return this.documentLimitReached();
    if (used.bytes > this.cfg.maxBytesPerUser) return this.storageLimitReached();
    return null;
  }

  /**
   * The project's document count and the bytes of all the user's documents, without the
   * projects of chats that are gone (they wait for the sweep and are no longer the user's).
   */
  private async usage(
    userId: string,
    projectId: string,
  ): Promise<{ documents: number; bytes: number }> {
    const documents = await this.documents.count({ where: { projectId } });
    const row = await this.documents
      .createQueryBuilder('d')
      .innerJoin(ProjectEntity, 'p', 'p.id = d.projectId')
      .leftJoin(ThreadEntity, 't', 't.id = p.threadId')
      .where('p.userId = :userId', { userId })
      .andWhere('(p.threadId IS NULL OR t.id IS NOT NULL)')
      .select('COALESCE(SUM(d.size), 0)', 'total')
      .getRawOne<{ total: number | string }>();
    return { documents, bytes: Number(row?.total ?? 0) };
  }

  private documentLimitReached(): HttpException {
    return projectError(
      409,
      'project_document_limit_reached',
      `This project already holds the maximum of ${this.cfg.maxDocumentsPerProject} documents.`,
    );
  }

  private storageLimitReached(): HttpException {
    return projectError(
      409,
      'project_storage_limit_reached',
      'This upload would take your documents above the storage limit.',
    );
  }

  /**
   * Removes a document this upload just stored: the agent first (a failure is logged, and the
   * row goes anyway, so the limits hold; search drops hits of documents without a row), then
   * its snippets, then the row.
   */
  private async discardStored(
    userId: string,
    projectId: string,
    documentId: string,
    options: ProjectsCallOptions,
  ): Promise<void> {
    try {
      await this.agent.deleteDocument(projectId, documentId, options);
    } catch (err) {
      this.logger.warn({
        msg: 'project upload: the agent could not delete a document removed again',
        projectId,
        documentId,
        outcome: err instanceof Error ? err.name : 'unknown',
      });
    }
    await this.purges.run(userId, async () => {
      await this.threads.purgeProjectSnippets(userId, projectId, documentId);
      await this.documents.delete({ id: documentId });
    });
  }

  /**
   * After a failed store, asks the agent to drop the document too (in the background, errors
   * ignored): a timeout can strike after the agent kept the bytes. Not after the agent's own
   * refusals of the upload, which store nothing.
   */
  private forgetOnAgent(projectId: string, documentId: string, err: unknown): void {
    if (err instanceof ProjectsAgentHttpError && [409, 413, 415].includes(err.status)) return;
    this.agent.deleteDocument(projectId, documentId).catch(() => undefined);
  }

  private async toProjects(rows: ProjectEntity[]): Promise<Project[]> {
    if (rows.length === 0) return [];
    const totals: { projectId: string; count: number | string; bytes: number | string }[] =
      await this.documents
        .createQueryBuilder('d')
        .select('d.projectId', 'projectId')
        .addSelect('COUNT(*)', 'count')
        .addSelect('COALESCE(SUM(d.size), 0)', 'bytes')
        .where('d.projectId IN (:...ids)', { ids: rows.map((r) => r.id) })
        .groupBy('d.projectId')
        .getRawMany();
    const byId = new Map(totals.map((t) => [t.projectId, t]));
    return rows.map((row) => {
      const t = byId.get(row.id);
      return toProjectDto(row, Number(t?.count ?? 0), Number(t?.bytes ?? 0));
    });
  }

  private toProject(row: ProjectEntity, docs: ProjectDocumentEntity[]): Project {
    return toProjectDto(
      row,
      docs.length,
      docs.reduce((sum, d) => sum + d.size, 0),
    );
  }
}

function toProjectDto(row: ProjectEntity, documentCount: number, totalBytes: number): Project {
  return {
    id: row.id,
    name: row.name,
    createdAt: row.createdAt,
    updatedAt: row.updatedAt,
    documentCount,
    totalBytes,
    ...(row.inbox ? { inbox: true } : {}),
  };
}

function toDocument(
  row: ProjectDocumentEntity,
  status: ProjectDocument['status'],
  errorCode: ProjectDocument['errorCode'],
): ProjectDocument {
  return {
    id: row.id,
    projectId: row.projectId,
    name: row.displayName,
    extension: row.extension as ProjectDocumentExtension,
    sizeBytes: row.size,
    createdAt: row.createdAt,
    status,
    errorCode: status === 'failed' ? errorCode : null,
  };
}
