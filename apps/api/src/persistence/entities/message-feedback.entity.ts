/**
 * MessageFeedback: a user's rating of one answer (#299, ADR 0031). It is private to that user
 * until they share it. There is no free text and never answer text in it.
 *
 * `snapshot` is what an administrator may see, copied when the user shares the rating, and empty
 * while it is not shared. When the chat of a shared rating is pruned, the row loses its user,
 * thread and message: only the snapshot is left.
 */

import { Column, Entity, Index, PrimaryColumn } from 'typeorm';
import type { FeedbackRating, FeedbackReason } from '@polder-ai/shared-types';

@Entity({ name: 'message_feedback' })
@Index('idx_message_feedback_thread', ['threadId'])
export class MessageFeedbackEntity {
  /** Random, and the only id an administrator sees. */
  @PrimaryColumn({ type: 'text' })
  id!: string;

  /** The rated answer; one rating each. Null once its chat was pruned. */
  @Column({ type: 'text', name: 'message_id', nullable: true, unique: true })
  messageId!: string | null;

  /** '' once the chat was pruned. */
  @Column({ type: 'text', name: 'thread_id' })
  threadId!: string;

  /** '' once the chat was pruned. */
  @Column({ type: 'text', name: 'user_id' })
  userId!: string;

  @Column({ type: 'text' })
  rating!: FeedbackRating;

  /** '' when none. */
  @Column({ type: 'text', default: '' })
  reason!: FeedbackReason | '';

  /** 1 when the user shared the rating with the administrators, else 0. */
  @Column({ type: 'integer', default: 0 })
  shared!: number;

  /** JSON-encoded FeedbackSnapshot of a shared rating, else ''. */
  @Column({ type: 'text', default: '' })
  snapshot!: string;

  /** Epoch ms. */
  @Column({ type: 'integer', name: 'created_at' })
  createdAt!: number;

  /** Epoch ms. */
  @Column({ type: 'integer', name: 'updated_at' })
  updatedAt!: number;
}
