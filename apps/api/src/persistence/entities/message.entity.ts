/**
 * Message entity — a single turn within a thread. Citations + snippets are
 * stored as serialized JSON because SQLite has no native JSON column type
 * (we read/write through the threads.service helpers).
 */

import { Column, Entity, Index, PrimaryColumn } from 'typeorm';

export type MessageRole = 'user' | 'assistant' | 'error';

@Entity({ name: 'messages' })
@Index('idx_messages_thread_created', ['threadId', 'createdAt'])
export class MessageEntity {
  @PrimaryColumn({ type: 'text' })
  id!: string;

  @Column({ type: 'text', name: 'thread_id' })
  threadId!: string;

  @Column({ type: 'text' })
  role!: MessageRole;

  @Column({ type: 'text' })
  content!: string;

  /**
   * Legacy column (migration 000001, NOT NULL). Every message is answered
   * locally, so new rows are always 'local'; rows of an upgraded database
   * may hold the value of a removed answer mode. Not part of the wire
   * contract any more.
   */
  @Column({ type: 'text' })
  mode!: string;

  /** JSON-encoded Citation[]. Empty string when none. */
  @Column({ type: 'text', default: '' })
  citations!: string;

  /** JSON-encoded Snippet[]. Empty string when none. */
  @Column({ type: 'text', default: '' })
  snippets!: string;

  /** 1 when `content` is a partial answer (generation stopped early), else 0. */
  @Column({ type: 'integer', default: 0 })
  interrupted!: number;

  /** 1 when `content` is a model answer without a valid citation (migration 000009), else 0. */
  @Column({ type: 'integer', default: 0 })
  uncited!: number;

  /**
   * JSON-encoded StoredAsk of a user message (migration 000016). Empty string when none.
   * `{"unrecorded":true}` on a question from before the options were stored (migration 000017):
   * it may have been asked of a project, so its answer is never shared (ADR 0031).
   */
  @Column({ type: 'text', default: '' })
  ask!: string;

  /** JSON-encoded QuestionFilter[] of an answer (migration 000016). Empty string when none. */
  @Column({ type: 'text', name: 'question_filters', default: '' })
  questionFilters!: string;

  @Column({ type: 'integer', name: 'created_at' })
  createdAt!: number;
}
