/**
 * Migration 000006 (roles and permissions): up/down on an empty database, an
 * upgrade of a database that already ran 000001…000005 without data loss, the
 * partial unique indexes, and parity with the entity-synchronized schema the
 * other specs use.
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

const BEFORE_ACCESS: MigrationClass[] = [
  Initial0000011700000000000,
  Specials0000021700000000000,
  PepperVersioning0000031700000000000,
  ContentFilterBlocks0000041700000000000,
  MessageInterrupted0000051700000000000,
];
const ALL: MigrationClass[] = [...BEFORE_ACCESS, AccessControl0000061700000000000];

const ACCESS_TABLES = ['access_audit_log', 'access_roles'];
const ACCESS_INDEXES = [
  'idx_access_audit_created',
  'idx_access_audit_target',
  'idx_access_roles_group',
  'idx_access_roles_system',
];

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

async function indexSql(ds: DataSource, index: string): Promise<string> {
  const rows: { sql: string }[] = await ds.query(
    `SELECT sql FROM sqlite_master WHERE type = 'index' AND name = ?`,
    [index],
  );
  return rows[0]?.sql ?? '';
}

let roleSeq = 0;
function insertRole(
  ds: DataSource,
  kind: 'admin' | 'default' | 'custom',
  groupName: string | null = null,
): Promise<unknown> {
  roleSeq += 1;
  return ds.query(
    `INSERT INTO "access_roles"
       ("id", "kind", "group_name", "group_name_norm", "label", "sources", "features", "models",
        "created_at", "updated_at", "updated_by")
     VALUES (?, ?, ?, ?, ?, '[]', '{}', '[]', 1, 1, 'system')`,
    [`r${roleSeq}`, kind, groupName, groupName?.toLowerCase() ?? null, `Role ${roleSeq}`],
  );
}

describe('migration 000006 access-control', () => {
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

    it('creates the two tables and their indexes, and nothing else', async () => {
      const tables = await names(ds, 'table');
      for (const t of ACCESS_TABLES) expect(tables).toContain(t);
      const indexes = await names(ds, 'index');
      for (const i of ACCESS_INDEXES) expect(indexes).toContain(i);
      expect(tables).not.toContain('access_model_settings');
      expect(tables).not.toContain('specials_model_quota');
    });

    it('down() drops exactly what up() created', async () => {
      const tablesBefore = await names(ds, 'table');
      await ds.undoLastMigration({ transaction: 'each' });

      const tables = await names(ds, 'table');
      for (const t of ACCESS_TABLES) expect(tables).not.toContain(t);
      expect(tables).toEqual(tablesBefore.filter((t) => !ACCESS_TABLES.includes(t)));
      const indexes = await names(ds, 'index');
      for (const i of ACCESS_INDEXES) expect(indexes).not.toContain(i);

      // Up again after down: the migration is repeatable.
      const applied = await ds.runMigrations({ transaction: 'each' });
      expect(applied.map((m) => m.name)).toEqual(['AccessControl0000061700000000000']);
      expect(await names(ds, 'table')).toEqual(expect.arrayContaining(ACCESS_TABLES));
    });

    describe('constraints', () => {
      it('allows exactly one admin row', async () => {
        await insertRole(ds, 'admin');
        await expect(insertRole(ds, 'admin')).rejects.toThrow(/UNIQUE constraint failed/);
      });

      it('allows exactly one default row', async () => {
        await insertRole(ds, 'default');
        await expect(insertRole(ds, 'default')).rejects.toThrow(/UNIQUE constraint failed/);
      });

      it('allows many custom rows but each group name once, case-insensitively', async () => {
        await insertRole(ds, 'admin');
        await insertRole(ds, 'default');
        await insertRole(ds, 'custom', 'Team_Quality');
        await insertRole(ds, 'custom', 'Team_Finance');
        await expect(insertRole(ds, 'custom', 'team_quality')).rejects.toThrow(
          /UNIQUE constraint failed/,
        );
        const [{ n }] = await ds.query(`SELECT COUNT(*) AS n FROM "access_roles"`);
        expect(n).toBe(4);
      });

      it('rejects a role without its required columns', async () => {
        await expect(
          ds.query(
            `INSERT INTO "access_roles" ("id", "kind", "label", "created_at", "updated_at", "updated_by")
             VALUES ('x', 'custom', 'X', 1, 1, 'system')`,
          ),
        ).rejects.toThrow(/NOT NULL constraint failed/);
      });

      it('fills the audit defaults', async () => {
        await ds.query(
          `INSERT INTO "access_audit_log" ("id", "created_at", "actor_sub", "action", "target_type")
           VALUES ('a1', 1, 'system', 'seed', 'role')`,
        );
        const [row] = await ds.query(`SELECT * FROM "access_audit_log"`);
        expect(row).toMatchObject({
          actor_name: '',
          target_id: '',
          target_label: '',
          before_json: '',
          after_json: '',
          request_id: '',
        });
      });
    });
  });

  describe('on a database that already ran 000001…000005', () => {
    let dir: string;

    beforeAll(() => {
      dir = mkdtempSync(join(tmpdir(), 'polder-migration-'));
    });
    afterAll(() => {
      rmSync(dir, { recursive: true, force: true });
    });

    it('applies only 000006 and keeps every existing row', async () => {
      const file = join(dir, 'threads.db');

      const old = migrationSource(file, BEFORE_ACCESS);
      await old.initialize();
      await old.runMigrations({ transaction: 'each' });
      await old.query(
        `INSERT INTO "users" ("id", "created_at", "last_seen_at") VALUES ('u1', 1, 2)`,
      );
      await old.query(
        `INSERT INTO "threads" ("id", "user_id", "title", "created_at", "updated_at")
         VALUES ('t1', 'u1', 'Titel', 1, 2)`,
      );
      await old.query(
        `INSERT INTO "messages" ("id", "thread_id", "role", "content", "mode", "created_at")
         VALUES ('m1', 't1', 'user', 'vraag', 'local', 3)`,
      );
      await old.destroy();

      const upgraded = migrationSource(file, ALL);
      await upgraded.initialize();
      try {
        const applied = await upgraded.runMigrations({ transaction: 'each' });
        expect(applied.map((m) => m.name)).toEqual(['AccessControl0000061700000000000']);

        expect(await upgraded.query(`SELECT id, title FROM "threads"`)).toEqual([
          { id: 't1', title: 'Titel' },
        ]);
        expect(await upgraded.query(`SELECT id, content, interrupted FROM "messages"`)).toEqual([
          { id: 'm1', content: 'vraag', interrupted: 0 },
        ]);
        expect(await names(upgraded, 'table')).toEqual(expect.arrayContaining(ACCESS_TABLES));

        // A second boot finds nothing to do.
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
      // Through 000007: it adds access_roles.default_model, which the entity has.
      migrated = migrationSource(':memory:', [...ALL, ModelCatalog0000071700000000000]);
      await migrated.initialize();
      await migrated.runMigrations({ transaction: 'each' });
      synced = await createInMemoryDataSource();
    });
    afterAll(async () => {
      await migrated.destroy();
      await synced.destroy();
    });

    it.each(['access_audit_log', 'access_roles'])('%s has the same columns', async (table) => {
      expect(await columns(synced, table)).toEqual(await columns(migrated, table));
    });

    it.each(['idx_access_roles_group', 'idx_access_roles_system'])(
      '%s is a partial unique index in both',
      async (index) => {
        for (const ds of [migrated, synced]) {
          const sql = await indexSql(ds, index);
          expect(sql).toMatch(/^CREATE UNIQUE INDEX/);
          expect(sql).toMatch(/WHERE/);
        }
      },
    );

    it('the synchronized schema enforces one admin row too', async () => {
      await insertRole(synced, 'admin');
      await expect(insertRole(synced, 'admin')).rejects.toThrow(/UNIQUE constraint failed/);
    });
  });
});
