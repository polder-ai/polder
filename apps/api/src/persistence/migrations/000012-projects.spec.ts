/**
 * Migration 000012 (projects, ADR 0017): it follows 000011 in the chain; a fresh database and
 * an upgraded one (rows in every table) end with the same schema, the upgrade keeps every row,
 * a document row goes with its project, the tables match the entities, and `down()` drops
 * exactly the two tables.
 */

import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { DataSource, MigrationInterface } from 'typeorm';

import { MIGRATIONS } from '../data-source-options';
import { ProjectDocumentEntity } from '../entities/project-document.entity';
import { ProjectEntity } from '../entities/project.entity';

import { DropLegacyTables0000111700000000000 } from './000011-drop-legacy-tables';
import { Projects0000121700000000000 } from './000012-projects';

type MigrationClass = new () => MigrationInterface;

const ALL = [...MIGRATIONS] as unknown as MigrationClass[];
const BEFORE = ALL.slice(0, ALL.indexOf(Projects0000121700000000000));
const THROUGH = ALL.slice(0, ALL.indexOf(Projects0000121700000000000) + 1);

const PID = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa';
const DID = 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb';

function source(
  file: string,
  migrations: MigrationClass[],
  entities: (typeof ProjectEntity | typeof ProjectDocumentEntity)[] = [],
): DataSource {
  return new DataSource({
    type: 'better-sqlite3',
    database: file,
    entities,
    migrations,
    synchronize: false,
    logging: false,
  });
}

/** Every table and index with its DDL, so two databases compare as a whole. */
async function schema(ds: DataSource): Promise<unknown[]> {
  return ds.query(
    `SELECT "type", "name", "tbl_name", "sql" FROM "sqlite_master"
      WHERE "name" NOT LIKE 'sqlite_%' ORDER BY "type", "name"`,
  );
}

async function tables(ds: DataSource): Promise<string[]> {
  const rows: { name: string }[] = await ds.query(
    `SELECT "name" FROM "sqlite_master" WHERE "type" = 'table' ORDER BY "name"`,
  );
  return rows.map((r) => r.name);
}

describe('migration 000012 projects', () => {
  let dir: string;

  beforeEach(() => {
    dir = mkdtempSync(join(tmpdir(), 'polder-m12-'));
  });
  afterEach(() => {
    rmSync(dir, { recursive: true, force: true });
  });

  async function fresh(
    entities: (typeof ProjectEntity | typeof ProjectDocumentEntity)[] = [],
    migrations: MigrationClass[] = THROUGH,
  ) {
    const ds = source(join(dir, 'fresh.db'), migrations, entities);
    await ds.initialize();
    await ds.runMigrations({ transaction: 'each' });
    return ds;
  }

  it('follows 000011 in the chain the app runs', () => {
    expect(BEFORE[BEFORE.length - 1]).toBe(DropLegacyTables0000111700000000000);
    expect(THROUGH[THROUGH.length - 1]).toBe(Projects0000121700000000000);
  });

  it('a fresh database gets both tables, and a second run applies nothing', async () => {
    const ds = await fresh();
    try {
      expect(await tables(ds)).toEqual(expect.arrayContaining(['projects', 'project_documents']));
      expect(await ds.runMigrations({ transaction: 'each' })).toEqual([]);
    } finally {
      await ds.destroy();
    }
  });

  it('an upgraded database keeps its rows and matches a fresh one', async () => {
    const file = join(dir, 'upgraded.db');
    const old = source(file, BEFORE);
    await old.initialize();
    await old.runMigrations({ transaction: 'each' });
    await old.query(`INSERT INTO "users" ("id", "created_at", "last_seen_at") VALUES ('u1', 1, 2)`);
    await old.query(
      `INSERT INTO "threads" ("id", "user_id", "title", "created_at", "updated_at")
       VALUES ('t1', 'u1', 'Title', 1, 2)`,
    );
    await old.query(
      `INSERT INTO "messages" ("id", "thread_id", "role", "content", "mode", "created_at")
       VALUES ('m1', 't1', 'user', 'question', 'local', 3)`,
    );
    await old.query(
      `INSERT INTO "app_settings" ("key", "value", "updated_at", "updated_by")
       VALUES ('language', '"en"', 5, 'u1')`,
    );
    expect(await tables(old)).not.toContain('projects');
    await old.destroy();

    const upgraded = source(file, THROUGH);
    await upgraded.initialize();
    const clean = await fresh();
    try {
      const applied = await upgraded.runMigrations({ transaction: 'each' });
      expect(applied.map((m) => m.name)).toEqual(['Projects0000121700000000000']);
      expect(await upgraded.query(`SELECT "id" FROM "threads"`)).toEqual([{ id: 't1' }]);
      expect(await upgraded.query(`SELECT "id" FROM "messages"`)).toEqual([{ id: 'm1' }]);
      expect(await upgraded.query(`SELECT "key" FROM "app_settings"`)).toEqual([
        { key: 'language' },
      ]);
      expect(await upgraded.query(`SELECT COUNT(*) AS n FROM "projects"`)).toEqual([{ n: 0 }]);
      expect(await schema(upgraded)).toEqual(await schema(clean));
    } finally {
      await upgraded.destroy();
      await clean.destroy();
    }
  });

  it('the entities read and write the tables; a document goes with its project', async () => {
    // The whole chain: the entities follow the latest schema (000014 adds `projects.inbox`).
    const ds = await fresh([ProjectEntity, ProjectDocumentEntity], ALL);
    try {
      await ds.getRepository(ProjectEntity).insert({
        id: PID,
        userId: 'u1',
        name: 'Synthetic',
        createdAt: 1,
        updatedAt: 2,
      });
      await ds.getRepository(ProjectDocumentEntity).insert({
        id: DID,
        projectId: PID,
        displayName: 'a.pdf',
        extension: 'pdf',
        size: 10,
        sha256: 'ab'.repeat(32),
        createdAt: 3,
      });
      expect(await ds.getRepository(ProjectDocumentEntity).findOneByOrFail({ id: DID })).toEqual({
        id: DID,
        projectId: PID,
        displayName: 'a.pdf',
        extension: 'pdf',
        size: 10,
        sha256: 'ab'.repeat(32),
        createdAt: 3,
      });
      // TypeORM's SQLite driver turns foreign keys on: the cascade applies.
      await ds.getRepository(ProjectEntity).delete({ id: PID });
      expect(await ds.getRepository(ProjectDocumentEntity).count()).toBe(0);
      await expect(
        ds.getRepository(ProjectDocumentEntity).insert({
          id: DID,
          projectId: PID,
          displayName: 'a.pdf',
          extension: 'pdf',
          size: 10,
          sha256: 'x',
          createdAt: 3,
        }),
      ).rejects.toThrow(/FOREIGN KEY/);
    } finally {
      await ds.destroy();
    }
  });

  it('down() drops exactly the two tables, and up() again restores them', async () => {
    const ds = await fresh();
    try {
      const before = await schema(ds);
      await ds.undoLastMigration({ transaction: 'each' });
      const after = await tables(ds);
      expect(after).not.toContain('projects');
      expect(after).not.toContain('project_documents');
      expect(after).toEqual(expect.arrayContaining(['users', 'threads', 'messages']));
      await ds.runMigrations({ transaction: 'each' });
      expect(await schema(ds)).toEqual(before);
    } finally {
      await ds.destroy();
    }
  });
});
