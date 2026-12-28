/**
 * The options of a question and the filters of its answer on `messages` (#458, #479).
 *
 *   - `ask`: JSON-encoded StoredAsk of a user message (calculation mode, project, picked
 *     sources), so a retry after a reload asks the same thing. The legacy `mode` column is not
 *     reused: it is NOT NULL and may hold the value of a removed answer mode.
 *   - `question_filters`: JSON-encoded QuestionFilter[] of an assistant message.
 *
 * Purely additive: both default to '' (none), so every row of an upgraded database stays valid.
 * `down()` drops the two columns and keeps the messages.
 */

import { MigrationInterface, QueryRunner } from 'typeorm';

export class MessageAskOptions0000161700000000000 implements MigrationInterface {
  name = 'MessageAskOptions0000161700000000000';

  async up(queryRunner: QueryRunner): Promise<void> {
    await queryRunner.query(`ALTER TABLE "messages" ADD COLUMN "ask" TEXT NOT NULL DEFAULT ''`);
    await queryRunner.query(
      `ALTER TABLE "messages" ADD COLUMN "question_filters" TEXT NOT NULL DEFAULT ''`,
    );
  }

  async down(queryRunner: QueryRunner): Promise<void> {
    await queryRunner.query(`ALTER TABLE "messages" DROP COLUMN "question_filters"`);
    await queryRunner.query(`ALTER TABLE "messages" DROP COLUMN "ask"`);
  }
}
