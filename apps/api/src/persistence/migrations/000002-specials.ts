/**
 * Reserved slot in the migration chain; `up()` creates nothing.
 *
 * The class and name stay so the chain keeps its order on every database.
 * `down()` drops the tables an older version of this migration created, if
 * they are present; migration 000011 removes them on upgrade.
 */

import { MigrationInterface, QueryRunner } from 'typeorm';

export class Specials0000021700000000000 implements MigrationInterface {
  name = 'Specials0000021700000000000';

  async up(): Promise<void> {
    // Nothing to create: see the header comment.
  }

  async down(queryRunner: QueryRunner): Promise<void> {
    await queryRunner.query(`DROP INDEX IF EXISTS "idx_specials_audit_user_created"`);
    await queryRunner.query(`DROP TABLE IF EXISTS "specials_audit_log"`);
    await queryRunner.query(`DROP TABLE IF EXISTS "specials_quota"`);
  }
}
