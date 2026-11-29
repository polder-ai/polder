/**
 * Reserved slot in the migration chain; `up()` creates nothing.
 *
 * The class and name stay so the chain keeps its order on every database.
 * `down()` drops the table an older version of this migration created, if it
 * is present; migration 000011 removes it on upgrade.
 */

import { MigrationInterface, QueryRunner } from 'typeorm';

export class PepperVersioning0000031700000000000 implements MigrationInterface {
  name = 'PepperVersioning0000031700000000000';

  async up(): Promise<void> {
    // Nothing to create: see the header comment.
  }

  async down(queryRunner: QueryRunner): Promise<void> {
    await queryRunner.query(`DROP INDEX IF EXISTS "idx_audit_pepper_versions_hash"`);
    await queryRunner.query(`DROP TABLE IF EXISTS "audit_pepper_versions"`);
  }
}
