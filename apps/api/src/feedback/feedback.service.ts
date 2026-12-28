/**
 * FeedbackService: ratings of answers (#299, ADR 0031), off unless the runtime setting
 * `feedback.enabled` is on.
 *
 *   - A rating belongs to one stored answer and to its user. It is private: `list` and `export`
 *     read shared rows only, and a row that is not shared holds no question or title at all.
 *   - Sharing copies the snapshot of feedback.snapshot.ts into the row, or is refused when the
 *     answer is private (400 `invalid_request`, field `shared`). Taking it back empties the row's
 *     snapshot.
 *   - An administrator gets the rating, the question, the cited titles and the day: no user,
 *     thread or message id, no answer text and no time of day (what the request log still gives
 *     away is in the ADR). Removing an entry takes the sharing back; the user keeps the rating.
 *   - A deleted chat takes its ratings along, shared or not. When a chat is pruned, the private
 *     ratings go and a shared one loses its user, thread and message (`detachGone`, also at
 *     startup). Both happen while feedback is off too.
 *   - While feedback is off, a user still sees which of the own answers are shared, to take that
 *     back. Private ratings and the preview for sharing stay hidden then.
 *
 * Nothing here is logged.
 */

import { randomUUID } from 'node:crypto';
import { Inject, Injectable, NotFoundException, type OnModuleInit } from '@nestjs/common';
import type {
  EvalQuestion,
  FeedbackExport,
  FeedbackExportRequest,
  FeedbackItem,
  FeedbackListResponse,
  MessageFeedback,
  MessageFeedbackRequest,
  ThreadMessage,
} from '@polder-ai/shared-types';
import { In, Repository } from 'typeorm';

import { MessageFeedbackEntity } from '../persistence/entities/message-feedback.entity';
import { MessageEntity } from '../persistence/entities/message.entity';
import { ProjectEntity } from '../persistence/entities/project.entity';
import type { ThreadEntity } from '../persistence/entities/thread.entity';
import {
  FEEDBACK_REPOSITORY,
  MESSAGE_REPOSITORY,
  PROJECT_REPOSITORY,
} from '../persistence/persistence.module';
import { SettingsService } from '../settings/settings.service';
import { ThreadsService } from '../threads/threads.service';

import { encodeCursor, FEEDBACK_MAX_ITEMS, type FeedbackCursor } from './feedback.dto';
import { feedbackDisabled, feedbackInvalid, feedbackNotFound } from './feedback.errors';
import { feedbackSnapshots, type FeedbackSnapshot, parseSnapshot } from './feedback.snapshot';

const DAY_MS = 24 * 60 * 60 * 1000;

/** What the admin list reads of a row; `day` counts from 1970. */
type ListedRow = Pick<MessageFeedbackEntity, 'id' | 'rating' | 'reason' | 'snapshot'> & {
  day: number;
};

@Injectable()
export class FeedbackService implements OnModuleInit {
  constructor(
    private readonly settings: SettingsService,
    private readonly threads: ThreadsService,
    @Inject(FEEDBACK_REPOSITORY) private readonly rows: Repository<MessageFeedbackEntity>,
    @Inject(MESSAGE_REPOSITORY) private readonly messages: Repository<MessageEntity>,
    @Inject(PROJECT_REPOSITORY) private readonly projects: Repository<ProjectEntity>,
  ) {}

  /** Ties the ratings to the life of their chats, whether feedback is on or off. */
  async onModuleInit(): Promise<void> {
    this.threads.onRemoval({
      remove: (_userId, threadId, next) => this.removeWithThread(threadId, next),
      afterPrune: () => this.detachGone(),
    });
    this.threads.onDetail((thread, rows, messages) => this.decorate(thread, rows, messages));
    await this.detachGone();
  }

  /** 404 `feedback_disabled` while feedback is off. */
  assertEnabled(): void {
    if (!this.settings.effective().feedback.enabled) throw feedbackDisabled();
  }

  /* ---- the user's own rating -------------------------------------------------------------- */

  /** Stores the caller's rating of the answer `messageId`, in place of an earlier one. */
  async rate(
    userId: string,
    threadId: string,
    messageId: string,
    input: MessageFeedbackRequest,
  ): Promise<MessageFeedback> {
    const rows = await this.ownAnswer(userId, threadId, messageId);
    const snapshots = feedbackSnapshots(rows, await this.filesSince(threadId));
    const snapshot = snapshots.get(messageId) ?? null;
    if (input.shared && snapshot === null) {
      throw feedbackInvalid('shared', 'This answer is private and cannot be shared.');
    }
    const now = Date.now();
    // One statement, and only while the answer is still there: a chat that is deleted at this
    // moment must not leave a rating behind.
    await this.rows.query(
      `INSERT INTO "message_feedback" ("id", "message_id", "thread_id", "user_id", "rating",
         "reason", "shared", "snapshot", "created_at", "updated_at")
       SELECT ?, "id", "thread_id", ?, ?, ?, ?, ?, ?, ? FROM "messages" WHERE "id" = ?
       ON CONFLICT ("message_id") DO UPDATE SET "rating" = excluded."rating",
         "reason" = excluded."reason", "shared" = excluded."shared",
         "snapshot" = excluded."snapshot", "updated_at" = excluded."updated_at"`,
      [
        randomUUID(),
        userId,
        input.rating,
        input.reason ?? '',
        input.shared ? 1 : 0,
        input.shared ? JSON.stringify(snapshot) : '',
        now,
        now,
        messageId,
      ],
    );
    const stored = await this.rows.findOne({ where: { messageId } });
    if (!stored) throw feedbackNotFound();
    return toMessageFeedback(stored, snapshot);
  }

  /** Deletes the caller's rating of the answer, and with it what was shared; also while off. */
  async clear(userId: string, threadId: string, messageId: string): Promise<void> {
    await this.ownAnswer(userId, threadId, messageId);
    await this.rows.delete({ messageId });
  }

  /** The messages of the caller's thread, once `messageId` is an answer among them; else 404. */
  private async ownAnswer(
    userId: string,
    threadId: string,
    messageId: string,
  ): Promise<MessageEntity[]> {
    try {
      await this.threads.getOwned(userId, threadId);
    } catch (err) {
      // The same answer as for an unknown message: nothing says that the chat exists.
      throw err instanceof NotFoundException ? feedbackNotFound() : err;
    }
    const rows = await this.messages.find({ where: { threadId }, order: { createdAt: 'ASC' } });
    if (!rows.some((row) => row.id === messageId && row.role === 'assistant')) {
      throw feedbackNotFound();
    }
    return rows;
  }

  /** Adds the owner's ratings to the messages of GET /api/threads/:id. */
  private async decorate(
    thread: ThreadEntity,
    rows: readonly MessageEntity[],
    messages: ThreadMessage[],
  ): Promise<void> {
    const enabled = this.settings.effective().feedback.enabled;
    const ratings = await this.rows.find({
      where: { threadId: thread.id, userId: thread.userId, ...(enabled ? {} : { shared: 1 }) },
    });
    if (ratings.length === 0) return;
    const snapshots = enabled
      ? feedbackSnapshots(rows, await this.filesSince(thread.id))
      : new Map<string, FeedbackSnapshot | null>();
    const byMessage = new Map(ratings.map((r) => [r.messageId, r]));
    for (const message of messages) {
      const rating = byMessage.get(message.id);
      if (!rating) continue;
      message.feedback = toMessageFeedback(rating, snapshots.get(message.id) ?? null);
    }
  }

  /** When the chat got files of its own (#413), null when it has none. Off or not, they count. */
  private async filesSince(threadId: string): Promise<number | null> {
    const project = await this.projects.findOne({ where: { threadId } });
    return project?.createdAt ?? null;
  }

  /* ---- what an administrator sees ---------------------------------------------------------- */

  /**
   * A page of the shared ratings, the newest day first; within a day by their random id, so in no
   * order that says who came first. A page ends after a rating, not after a number of them, so one
   * that is shared or withdrawn meanwhile moves no other to another page.
   */
  async list(after?: FeedbackCursor): Promise<FeedbackListResponse> {
    const day = `"created_at" / ${DAY_MS}`;
    const rows: ListedRow[] = await this.rows.query(
      `SELECT "id", "rating", "reason", "snapshot", ${day} AS "day" FROM "message_feedback"
        WHERE "shared" = 1 ${after ? `AND (${day} < ? OR (${day} = ? AND "id" > ?))` : ''}
        ORDER BY "day" DESC, "id" LIMIT ?`,
      [...(after ? [after.day, after.day, after.id] : []), FEEDBACK_MAX_ITEMS + 1],
    );
    const page = rows.slice(0, FEEDBACK_MAX_ITEMS);
    const last = page.at(-1);
    return {
      items: page.map(toItem).filter((item) => item !== null),
      nextCursor: last && rows.length > page.length ? encodeCursor(last) : null,
    };
  }

  /** Takes the entry `id` out of the list for good. The user keeps the rating, no longer shared. */
  async withdraw(id: string): Promise<void> {
    // A pruned chat's entry belongs to nobody any more: nothing to keep.
    await this.rows.delete({ id, shared: 1, userId: '' });
    await this.rows.update({ id, shared: 1 }, { shared: 0, snapshot: '' });
  }

  /** The chosen shared ratings as a question set of tools/eval_citations.py. */
  async export(request: FeedbackExportRequest): Promise<FeedbackExport> {
    const rows = await this.rows.find({
      where: { id: In(request.items.map((item) => item.id)), shared: 1 },
    });
    const byId = new Map(rows.map((row) => [row.id, parseSnapshot(row.snapshot)]));
    const questions = request.items.map((item, i): EvalQuestion => {
      const snapshot = byId.get(item.id);
      if (!snapshot) {
        throw feedbackInvalid(`items[${i}].id`, 'This rating is not shared (any more).');
      }
      return {
        id: item.id,
        question: snapshot.question,
        ...(item.expected ? { expected: item.expected } : {}),
        ...(item.expect ? { expect: item.expect } : {}),
        // Only what the user picked: the cited sources would narrow the search to its outcome.
        ...(snapshot.picks.length > 0 ? { sources: snapshot.picks } : {}),
      };
    });
    return { questions };
  }

  /* ---- the life of a chat ------------------------------------------------------------------ */

  /** The ratings go before the chat; they come back when the chat could not be deleted. */
  private async removeWithThread(threadId: string, next: () => Promise<void>): Promise<void> {
    const kept = await this.rows.find({ where: { threadId } });
    await this.rows.delete({ threadId });
    try {
      await next();
    } catch (err) {
      await this.rows.save(kept);
      throw err;
    }
    // One stored between the two deletes.
    await this.rows.delete({ threadId });
  }

  /** Ratings whose answer is gone: a private one is deleted, a shared one loses its owner. */
  private async detachGone(): Promise<void> {
    const gone = `"message_id" IS NOT NULL AND "message_id" NOT IN (SELECT "id" FROM "messages")`;
    await this.rows.query(`DELETE FROM "message_feedback" WHERE "shared" = 0 AND ${gone}`);
    await this.rows.query(
      `UPDATE "message_feedback" SET "message_id" = NULL, "thread_id" = '', "user_id" = ''
        WHERE ${gone}`,
    );
  }
}

function toMessageFeedback(
  row: MessageFeedbackEntity,
  snapshot: FeedbackSnapshot | null,
): MessageFeedback {
  return {
    rating: row.rating,
    ...(row.reason === '' ? {} : { reason: row.reason }),
    shared: row.shared === 1,
    ...(snapshot && {
      preview: { question: snapshot.question, citedTitles: snapshot.citedTitles },
    }),
  };
}

function toItem(row: ListedRow): FeedbackItem | null {
  const snapshot: FeedbackSnapshot | null = parseSnapshot(row.snapshot);
  if (snapshot === null) return null;
  return {
    id: row.id,
    rating: row.rating,
    ...(row.reason === '' ? {} : { reason: row.reason }),
    question: snapshot.question,
    citedTitles: snapshot.citedTitles,
    sources: snapshot.sources,
    createdAt: new Date(row.day * DAY_MS).toISOString(),
  };
}
