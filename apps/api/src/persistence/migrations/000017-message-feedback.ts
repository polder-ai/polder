/**
 * Ratings of answers (#299, ADR 0031): the `message_feedback` table.
 *
 * No foreign key: a pruned chat takes its messages along, but a rating its user shared stays,
 * without the user, thread and message (FeedbackService).
 *
 * Questions stored before migration 000016 have no recorded options, so nothing says whether one
 * was asked of a project. `up()` marks them (`messages.ask` = `{"unrecorded":true}`, which every
 * other reader ignores): their answers can be rated, never shared. A question asked after this
 * migration without options keeps ''. `down()` drops the table and takes the mark away.
 */

import { MigrationInterface, QueryRunner } from 'typeorm';

/** The `messages.ask` value of a question whose options were never recorded. */
export const UNRECORDED_ASK = '{"unrecorded":true}';

export class MessageFeedback0000171700000000000 implements MigrationInterface {
  name = 'MessageFeedback0000171700000000000';

  async up(queryRunner: QueryRunner): Promise<void> {
    await queryRunner.query(`
      CREATE TABLE "message_feedback" (
        "id" TEXT PRIMARY KEY NOT NULL,
        "message_id" TEXT UNIQUE,
        "thread_id" TEXT NOT NULL,
        "user_id" TEXT NOT NULL,
        "rating" TEXT NOT NULL,
        "reason" TEXT NOT NULL DEFAULT '',
        "shared" INTEGER NOT NULL DEFAULT 0,
        "snapshot" TEXT NOT NULL DEFAULT '',
        "created_at" INTEGER NOT NULL,
        "updated_at" INTEGER NOT NULL
      )
    `);
    await queryRunner.query(
      `CREATE INDEX "idx_message_feedback_thread" ON "message_feedback" ("thread_id")`,
    );
    await queryRunner.query(
      `UPDATE "messages" SET "ask" = ? WHERE "role" = 'user' AND "ask" = ''`,
      [UNRECORDED_ASK],
    );
  }

  async down(queryRunner: QueryRunner): Promise<void> {
    await queryRunner.query(`UPDATE "messages" SET "ask" = '' WHERE "ask" = ?`, [UNRECORDED_ASK]);
    await queryRunner.query(`DROP INDEX "idx_message_feedback_thread"`);
    await queryRunner.query(`DROP TABLE "message_feedback"`);
  }
}
