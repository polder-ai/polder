/**
 * `access_roles.default_model`: a nullable TEXT column the role entity maps.
 *
 * `up()` adds the column only when it is missing, so up → down → up works.
 * `down()` keeps the column (SQLite needs a table rebuild for DROP COLUMN,
 * and a NULL column is harmless) and drops two tables an older version of
 * this migration created, if they are present; migration 000011 removes
 * those on upgrade.
 */

import { MigrationInterface, QueryRunner } from 'typeorm';

export class ModelCatalog0000071700000000000 implements MigrationInterface {
  name = 'ModelCatalog0000071700000000000';

  async up(queryRunner: QueryRunner): Promise<void> {
    const roleColumns: { name: string }[] = await queryRunner.query(
      `PRAGMA table_info("access_roles")`,
    );
    if (!roleColumns.some((c) => c.name === 'default_model')) {
      await queryRunner.query(`ALTER TABLE "access_roles" ADD COLUMN "default_model" TEXT`);
    }
  }

  async down(queryRunner: QueryRunner): Promise<void> {
    await queryRunner.query(`DROP INDEX IF EXISTS "idx_specials_model_tests_hash"`);
    await queryRunner.query(`DROP TABLE IF EXISTS "specials_model_tests"`);
    await queryRunner.query(`DROP INDEX IF EXISTS "idx_specials_models_key"`);
    await queryRunner.query(`DROP TABLE IF EXISTS "specials_models"`);
  }
}
