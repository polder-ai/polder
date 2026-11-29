/**
 * Roles and permissions.
 *
 *   - access_roles: one row per role. The partial unique indexes allow
 *     exactly one `admin` and one `default` row, and one custom role per
 *     group name (case-insensitive via group_name_norm).
 *   - access_audit_log: append-only trail of every policy change, written in
 *     the same transaction as the change.
 *
 * Purely additive: the seed rows are written by AccessSeedService at boot,
 * not here, because they depend on the platform config. `down()` drops
 * everything again, so export the policy first. It also drops two tables an
 * older version of this migration created, if they are present; migration
 * 000011 removes those on upgrade.
 */

import { MigrationInterface, QueryRunner } from 'typeorm';

export class AccessControl0000061700000000000 implements MigrationInterface {
  name = 'AccessControl0000061700000000000';

  async up(queryRunner: QueryRunner): Promise<void> {
    await queryRunner.query(`
      CREATE TABLE IF NOT EXISTS "access_roles" (
        "id" TEXT PRIMARY KEY NOT NULL,
        "kind" TEXT NOT NULL,
        "group_name" TEXT,
        "group_name_norm" TEXT,
        "label" TEXT NOT NULL,
        "description" TEXT NOT NULL DEFAULT '',
        "enabled" INTEGER NOT NULL DEFAULT 1,
        "sources" TEXT NOT NULL,
        "features" TEXT NOT NULL,
        "models" TEXT NOT NULL,
        "version" INTEGER NOT NULL DEFAULT 1,
        "created_at" INTEGER NOT NULL,
        "updated_at" INTEGER NOT NULL,
        "updated_by" TEXT NOT NULL
      )
    `);
    await queryRunner.query(
      `CREATE UNIQUE INDEX IF NOT EXISTS "idx_access_roles_group" ON "access_roles" ("group_name_norm") WHERE "group_name_norm" IS NOT NULL`,
    );
    await queryRunner.query(
      `CREATE UNIQUE INDEX IF NOT EXISTS "idx_access_roles_system" ON "access_roles" ("kind") WHERE "kind" IN ('admin', 'default')`,
    );

    await queryRunner.query(`
      CREATE TABLE IF NOT EXISTS "access_audit_log" (
        "id" TEXT PRIMARY KEY NOT NULL,
        "created_at" INTEGER NOT NULL,
        "actor_sub" TEXT NOT NULL,
        "actor_name" TEXT NOT NULL DEFAULT '',
        "action" TEXT NOT NULL,
        "target_type" TEXT NOT NULL,
        "target_id" TEXT NOT NULL DEFAULT '',
        "target_label" TEXT NOT NULL DEFAULT '',
        "before_json" TEXT NOT NULL DEFAULT '',
        "after_json" TEXT NOT NULL DEFAULT '',
        "request_id" TEXT NOT NULL DEFAULT ''
      )
    `);
    await queryRunner.query(
      `CREATE INDEX IF NOT EXISTS "idx_access_audit_created" ON "access_audit_log" ("created_at")`,
    );
    await queryRunner.query(
      `CREATE INDEX IF NOT EXISTS "idx_access_audit_target" ON "access_audit_log" ("target_id", "created_at")`,
    );
  }

  async down(queryRunner: QueryRunner): Promise<void> {
    await queryRunner.query(`DROP TABLE IF EXISTS "specials_model_quota"`);
    await queryRunner.query(`DROP INDEX IF EXISTS "idx_access_audit_target"`);
    await queryRunner.query(`DROP INDEX IF EXISTS "idx_access_audit_created"`);
    await queryRunner.query(`DROP TABLE IF EXISTS "access_audit_log"`);
    await queryRunner.query(`DROP TABLE IF EXISTS "access_model_settings"`);
    await queryRunner.query(`DROP INDEX IF EXISTS "idx_access_roles_system"`);
    await queryRunner.query(`DROP INDEX IF EXISTS "idx_access_roles_group"`);
    await queryRunner.query(`DROP TABLE IF EXISTS "access_roles"`);
  }
}
