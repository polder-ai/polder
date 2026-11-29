/**
 * Migration 000007 (access_roles.default_model): up/down on an empty database,
 * an upgrade of a database that already ran 000001…000006 without data loss,
 * and parity with the entity-synchronized schema the other specs use.
 */

import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { DataSource, MigrationInterface } from 'typeorm';

import { createInMemoryDataSource } from '../test-utils';

import { Initial0000011700000000000 } from './000001-initial';
import { Specials0000021700000000000 } from './000002-specials';
import { PepperVersioning0000031700000000000 } from './000003-pepper-versioning';
import { ContentFilterBlocks0000041700000000000 } from './000004-content-filter-blocks';
import { MessageInterrupted0000051700000000000 } from './000005-message-interrupted';
import { AccessControl0000061700000000000 } from './000006-access-control';
import { ModelCatalog0000071700000000000 } from './000007-model-catalog';

type MigrationClass = new () => MigrationInterface;

const BEFORE_CATALOG: MigrationClass[] = [
  Initial0000011700000000000,
  Specials0000021700000000000,
  PepperVersioning0000031700000000000,
  ContentFilterBlocks0000041700000000000,
  MessageInterrupted0000051700000000000,
  AccessControl0000061700000000000,
];
const ALL: MigrationClass[] = [...BEFORE_CATALOG, ModelCatalog0000071700000000000];

function migrationSource(database: string, migrations: MigrationClass[]): DataSource {
  return new DataSource({
    type: 'better-sqlite3',
    database,
    entities: [],
    migrations,
    synchronize: false,
    logging: false,
  });
}

async function names(ds: DataSource, type: 'table' | 'index'): Promise<string[]> {
  const rows: { name: string }[] = await ds.query(
    `SELECT name FROM sqlite_master WHERE type = ? AND name NOT LIKE 'sqlite_%' ORDER BY name`,
    [type],
  );
  return rows.map((r) => r.name);
}

async function columns(ds: DataSource, table: string): Promise<string[]> {
  const rows: { name: string }[] = await ds.query(`PRAGMA table_info("${table}")`);
  return rows.map((r) => r.name).sort();
}

describe('migration 000007 model-catalog', () => {
  describe('on an empty in-memory database', () => {
    let ds: DataSource;

    beforeEach(async () => {
      ds = migrationSource(':memory:', ALL);
      await ds.initialize();
      await ds.runMigrations({ transaction: 'each' });
    });
    afterEach(async () => {
      await ds.destroy();
    });

    it('adds access_roles.default_model and creates no table or index', async () => {
      expect(await columns(ds, 'access_roles')).toContain('default_model');

      const before = migrationSource(':memory:', BEFORE_CATALOG);
      await before.initialize();
      try {
        await before.runMigrations({ transaction: 'each' });
        expect(await names(ds, 'table')).toEqual(await names(before, 'table'));
        expect(await names(ds, 'index')).toEqual(await names(before, 'index'));
      } finally {
        await before.destroy();
      }
    });

    it('down() keeps the column; up() again is repeatable', async () => {
      const tablesBefore = await names(ds, 'table');
      await ds.undoLastMigration({ transaction: 'each' });

      expect(await names(ds, 'table')).toEqual(tablesBefore);
      // SQLite DROP COLUMN needs a table rebuild; the NULL column stays.
      expect(await columns(ds, 'access_roles')).toContain('default_model');

      const applied = await ds.runMigrations({ transaction: 'each' });
      expect(applied.map((m) => m.name)).toEqual(['ModelCatalog0000071700000000000']);
      const roleColumns = await columns(ds, 'access_roles');
      expect(roleColumns.filter((c) => c === 'default_model')).toHaveLength(1);
    });
  });

  describe('on a database that already ran 000001…000006', () => {
    let dir: string;

    beforeAll(() => {
      dir = mkdtempSync(join(tmpdir(), 'polder-migration-'));
    });
    afterAll(() => {
      rmSync(dir, { recursive: true, force: true });
    });

    it('applies only 000007 and keeps every existing row', async () => {
      const file = join(dir, 'threads.db');

      const old = migrationSource(file, BEFORE_CATALOG);
      await old.initialize();
      await old.runMigrations({ transaction: 'each' });
      await old.query(
        `INSERT INTO "users" ("id", "created_at", "last_seen_at") VALUES ('u1', 1, 2)`,
      );
      await old.query(
        `INSERT INTO "access_roles"
           ("id", "kind", "label", "sources", "features", "models", "created_at", "updated_at", "updated_by")
         VALUES ('r1', 'default', 'Standard', '[]', '{}', '[{"provider":"anthropic","modelId":"claude-sonnet-5-5","limit":5}]', 1, 1, 'system')`,
      );
      await old.destroy();

      const upgraded = migrationSource(file, ALL);
      await upgraded.initialize();
      try {
        const applied = await upgraded.runMigrations({ transaction: 'each' });
        expect(applied.map((m) => m.name)).toEqual(['ModelCatalog0000071700000000000']);

        expect(
          await upgraded.query(
            `SELECT "id", "label", "models", "default_model" FROM "access_roles"`,
          ),
        ).toEqual([
          {
            id: 'r1',
            label: 'Standard',
            models: '[{"provider":"anthropic","modelId":"claude-sonnet-5-5","limit":5}]',
            default_model: null,
          },
        ]);
        expect(await upgraded.query(`SELECT "id" FROM "users"`)).toEqual([{ id: 'u1' }]);

        expect(await upgraded.runMigrations({ transaction: 'each' })).toEqual([]);
      } finally {
        await upgraded.destroy();
      }
    });
  });

  describe('parity with the entity-synchronized test schema', () => {
    let migrated: DataSource;
    let synced: DataSource;

    beforeAll(async () => {
      migrated = migrationSource(':memory:', ALL);
      await migrated.initialize();
      await migrated.runMigrations({ transaction: 'each' });
      synced = await createInMemoryDataSource();
    });
    afterAll(async () => {
      await migrated.destroy();
      await synced.destroy();
    });

    it('access_roles has the same columns', async () => {
      expect(await columns(synced, 'access_roles')).toEqual(
        await columns(migrated, 'access_roles'),
      );
    });
  });
});
