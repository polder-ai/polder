/**
 * Files of a chat (#413, ADR 0024): `projects.thread_id` and at most one such project per
 * thread.
 *
 * Purely additive: an upgraded database keeps every project, each with `thread_id` NULL (an
 * ordinary project or an inbox). The partial unique index lets the database, not only the
 * per-user queue, keep two racing POST /api/projects/conversations/:threadId calls to one
 * project. No foreign key: deleting a thread must not take the row along before the filesystem
 * agent has deleted the files; ProjectsService does that, and its startup sweep removes rows
 * whose thread is gone. `down()` drops the index and the column; such a project then stays as
 * an ordinary project of its owner, under its stored placeholder name.
 */

import { MigrationInterface, QueryRunner } from 'typeorm';

export class ProjectConversation0000151700000000000 implements MigrationInterface {
  name = 'ProjectConversation0000151700000000000';

  async up(queryRunner: QueryRunner): Promise<void> {
    await queryRunner.query(`ALTER TABLE "projects" ADD COLUMN "thread_id" TEXT DEFAULT NULL`);
    await queryRunner.query(
      `CREATE UNIQUE INDEX IF NOT EXISTS "uq_projects_thread" ON "projects" ("thread_id") WHERE "thread_id" IS NOT NULL`,
    );
  }

  async down(queryRunner: QueryRunner): Promise<void> {
    await queryRunner.query(`DROP INDEX IF EXISTS "uq_projects_thread"`);
    await queryRunner.query(`ALTER TABLE "projects" DROP COLUMN "thread_id"`);
  }
}
