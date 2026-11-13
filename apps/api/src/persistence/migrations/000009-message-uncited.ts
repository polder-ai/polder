/**
 * Uncited-answer marker on `messages`.
 *
 * Adds `uncited` so an assistant answer that fusion could not link to a
 * single source (issue #26) keeps its warning after a reload. Default 0 keeps
 * every pre-existing row valid: older answers were never marked and stay
 * unmarked.
 */

import { MigrationInterface, QueryRunner } from 'typeorm';

export class MessageUncited0000091700000000000 implements MigrationInterface {
  name = 'MessageUncited0000091700000000000';

  async up(queryRunner: QueryRunner): Promise<void> {
    await queryRunner.query(
      `ALTER TABLE "messages" ADD COLUMN "uncited" INTEGER NOT NULL DEFAULT 0`,
    );
  }

  async down(queryRunner: QueryRunner): Promise<void> {
    // SQLite < 3.35 cannot DROP COLUMN; leaving it in place is harmless
    // (NOT NULL DEFAULT 0), same approach as 000004 and 000005.
    try {
      await queryRunner.query(`ALTER TABLE "messages" DROP COLUMN "uncited"`);
    } catch {
      // Skip — column remains, harmless.
    }
  }
}
