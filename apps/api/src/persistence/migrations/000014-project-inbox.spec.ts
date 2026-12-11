/**
 * Migration 000014 (the personal inbox, ADR 0020): it follows 000013 in the chain; a beta.3
 * database (through 000013) keeps every project, each as an ordinary one, and ends with the
 * same schema as a fresh database; the index allows one inbox per owner; `down()` removes
 * exactly the column and the index.
 */

import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { DataSource, MigrationInterface } from 'typeorm';

import { MIGRATIONS } from '../data-source-options';
import { ProjectEntity } from '../entities/project.entity';

import { Uploads0000131700000000000 } from './000013-uploads';
import { ProjectInbox0000141700000000000 } from './000014-project-inbox';

type MigrationClass = new () => MigrationInterface;

const ALL = [...MIGRATIONS] as unknown as MigrationClass[];
const BEFORE = ALL.slice(0, ALL.indexOf(ProjectInbox0000141700000000000));
const THROUGH = ALL.slice(0, ALL.indexOf(ProjectInbox0000141700000000000) + 1);

function source(file: string, migrations: MigrationClass[], entities: unknown[] = []): DataSource {
  return new DataSource({
    type: 'better-sqlite3',
    database: file,
    entities: entities as (typeof ProjectEntity)[],
    migrations,
    synchronize: false,
    logging: false,
  });
}

async function schema(ds: DataSource): Promise<unknown[]> {
  return ds.query(
    `SELECT "type", "name", "tbl_name", "sql" FROM "sqlite_master"
      WHERE "name" NOT LIKE 'sqlite_%' ORDER BY "type", "name"`,
  );
}

const insertInbox = (ds: DataSource, id: string, userId: string): Promise<unknown> =>
  ds.query(
    `INSERT INTO "projects" ("id", "user_id", "name", "created_at", "updated_at", "inbox")
     VALUES (?, ?, 'Inbox', 1, 1, 1)`,
    [id, userId],
  );

describe('migration 000014 project inbox', () => {
  let dir: string;

  beforeEach(() => {
    dir = mkdtempSync(join(tmpdir(), 'polder-m14-'));
  });
  afterEach(() => {
    rmSync(dir, { recursive: true, force: true });
  });

  async function fresh(entities: unknown[] = []): Promise<DataSource> {
    const ds = source(join(dir, 'fresh.db'), THROUGH, entities);
    await ds.initialize();
    await ds.runMigrations({ transaction: 'each' });
    return ds;
  }

  it('follows 000013 in the chain the app runs', () => {
    expect(BEFORE[BEFORE.length - 1]).toBe(Uploads0000131700000000000);
  });

  it('a beta.3 database keeps its projects as ordinary ones and matches a fresh one', async () => {
    const file = join(dir, 'beta3.db');
    const old = source(file, BEFORE);
    await old.initialize();
    await old.runMigrations({ transaction: 'each' });
    for (const id of ['p1', 'p2']) {
      await old.query(
        `INSERT INTO "projects" ("id", "user_id", "name", "created_at", "updated_at")
         VALUES (?, 'u1', 'Synthetic', 1, 2)`,
        [id],
      );
    }
    await old.destroy();

    // Raw SQL, not ProjectEntity: the entity follows the latest migration (000015 added a column).
    const upgraded = source(file, THROUGH);
    await upgraded.initialize();
    const clean = await fresh();
    try {
      const applied = await upgraded.runMigrations({ transaction: 'each' });
      expect(applied.map((m) => m.name)).toEqual(['ProjectInbox0000141700000000000']);
      expect(await upgraded.query(`SELECT "id", "inbox" FROM "projects" ORDER BY "id"`)).toEqual([
        { id: 'p1', inbox: 0 },
        { id: 'p2', inbox: 0 },
      ]);
      expect(await schema(upgraded)).toEqual(await schema(clean));
      // The owner of the old projects can get an inbox next to them.
      await insertInbox(upgraded, 'p3', 'u1');
      expect(await upgraded.query(`SELECT "inbox" FROM "projects" WHERE "id" = 'p3'`)).toEqual([
        { inbox: 1 },
      ]);
    } finally {
      await upgraded.destroy();
      await clean.destroy();
    }
  });

  it('allows one inbox per owner', async () => {
    const ds = await fresh();
    try {
      await insertInbox(ds, 'a1', 'u1');
      await expect(insertInbox(ds, 'a2', 'u1')).rejects.toThrow(/UNIQUE/);
      await insertInbox(ds, 'b1', 'u2');
    } finally {
      await ds.destroy();
    }
  });

  it('down() removes the column and the index, and up() again restores them', async () => {
    const ds = await fresh();
    try {
      const before = await schema(ds);
      await ds.query(
        `INSERT INTO "projects" ("id", "user_id", "name", "created_at", "updated_at")
         VALUES ('p1', 'u1', 'Synthetic', 1, 2)`,
      );
      await ds.undoLastMigration({ transaction: 'each' });
      const columns: { name: string }[] = await ds.query(`PRAGMA table_info("projects")`);
      expect(columns.map((c) => c.name)).not.toContain('inbox');
      expect(await ds.query(`SELECT "id" FROM "projects"`)).toEqual([{ id: 'p1' }]);
      await ds.runMigrations({ transaction: 'each' });
      expect(await schema(ds)).toEqual(before);
    } finally {
      await ds.destroy();
    }
  });
});
