/**
 * Drops tables that no code reads or writes.
 *
 * Older versions of migrations 000002, 000003, 000006, and 000007 created
 * these tables; today those migrations create nothing of the kind. Every
 * statement uses `IF EXISTS`, so a fresh database passes through unchanged
 * and an upgraded one ends with the same schema.
 *
 * If a table still holds rows, `up()` logs a warning with the table names and row counts (never
 * the contents) before it drops them. SQLite keeps dropped pages in the file until `VACUUM`.
 *
 * `down()` is a no-op: the tables held nothing the code depends on.
 */

import { Logger } from '@nestjs/common';
import { MigrationInterface, QueryRunner } from 'typeorm';

/** Indexes first, then tables. Exported for the spec. */
export const LEGACY_INDEXES: readonly string[] = [
  'idx_specials_audit_user_created',
  'idx_audit_pepper_versions_hash',
  'idx_specials_models_key',
  'idx_specials_model_tests_hash',
];

export const LEGACY_TABLES: readonly string[] = [
  'specials_quota',
  'specials_audit_log',
  'audit_pepper_versions',
  'access_model_settings',
  'specials_model_quota',
  'specials_models',
  'specials_model_tests',
];

const logger = new Logger('Persistence');

/** Legacy tables that exist and hold at least one row, with their row counts. */
export async function filledLegacyTables(
  queryRunner: QueryRunner,
): Promise<{ table: string; rows: number }[]> {
  const filled: { table: string; rows: number }[] = [];
  for (const table of LEGACY_TABLES) {
    const exists: unknown[] = await queryRunner.query(
      `SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?`,
      [table],
    );
    if (exists.length === 0) continue;
    const [{ n }]: { n: number }[] = await queryRunner.query(
      `SELECT COUNT(*) AS n FROM "${table}"`,
    );
    if (n > 0) filled.push({ table, rows: n });
  }
  return filled;
}

export class DropLegacyTables0000111700000000000 implements MigrationInterface {
  name = 'DropLegacyTables0000111700000000000';

  async up(queryRunner: QueryRunner): Promise<void> {
    const filled = await filledLegacyTables(queryRunner);
    if (filled.length > 0) {
      // Counts and table names only, never contents.
      logger.warn(
        `dropping unused tables that still hold rows: ${filled
          .map(({ table, rows }) => `${table} (${rows})`)
          .join(', ')}`,
      );
    }
    for (const index of LEGACY_INDEXES) {
      await queryRunner.query(`DROP INDEX IF EXISTS "${index}"`);
    }
    for (const table of LEGACY_TABLES) {
      await queryRunner.query(`DROP TABLE IF EXISTS "${table}"`);
    }
  }

  async down(): Promise<void> {
    // Nothing to undo: see the header comment.
  }
}
