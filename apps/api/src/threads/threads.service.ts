/**
 * ThreadsService — business logic for the /api/threads surface.
 *
 * Ownership rule: every read/write is scoped by userId. Methods that take
 * a threadId AND a userId throw NotFoundException when the row does not
 * belong to the caller. This avoids leaking enumeration data — same shape
 * regardless of whether the thread exists at all or simply belongs to
 * someone else.
 *
 * Auto-prune: when creating a thread we delete the oldest threads beyond
 * `config.threads.lastN` for that user. Cascade on the messages FK keeps
 * the messages table in sync.
 *
 * Removal listeners (#413, ADR 0024): what belongs to a thread but lives
 * elsewhere (the files of a chat, kept by ProjectsService) registers with
 * `onRemoval`, so this service needs no import of it. An explicit delete
 * goes through every listener's `remove`, which does its own cleanup and then
 * deletes the rows by calling `next` inside its own critical section (so
 * nothing of its kind can be added to the thread between its cleanup and the
 * delete). A listener that throws, or never calls `next`, leaves the thread
 * in place, and its error is the answer (a 503 while the filesystem agent is
 * down). Pruning is automatic and must neither fail nor delay a request:
 * `afterPrune` is started once the rows are gone and not awaited, and a
 * failure there is logged (counts and the user id only) and ignored.
 *
 * Detail decorators (#299, ADR 0031): what the owner sees with a message but is kept elsewhere
 * (the ratings, by FeedbackService) is added through `onDetail`, for the same reason.
 */

import { Inject, Injectable, Logger, NotFoundException } from '@nestjs/common';
import { ConfigService } from '@nestjs/config';
import { randomUUID } from 'node:crypto';
import { In, Repository } from 'typeorm';
import {
  type ApiErrorBody,
  type AskRequest,
  type Citation,
  isAskMode,
  type QuestionFilter,
  type Snippet,
  type StoredAsk,
  type Thread,
  type ThreadMessage,
} from '@polder-ai/shared-types';

import { stripCoverageNote } from '../common/answer-texts';
import { isRepeatQuestion } from './repeat-question';
import type { PolderConfig, ThreadsConfig } from '../config/configuration';
import { THREAD_REPOSITORY, MESSAGE_REPOSITORY } from '../persistence/persistence.module';
import { ThreadEntity } from '../persistence/entities/thread.entity';
import { MessageEntity, type MessageRole } from '../persistence/entities/message.entity';

/** The value of the legacy `messages.mode` column (NOT NULL): every answer is local. */
const MESSAGE_MODE = 'local';

/** Title of a thread created without one (and of a blank first question). */
const DEFAULT_THREAD_TITLE = 'New chat';

/** Labels of the previous turns in the threadSummary sent to fusion. */
const SUMMARY_QUESTION_LABEL = 'Previous question';
const SUMMARY_ANSWER_LABEL = 'Previous answer';

/** The roles of a turn in the threadSummary; a recorded failure (`error`, #389) is none. */
const SUMMARY_ROLES: MessageRole[] = ['user', 'assistant'];

export interface PersistMessageInput {
  threadId: string;
  role: MessageRole;
  content: string;
  citations?: Citation[];
  snippets?: Snippet[];
  /** Marks `content` as a partial answer (generation stopped early). */
  interrupted?: boolean;
  /** Marks `content` as a model answer without a valid citation (fusion's `uncited`). */
  uncited?: boolean;
  /** The options of a user message (storedAsk). */
  ask?: StoredAsk;
  /** The question filters the agents searched with for this answer. */
  questionFilters?: QuestionFilter[];
}

/**
 * The options of `req` to store with its question (#458), undefined for an ordinary question.
 * The question, the thread and `topK` are not among them.
 */
export function storedAsk(
  req: Pick<AskRequest, 'mode' | 'projectId' | 'picks'>,
): StoredAsk | undefined {
  const ask: StoredAsk = {
    ...(req.mode !== undefined && req.mode !== 'answer' && { mode: req.mode }),
    ...(req.projectId !== undefined && { projectId: req.projectId }),
    ...(req.picks !== undefined && req.picks.length > 0 && { picks: req.picks }),
  };
  return Object.keys(ask).length > 0 ? ask : undefined;
}

/** Something that lives as long as a thread, outside the threads and messages tables. */
export interface ThreadRemovalListener {
  /**
   * An explicit delete of `threadId` (the owner was checked): clean up, then call `next`, which
   * deletes the rows (or runs the next listener). A rejection before `next` cancels the delete.
   */
  remove(userId: string, threadId: string, next: () => Promise<void>): Promise<void>;
  /**
   * After `threadIds` were pruned (their rows are gone). Started in the background, never
   * awaited by the request that pruned; a rejection is logged.
   */
  afterPrune(userId: string, threadIds: string[]): Promise<void>;
}

/**
 * Adds to `messages`, the answer of GET /api/threads/:id to its owner, what is kept elsewhere;
 * `rows` are the stored messages, in the same order. A rejection is logged, and the thread
 * shows without it.
 */
export type ThreadDetailDecorator = (
  thread: ThreadEntity,
  rows: readonly MessageEntity[],
  messages: ThreadMessage[],
) => Promise<void>;

@Injectable()
export class ThreadsService {
  private readonly logger = new Logger(ThreadsService.name);

  private readonly removalListeners = new Set<ThreadRemovalListener>();
  private readonly detailDecorators = new Set<ThreadDetailDecorator>();

  constructor(
    private readonly cfg: ConfigService,
    @Inject(THREAD_REPOSITORY) private readonly threads: Repository<ThreadEntity>,
    @Inject(MESSAGE_REPOSITORY) private readonly messages: Repository<MessageEntity>,
  ) {}

  private threadsCfg(): ThreadsConfig {
    return (
      this.cfg.get<PolderConfig['threads']>('threads') ?? {
        databasePath: 'data/threads.db',
        lastN: 20,
        followupContextTurns: 1,
        autoTitleMaxChars: 60,
        followupRelevanceThreshold: 0,
        followupRewrite: { enabled: false, timeoutMs: 1000 },
      }
    );
  }

  /** Registers `listener` for thread deletes and prunes; returns the function that removes it. */
  onRemoval(listener: ThreadRemovalListener): () => void {
    this.removalListeners.add(listener);
    return () => {
      this.removalListeners.delete(listener);
    };
  }

  /** Registers `decorate` for `detail`; returns the function that removes it. */
  onDetail(decorate: ThreadDetailDecorator): () => void {
    this.detailDecorators.add(decorate);
    return () => {
      this.detailDecorators.delete(decorate);
    };
  }

  async list(userId: string): Promise<Thread[]> {
    const rows = await this.threads.find({
      where: { userId },
      order: { updatedAt: 'DESC' },
      take: this.threadsCfg().lastN,
    });
    return rows.map(toThreadDto);
  }

  async getOwned(userId: string, threadId: string): Promise<ThreadEntity> {
    const row = await this.threads.findOne({ where: { id: threadId } });
    if (!row || row.userId !== userId) {
      throw new NotFoundException({
        statusCode: 404,
        code: 'thread_not_found',
        message: 'Thread not found.',
      } satisfies ApiErrorBody);
    }
    return row;
  }

  async detail(
    userId: string,
    threadId: string,
  ): Promise<{ thread: Thread; messages: ThreadMessage[] }> {
    const thread = await this.getOwned(userId, threadId);
    const rows = await this.messages.find({
      where: { threadId },
      order: { createdAt: 'ASC' },
    });
    const messages = rows.map(toMessageDto);
    for (const decorate of this.detailDecorators) {
      try {
        await decorate(thread, rows, messages);
      } catch (err) {
        this.logger.warn({
          msg: 'thread detail: a decorator failed',
          outcome: err instanceof Error ? err.name : 'unknown',
        });
      }
    }
    return { thread: toThreadDto(thread), messages };
  }

  async create(userId: string, title?: string): Promise<Thread> {
    const now = Date.now();
    const row: ThreadEntity = Object.assign(new ThreadEntity(), {
      id: randomUUID(),
      userId,
      title: title && title.trim().length > 0 ? title : DEFAULT_THREAD_TITLE,
      createdAt: now,
      updatedAt: now,
      messageCount: 0,
      hasSpecial: 0,
    });
    await this.threads.insert(row);
    await this.pruneOldest(userId);
    return toThreadDto(row);
  }

  async rename(userId: string, threadId: string, title: string): Promise<Thread> {
    const trimmed = title.trim();
    if (trimmed.length === 0) {
      throw new NotFoundException({ message: 'title must be a non-empty string' });
    }
    const row = await this.getOwned(userId, threadId);
    row.title = trimmed.slice(0, 200);
    row.updatedAt = Date.now();
    await this.threads.save(row);
    return toThreadDto(row);
  }

  /**
   * Deletes the thread and its messages, through every removal listener's `remove` (a
   * listener that throws leaves the thread in place, and its error is the answer).
   */
  async remove(userId: string, threadId: string): Promise<void> {
    await this.getOwned(userId, threadId);
    const deleteRows = async (): Promise<void> => {
      // Cascade in the migration handles messages, but be explicit so unit
      // tests using in-memory SQLite (where FK enforcement may be off) work.
      await this.messages.delete({ threadId });
      await this.threads.delete({ id: threadId });
    };
    const chain = [...this.removalListeners].reduceRight<() => Promise<void>>(
      (next, listener) => () => listener.remove(userId, threadId, next),
      deleteRows,
    );
    await chain();
  }

  /**
   * Auto-derive a thread title from the user's first question.
   * Truncates at the configured max chars and falls back to the last word
   * boundary so we don't cut off mid-word.
   */
  deriveTitle(question: string): string {
    const max = this.threadsCfg().autoTitleMaxChars;
    const cleaned = question.replace(/\s+/g, ' ').trim();
    if (cleaned.length <= max) {
      return cleaned.length > 0 ? cleaned : DEFAULT_THREAD_TITLE;
    }
    const truncated = cleaned.slice(0, max);
    const lastSpace = truncated.lastIndexOf(' ');
    if (lastSpace > Math.floor(max * 0.6)) {
      return truncated.slice(0, lastSpace).trimEnd();
    }
    return truncated.trimEnd();
  }

  /**
   * Persist a message and bump the parent thread counters.
   * Used by AskService and ChatStreamService.
   */
  async persistMessage(input: PersistMessageInput): Promise<MessageEntity> {
    const id = randomUUID();
    const now = Date.now();
    const row: MessageEntity = Object.assign(new MessageEntity(), {
      id,
      threadId: input.threadId,
      role: input.role,
      content: input.content,
      mode: MESSAGE_MODE,
      citations:
        input.citations && input.citations.length > 0 ? JSON.stringify(input.citations) : '',
      snippets: input.snippets && input.snippets.length > 0 ? JSON.stringify(input.snippets) : '',
      interrupted: input.interrupted ? 1 : 0,
      uncited: input.uncited ? 1 : 0,
      ask: input.ask ? JSON.stringify(input.ask) : '',
      questionFilters:
        input.questionFilters && input.questionFilters.length > 0
          ? JSON.stringify(input.questionFilters)
          : '',
      createdAt: now,
    });
    await this.messages.insert(row);

    const thread = await this.threads.findOne({ where: { id: input.threadId } });
    if (thread) {
      thread.messageCount += 1;
      thread.updatedAt = now;
      await this.threads.save(thread);
    }
    return row;
  }

  /**
   * Removes the failed turn that `question` asks again (#458): when the thread ends with a
   * recorded failure (role `error`, #389) and the user message before it has the same text, both
   * rows are deleted, so the retry stores the question once and a reload shows the new turn only.
   * Call it before the retry's own question is stored, and before the summary and the follow-up
   * turns are read. A thread that ends in anything else, or in another question, is left alone.
   * Returns true when a turn was removed.
   */
  async dropFailedTurn(threadId: string, question: string): Promise<boolean> {
    const [last, before] = await this.messages.find({
      where: { threadId },
      order: { createdAt: 'DESC' },
      take: 2,
    });
    if (last?.role !== 'error' || before?.role !== 'user' || before.content !== question) {
      return false;
    }
    await this.messages.delete({ id: In([last.id, before.id]) });
    const thread = await this.threads.findOne({ where: { id: threadId } });
    if (thread) {
      thread.messageCount = Math.max(0, thread.messageCount - 2);
      await this.threads.save(thread);
    }
    return true;
  }

  /**
   * Concatenate the last `followupContextTurns` user/assistant pairs into a
   * compact threadSummary string. Returns undefined when no prior turns
   * exist so the caller can omit the field on the FusionRequest.
   *
   * Raw snippets are deliberately NOT included — they are already condensed
   * into the previous assistant answer, and re-feeding them would inflate
   * the prompt token budget without adding signal.
   *
   * Also undefined when `question` (the new question, not stored yet) repeats
   * the previous question (#420, see repeat-question.ts): a repeated question
   * gets a fresh answer, not one steered by the answer it had before.
   *
   * Rows with role `error` (a recorded failure, #389) are no turn: they are left out before the
   * last turns are counted, so they never take the place of a question or an answer.
   */
  async buildThreadSummary(threadId: string, question?: string): Promise<string | undefined> {
    const turns = this.threadsCfg().followupContextTurns;
    if (turns <= 0) {
      return undefined;
    }
    const rows = await this.messages.find({
      where: { threadId, role: In(SUMMARY_ROLES) },
      order: { createdAt: 'DESC' },
      take: turns * 2,
    });
    if (rows.length === 0) {
      return undefined;
    }
    rows.reverse();
    const previousQuestion = rows.filter((m) => m.role === 'user').at(-1)?.content;
    if (question !== undefined && isRepeatQuestion(question, previousQuestion)) {
      return undefined;
    }
    const parts: string[] = [];
    for (let i = 0; i < rows.length; i++) {
      const m = rows[i];
      if (m.role === 'user') {
        parts.push(`${SUMMARY_QUESTION_LABEL}: ${m.content}`);
      } else if (m.role === 'assistant') {
        parts.push(`${SUMMARY_ANSWER_LABEL}: ${stripCoverageNote(m.content)}`);
      }
    }
    return parts.length > 0 ? parts.join('\n') : undefined;
  }

  /**
   * The last `maxTurns` question-and-answer turns of the thread, oldest first, for rewriting a
   * follow-up question into a search query (#433, FollowupRewriteService). Call it before the new
   * question is stored. Rows with role `error` are left out, as in buildThreadSummary; a question
   * whose answer is missing gets an empty answer. The answers keep their full text: the caller
   * shortens them.
   */
  async followupTurns(
    threadId: string,
    maxTurns: number,
  ): Promise<{ question: string; answer: string }[]> {
    if (maxTurns <= 0) return [];
    const rows = await this.messages.find({
      where: { threadId, role: In(SUMMARY_ROLES) },
      order: { createdAt: 'DESC' },
      take: maxTurns * 2,
    });
    rows.reverse();
    const turns: { question: string; answer: string }[] = [];
    for (const m of rows) {
      if (m.role === 'user') {
        turns.push({ question: m.content, answer: '' });
      } else if (m.role === 'assistant' && turns.length > 0 && turns.at(-1)?.answer === '') {
        turns[turns.length - 1].answer = stripCoverageNote(m.content);
      }
    }
    return turns.slice(-maxTurns);
  }

  /**
   * Removes the snippets of project `projectId` (source `project`, or `conversation` for the
   * files of a chat (#413); `metadata.projectId`) from the stored messages of `userId`'s
   * threads, after the project was deleted (ADR 0017). With
   * `documentId`, only that document's snippets (`metadata.documentId`), after the document was
   * deleted. The answer text and the citations stay; a citation whose snippet is gone shows no
   * source. Returns how many messages changed. Messages whose snippets do not parse are left
   * alone.
   */
  async purgeProjectSnippets(
    userId: string,
    projectId: string,
    documentId?: string,
  ): Promise<number> {
    // A LIKE on the serialized JSON narrows the rows; the parse below decides.
    const rows = await this.messages
      .createQueryBuilder('m')
      .innerJoin(ThreadEntity, 't', 't.id = m.threadId')
      .where('t.userId = :userId', { userId })
      .andWhere(`m.snippets LIKE :pattern ESCAPE '\\'`, {
        pattern: `%${escapeLike(documentId ?? projectId)}%`,
      })
      .getMany();
    let changed = 0;
    for (const row of rows) {
      let snippets: Snippet[];
      try {
        snippets = JSON.parse(row.snippets) as Snippet[];
      } catch {
        continue;
      }
      if (!Array.isArray(snippets)) continue;
      const kept = snippets.filter(
        (s) =>
          !(
            (s?.source === 'project' || s?.source === 'conversation') &&
            s.metadata?.['projectId'] === projectId &&
            (documentId === undefined || s.metadata?.['documentId'] === documentId)
          ),
      );
      if (kept.length === snippets.length) continue;
      await this.messages.update(
        { id: row.id },
        { snippets: kept.length > 0 ? JSON.stringify(kept) : '' },
      );
      changed += 1;
    }
    return changed;
  }

  private async pruneOldest(userId: string): Promise<void> {
    const lastN = this.threadsCfg().lastN;
    const total = await this.threads.count({ where: { userId } });
    if (total <= lastN) {
      return;
    }
    const overflow = total - lastN;
    const oldest = await this.threads.find({
      where: { userId },
      order: { updatedAt: 'ASC' },
      take: overflow,
    });
    if (oldest.length === 0) return;
    const ids = oldest.map((t) => t.id);
    this.logger.debug(`pruning ${ids.length} stale thread(s) for user ${userId}`);
    for (const id of ids) {
      await this.messages.delete({ threadId: id });
    }
    await this.threads.delete(ids);
    // In the background: a slow listener (the filesystem agent) must not delay a new chat.
    for (const listener of this.removalListeners) {
      void Promise.resolve()
        .then(() => listener.afterPrune(userId, ids))
        .catch((err: unknown) => {
          this.logger.warn({
            msg: 'pruned threads: a removal listener failed',
            userId,
            threads: ids.length,
            outcome: err instanceof Error ? err.name : 'unknown',
          });
        });
    }
  }
}

/** `value` for a LIKE pattern with `ESCAPE '\'`: its own `%`, `_` and `\` match literally. */
function escapeLike(value: string): string {
  return value.replace(/[\\%_]/g, (c) => `\\${c}`);
}

function toThreadDto(row: ThreadEntity): Thread {
  return {
    id: row.id,
    title: row.title,
    createdAt: row.createdAt,
    updatedAt: row.updatedAt,
    messageCount: row.messageCount,
  };
}

function toMessageDto(row: MessageEntity): ThreadMessage {
  const m: ThreadMessage = {
    id: row.id,
    threadId: row.threadId,
    role: row.role,
    content: row.content,
    createdAt: row.createdAt,
  };
  if (row.interrupted) {
    m.interrupted = true;
  }
  if (row.uncited) {
    m.uncited = true;
  }
  if (row.citations && row.citations.length > 0) {
    try {
      m.citations = JSON.parse(row.citations) as Citation[];
    } catch {
      // ignore corrupt JSON — drop the field rather than throwing.
    }
  }
  if (row.snippets && row.snippets.length > 0) {
    try {
      m.snippets = JSON.parse(row.snippets) as Snippet[];
    } catch {
      // ignore
    }
  }
  const ask = parseStoredAsk(row.ask);
  if (ask) m.ask = ask;
  const questionFilters = parseJson(row.questionFilters);
  if (Array.isArray(questionFilters) && questionFilters.length > 0) {
    m.questionFilters = questionFilters as QuestionFilter[];
  }
  return m;
}

/** The value of a JSON column; undefined when it is empty or corrupt. */
function parseJson(raw: string): unknown {
  if (!raw) return undefined;
  try {
    return JSON.parse(raw);
  } catch {
    return undefined;
  }
}

/** The `ask` column: only the options this version knows, undefined when none is left. */
function parseStoredAsk(raw: string): StoredAsk | undefined {
  const value = parseJson(raw);
  if (typeof value !== 'object' || value === null) return undefined;
  const { mode, projectId, picks } = value as Record<string, unknown>;
  return storedAsk({
    mode: isAskMode(mode) ? mode : undefined,
    projectId: typeof projectId === 'string' ? projectId : undefined,
    picks:
      Array.isArray(picks) && picks.every((p) => typeof p === 'string')
        ? (picks as string[])
        : undefined,
  });
}
