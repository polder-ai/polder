/**
 * Migration 000011 (drop legacy tables): a fresh database never has the tables, an upgraded
 * database that still has them loses them but keeps every other row, and both end with the
 * same schema. `down()` changes nothing.
 */

import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { Logger } from '@nestjs/common';
import { DataSource, MigrationInterface } from 'typeorm';

import { MIGRATIONS } from '../data-source-options';

import { AppSettings0000101700000000000 } from './000010-app-settings';
import {
  DropLegacyTables0000111700000000000,
  LEGACY_INDEXES,
  LEGACY_TABLES,
} from './000011-drop-legacy-tables';

type MigrationClass = new () => MigrationInterface;

const ALL = [...MIGRATIONS] as unknown as MigrationClass[];
const BEFORE = ALL.slice(0, ALL.indexOf(DropLegacyTables0000111700000000000));
/** The chain up to and including 000011, so later migrations do not change what is tested. */
const THROUGH = ALL.slice(0, ALL.indexOf(DropLegacyTables0000111700000000000) + 1);

/**
 * The legacy tables as older versions of migrations 000002, 000003, 000004, 000006, and 000007
 * created them, so a test database matches one that ran those versions.
 */
const LEGACY_DDL = [
  `CREATE TABLE "specials_quota" (
     "user_id" TEXT PRIMARY KEY NOT NULL,
     "period_start_at" INTEGER NOT NULL,
     "total_used" INTEGER NOT NULL DEFAULT 0,
     "anthropic_used" INTEGER NOT NULL DEFAULT 0,
     "openai_used" INTEGER NOT NULL DEFAULT 0,
     "google_used" INTEGER NOT NULL DEFAULT 0
   )`,
  `CREATE TABLE "specials_audit_log" (
     "id" TEXT PRIMARY KEY NOT NULL,
     "user_id" TEXT NOT NULL,
     "created_at" INTEGER NOT NULL,
     "provider" TEXT NOT NULL,
     "model" TEXT NOT NULL,
     "prompt_hash" TEXT NOT NULL,
     "answer_hash" TEXT NOT NULL DEFAULT '',
     "request_id" TEXT NOT NULL DEFAULT '',
     "cancelled" INTEGER NOT NULL DEFAULT 0,
     "error_message" TEXT NOT NULL DEFAULT ''
   )`,
  `CREATE INDEX "idx_specials_audit_user_created" ON "specials_audit_log" ("user_id", "created_at")`,
  `CREATE TABLE "audit_pepper_versions" (
     "id" INTEGER PRIMARY KEY AUTOINCREMENT,
     "pepper_hash" TEXT NOT NULL,
     "created_at" INTEGER NOT NULL
   )`,
  `CREATE UNIQUE INDEX "idx_audit_pepper_versions_hash" ON "audit_pepper_versions" ("pepper_hash")`,
  `ALTER TABLE "specials_audit_log" ADD COLUMN "pepper_version_id" INTEGER NULL`,
  `ALTER TABLE "specials_audit_log" ADD COLUMN "blocked_by_filter" INTEGER NOT NULL DEFAULT 0`,
  `CREATE TABLE "access_model_settings" (
     "provider" TEXT NOT NULL,
     "model_id" TEXT NOT NULL,
     "enabled" INTEGER NOT NULL DEFAULT 1,
     "updated_at" INTEGER NOT NULL,
     "updated_by" TEXT NOT NULL,
     PRIMARY KEY ("provider", "model_id")
   )`,
  `CREATE TABLE "specials_model_quota" (
     "user_id" TEXT NOT NULL,
     "provider" TEXT NOT NULL,
     "model_id" TEXT NOT NULL,
     "period_start_at" INTEGER NOT NULL,
     "used" INTEGER NOT NULL DEFAULT 0,
     PRIMARY KEY ("user_id", "provider", "model_id")
   )`,
  `CREATE TABLE "specials_models" (
     "id" TEXT PRIMARY KEY NOT NULL,
     "provider" TEXT NOT NULL,
     "model_id" TEXT NOT NULL,
     "label" TEXT NOT NULL,
     "thinking_mode" TEXT NOT NULL,
     "thinking_budget_tokens" INTEGER,
     "effort" TEXT,
     "max_tokens" INTEGER NOT NULL,
     "enabled" INTEGER NOT NULL DEFAULT 0,
     "status" TEXT NOT NULL DEFAULT 'active',
     "sort_order" INTEGER NOT NULL,
     "replaced_by" TEXT,
     "verified_at" INTEGER,
     "verified_hash" TEXT,
     "verified_via" TEXT,
     "version" INTEGER NOT NULL DEFAULT 1,
     "created_at" INTEGER NOT NULL,
     "updated_at" INTEGER NOT NULL,
     "updated_by" TEXT NOT NULL
   )`,
  `CREATE UNIQUE INDEX "idx_specials_models_key" ON "specials_models" ("provider", "model_id")`,
  `CREATE TABLE "specials_model_tests" (
     "id" TEXT PRIMARY KEY NOT NULL,
     "params_hash" TEXT NOT NULL,
     "provider" TEXT NOT NULL,
     "model_id" TEXT NOT NULL,
     "result" TEXT NOT NULL,
     "latency_ms" INTEGER NOT NULL,
     "created_at" INTEGER NOT NULL,
     "actor_sub" TEXT NOT NULL
   )`,
  `CREATE INDEX "idx_specials_model_tests_hash" ON "specials_model_tests" ("params_hash", "created_at")`,
];

function source(file: string, migrations: MigrationClass[]): DataSource {
  return new DataSource({
    type: 'better-sqlite3',
    database: file,
    entities: [],
    migrations,
    synchronize: false,
    logging: false,
  });
}

async function names(ds: DataSource, type: 'table' | 'index'): Promise<string[]> {
  const rows: { name: string }[] = await ds.query(
    `SELECT "name" FROM "sqlite_master" WHERE "type" = ? AND "name" NOT LIKE 'sqlite_%' ORDER BY "name"`,
    [type],
  );
  return rows.map((r) => r.name);
}

/** Every table and index with its DDL, so two databases compare as a whole. */
async function schema(ds: DataSource): Promise<unknown[]> {
  return ds.query(
    `SELECT "type", "name", "tbl_name", "sql" FROM "sqlite_master"
      WHERE "name" NOT LIKE 'sqlite_%' ORDER BY "type", "name"`,
  );
}

describe('migration 000011 drop-legacy-tables', () => {
  let dir: string;

  beforeEach(() => {
    dir = mkdtempSync(join(tmpdir(), 'polder-m11-'));
  });
  afterEach(() => {
    rmSync(dir, { recursive: true, force: true });
  });

  /** A database that ran the whole chain from scratch. */
  async function fresh(): Promise<DataSource> {
    const ds = source(join(dir, 'fresh.db'), THROUGH);
    await ds.initialize();
    await ds.runMigrations({ transaction: 'each' });
    return ds;
  }

  /**
   * A database that ran 000001…000010 and still has the legacy tables with rows in them, plus
   * one row in each live table; closed, so the caller reopens it with the full chain.
   */
  async function withLegacyTables(file: string): Promise<void> {
    const ds = source(file, BEFORE);
    await ds.initialize();
    try {
      await ds.runMigrations({ transaction: 'each' });
      for (const statement of LEGACY_DDL) await ds.query(statement);

      await ds.query(
        `INSERT INTO "users" ("id", "created_at", "last_seen_at") VALUES ('u1', 1, 2)`,
      );
      await ds.query(
        `INSERT INTO "threads" ("id", "user_id", "title", "created_at", "updated_at")
         VALUES ('t1', 'u1', 'Title', 1, 2)`,
      );
      await ds.query(
        `INSERT INTO "messages" ("id", "thread_id", "role", "content", "mode", "created_at")
         VALUES ('m1', 't1', 'user', 'question', 'local', 3)`,
      );
      await ds.query(
        `INSERT INTO "access_roles"
           ("id", "kind", "label", "sources", "features", "models", "created_at", "updated_at", "updated_by")
         VALUES ('r1', 'default', 'Standard', '[]', '{}', '[]', 1, 1, 'system')`,
      );
      await ds.query(
        `INSERT INTO "app_settings" ("key", "value", "updated_at", "updated_by")
         VALUES ('language', '"en"', 5, 'u1')`,
      );

      await ds.query(
        `INSERT INTO "specials_quota" ("user_id", "period_start_at", "total_used") VALUES ('u1', 1, 3)`,
      );
      await ds.query(
        `INSERT INTO "specials_audit_log" ("id", "user_id", "created_at", "provider", "model", "prompt_hash")
         VALUES ('s1', 'u1', 1, 'p', 'm', 'h')`,
      );
      await ds.query(
        `INSERT INTO "audit_pepper_versions" ("pepper_hash", "created_at") VALUES ('h', 1)`,
      );
      await ds.query(
        `INSERT INTO "specials_model_quota" ("user_id", "provider", "model_id", "period_start_at")
         VALUES ('u1', 'p', 'm', 1)`,
      );
      expect(await names(ds, 'table')).toEqual(expect.arrayContaining([...LEGACY_TABLES]));
      expect(await names(ds, 'index')).toEqual(expect.arrayContaining([...LEGACY_INDEXES]));
    } finally {
      await ds.destroy();
    }
  }

  it('is in the chain the app runs and follows 000010', () => {
    expect(THROUGH[THROUGH.length - 1]).toBe(DropLegacyTables0000111700000000000);
    expect(BEFORE[BEFORE.length - 1]).toBe(AppSettings0000101700000000000);
  });

  it('a fresh database never gets a legacy table or index', async () => {
    const ds = await fresh();
    try {
      const tables = await names(ds, 'table');
      const indexes = await names(ds, 'index');
      for (const t of LEGACY_TABLES) expect(tables).not.toContain(t);
      for (const i of LEGACY_INDEXES) expect(indexes).not.toContain(i);
      expect(await ds.runMigrations({ transaction: 'each' })).toEqual([]);
    } finally {
      await ds.destroy();
    }
  });

  it('an upgraded database loses the legacy tables, keeps its rows, and matches a fresh one', async () => {
    const file = join(dir, 'upgraded.db');
    await withLegacyTables(file);

    const upgraded = source(file, THROUGH);
    await upgraded.initialize();
    const clean = await fresh();
    try {
      const applied = await upgraded.runMigrations({ transaction: 'each' });
      expect(applied.map((m) => m.name)).toEqual(['DropLegacyTables0000111700000000000']);

      const tables = await names(upgraded, 'table');
      const indexes = await names(upgraded, 'index');
      for (const t of LEGACY_TABLES) expect(tables).not.toContain(t);
      for (const i of LEGACY_INDEXES) expect(indexes).not.toContain(i);

      expect(await upgraded.query(`SELECT "id" FROM "users"`)).toEqual([{ id: 'u1' }]);
      expect(await upgraded.query(`SELECT "id", "title" FROM "threads"`)).toEqual([
        { id: 't1', title: 'Title' },
      ]);
      expect(await upgraded.query(`SELECT "id", "content" FROM "messages"`)).toEqual([
        { id: 'm1', content: 'question' },
      ]);
      expect(await upgraded.query(`SELECT "id", "label" FROM "access_roles"`)).toEqual([
        { id: 'r1', label: 'Standard' },
      ]);
      expect(await upgraded.query(`SELECT "key" FROM "app_settings"`)).toEqual([
        { key: 'language' },
      ]);

      expect(await schema(upgraded)).toEqual(await schema(clean));
      expect(await upgraded.runMigrations({ transaction: 'each' })).toEqual([]);
    } finally {
      await upgraded.destroy();
      await clean.destroy();
    }
  });

  it('warns with table names and row counts, never contents, before dropping filled tables', async () => {
    const file = join(dir, 'filled.db');
    await withLegacyTables(file);
    const warn = jest.spyOn(Logger.prototype, 'warn').mockImplementation(() => undefined);
    const ds = source(file, THROUGH);
    await ds.initialize();
    try {
      await ds.runMigrations({ transaction: 'each' });
      expect(warn).toHaveBeenCalledTimes(1);
      const message = String(warn.mock.calls[0][0]);
      expect(message).toContain('specials_quota (1)');
      expect(message).toContain('specials_audit_log (1)');
      expect(message).not.toContain('u1');
    } finally {
      warn.mockRestore();
      await ds.destroy();
    }
  });

  it('logs nothing when the legacy tables are absent', async () => {
    const warn = jest.spyOn(Logger.prototype, 'warn').mockImplementation(() => undefined);
    const ds = await fresh();
    try {
      expect(warn).not.toHaveBeenCalled();
    } finally {
      warn.mockRestore();
      await ds.destroy();
    }
  });

  it('down() changes nothing, and up() again is harmless', async () => {
    const ds = await fresh();
    try {
      const before = await schema(ds);
      await ds.undoLastMigration({ transaction: 'each' });
      const executed: { name: string }[] = await ds.query(`SELECT "name" FROM "migrations"`);
      expect(executed.map((m) => m.name)).not.toContain('DropLegacyTables0000111700000000000');
      expect(await schema(ds)).toEqual(before);

      const applied = await ds.runMigrations({ transaction: 'each' });
      expect(applied.map((m) => m.name)).toEqual(['DropLegacyTables0000111700000000000']);
      expect(await schema(ds)).toEqual(before);
    } finally {
      await ds.destroy();
    }
  });
});
