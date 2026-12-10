/**
 * The personal inbox (ADR 0020, #251): `projects.inbox` and at most one inbox per owner.
 *
 * Purely additive: an upgraded database keeps every project, each as an ordinary project
 * (`inbox` 0). The partial unique index lets the database, not only the per-user queue, keep
 * two racing POST /api/projects/inbox calls to one inbox. `down()` drops the index and the
 * column; an inbox then stays as an ordinary project of its owner.
 */

import { MigrationInterface, QueryRunner } from 'typeorm';

export class ProjectInbox0000141700000000000 implements MigrationInterface {
  name = 'ProjectInbox0000141700000000000';

  async up(queryRunner: QueryRunner): Promise<void> {
    await queryRunner.query(
      `ALTER TABLE "projects" ADD COLUMN "inbox" INTEGER NOT NULL DEFAULT 0 CHECK ("inbox" IN (0, 1))`,
    );
    await queryRunner.query(
      `CREATE UNIQUE INDEX IF NOT EXISTS "uq_projects_user_inbox" ON "projects" ("user_id") WHERE "inbox" = 1`,
    );
  }

  async down(queryRunner: QueryRunner): Promise<void> {
    await queryRunner.query(`DROP INDEX IF EXISTS "uq_projects_user_inbox"`);
    await queryRunner.query(`ALTER TABLE "projects" DROP COLUMN "inbox"`);
  }
}
