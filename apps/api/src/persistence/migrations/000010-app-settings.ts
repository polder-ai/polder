/**
 * Runtime settings (ADR 0011): the `app_settings` table.
 *
 * One row per overridden key (APP_SETTING_KEYS in shared-types), the value
 * JSON-encoded. Purely additive: an empty table means every setting comes
 * from polder.yaml, which is exactly the behavior before this migration.
 * `down()` drops the table, and with it every override.
 */

import { MigrationInterface, QueryRunner } from 'typeorm';

export class AppSettings0000101700000000000 implements MigrationInterface {
  name = 'AppSettings0000101700000000000';

  async up(queryRunner: QueryRunner): Promise<void> {
    await queryRunner.query(`
      CREATE TABLE IF NOT EXISTS "app_settings" (
        "key" TEXT PRIMARY KEY NOT NULL,
        "value" TEXT NOT NULL,
        "updated_at" INTEGER NOT NULL,
        "updated_by" TEXT NOT NULL
      )
    `);
  }

  async down(queryRunner: QueryRunner): Promise<void> {
    await queryRunner.query(`DROP TABLE IF EXISTS "app_settings"`);
  }
}
