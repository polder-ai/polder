/**
 * Projects (ADR 0017): the `projects` and `project_documents` tables.
 *
 * Purely additive: an upgraded database keeps every row and gains two empty tables. A
 * document row goes with its project (`ON DELETE CASCADE`). `down()` drops both tables, and
 * with them the gateway's names of every project; the agent's files stay (the gateway's
 * startup cleanup removes projects without a row).
 */

import { MigrationInterface, QueryRunner } from 'typeorm';

export class Projects0000121700000000000 implements MigrationInterface {
  name = 'Projects0000121700000000000';

  async up(queryRunner: QueryRunner): Promise<void> {
    await queryRunner.query(`
      CREATE TABLE IF NOT EXISTS "projects" (
        "id" TEXT PRIMARY KEY NOT NULL,
        "user_id" TEXT NOT NULL,
        "name" TEXT NOT NULL,
        "created_at" INTEGER NOT NULL,
        "updated_at" INTEGER NOT NULL
      )
    `);
    await queryRunner.query(
      `CREATE INDEX IF NOT EXISTS "idx_projects_user_updated" ON "projects" ("user_id", "updated_at")`,
    );
    await queryRunner.query(`
      CREATE TABLE IF NOT EXISTS "project_documents" (
        "id" TEXT PRIMARY KEY NOT NULL,
        "project_id" TEXT NOT NULL,
        "display_name" TEXT NOT NULL,
        "extension" TEXT NOT NULL,
        "size" INTEGER NOT NULL,
        "sha256" TEXT NOT NULL,
        "created_at" INTEGER NOT NULL,
        FOREIGN KEY ("project_id") REFERENCES "projects"("id") ON DELETE CASCADE
      )
    `);
    await queryRunner.query(
      `CREATE INDEX IF NOT EXISTS "idx_project_documents_project_created" ON "project_documents" ("project_id", "created_at")`,
    );
  }

  async down(queryRunner: QueryRunner): Promise<void> {
    await queryRunner.query(`DROP INDEX IF EXISTS "idx_project_documents_project_created"`);
    await queryRunner.query(`DROP TABLE IF EXISTS "project_documents"`);
    await queryRunner.query(`DROP INDEX IF EXISTS "idx_projects_user_updated"`);
    await queryRunner.query(`DROP TABLE IF EXISTS "projects"`);
  }
}
