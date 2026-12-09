/**
 * Uploads into the shared documents folder (ADR 0020, #251): the `uploads` table.
 *
 * Purely additive: an upgraded database keeps every row and gains one empty table. `down()`
 * drops it; the files the agent wrote stay in the documents folder, where they are ordinary
 * files of the shared index.
 */

import { MigrationInterface, QueryRunner } from 'typeorm';

export class Uploads0000131700000000000 implements MigrationInterface {
  name = 'Uploads0000131700000000000';

  async up(queryRunner: QueryRunner): Promise<void> {
    await queryRunner.query(`
      CREATE TABLE IF NOT EXISTS "uploads" (
        "id" TEXT PRIMARY KEY NOT NULL,
        "user_id" TEXT NOT NULL,
        "display_name" TEXT NOT NULL,
        "stored_name" TEXT NOT NULL,
        "extension" TEXT NOT NULL,
        "size" INTEGER NOT NULL,
        "sha256" TEXT NOT NULL,
        "created_at" INTEGER NOT NULL
      )
    `);
    await queryRunner.query(
      `CREATE INDEX IF NOT EXISTS "idx_uploads_user_created" ON "uploads" ("user_id", "created_at")`,
    );
  }

  async down(queryRunner: QueryRunner): Promise<void> {
    await queryRunner.query(`DROP INDEX IF EXISTS "idx_uploads_user_created"`);
    await queryRunner.query(`DROP TABLE IF EXISTS "uploads"`);
  }
}
