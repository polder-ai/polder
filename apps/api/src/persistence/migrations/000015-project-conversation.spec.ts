/**
 * Migration 000015 (files of a chat, #413, ADR 0024): it follows 000014 in the chain; a beta.4
 * database (through 000014) keeps every project with `thread_id` NULL and ends with the same
 * schema as a fresh database; the index allows one project per thread and any number without
 * one; `down()` removes exactly the column and the index, and a chat's project stays as an
 * ordinary project.
 */

import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { DataSource, MigrationInterface } from 'typeorm';

import { MIGRATIONS } from '../data-source-options';
import { ProjectEntity } from '../entities/project.entity';

import { ProjectInbox0000141700000000000 } from './000014-project-inbox';
import { ProjectConversation0000151700000000000 } from './000015-project-conversation';

type MigrationClass = new () => MigrationInterface;

const ALL = [...MIGRATIONS] as unknown as MigrationClass[];
const BEFORE = ALL.slice(0, ALL.indexOf(ProjectConversation0000151700000000000));
const THROUGH = ALL.slice(0, ALL.indexOf(ProjectConversation0000151700000000000) + 1);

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

const insertProject = (
  ds: DataSource,
  id: string,
  userId: string,
  threadId: string | null,
): Promise<unknown> =>
  ds.query(
    `INSERT INTO "projects" ("id", "user_id", "name", "created_at", "updated_at", "thread_id")
     VALUES (?, ?, 'Chat files', 1, 1, ?)`,
    [id, userId, threadId],
  );

describe('migration 000015 project conversation', () => {
  let dir: string;

  beforeEach(() => {
    dir = mkdtempSync(join(tmpdir(), 'polder-m15-'));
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

  it('follows 000014 in the chain the app runs', () => {
    expect(BEFORE[BEFORE.length - 1]).toBe(ProjectInbox0000141700000000000);
  });

  it('a beta.4 database keeps its projects without a thread and matches a fresh one', async () => {
    const file = join(dir, 'beta4.db');
    const old = source(file, BEFORE);
    await old.initialize();
    await old.runMigrations({ transaction: 'each' });
    await old.query(
      `INSERT INTO "projects" ("id", "user_id", "name", "created_at", "updated_at")
       VALUES ('p1', 'u1', 'Synthetic', 1, 2)`,
    );
    await old.query(
      `INSERT INTO "projects" ("id", "user_id", "name", "created_at", "updated_at", "inbox")
       VALUES ('p2', 'u1', 'Inbox', 1, 2, 1)`,
    );
    await old.destroy();

    const upgraded = source(file, THROUGH, [ProjectEntity]);
    await upgraded.initialize();
    const clean = await fresh();
    try {
      const applied = await upgraded.runMigrations({ transaction: 'each' });
      expect(applied.map((m) => m.name)).toEqual(['ProjectConversation0000151700000000000']);
      const rows = await upgraded.getRepository(ProjectEntity).find({ order: { id: 'ASC' } });
      expect(rows.map((r) => [r.id, r.inbox, r.threadId])).toEqual([
        ['p1', false, null],
        ['p2', true, null],
      ]);
      expect(await schema(upgraded)).toEqual(await schema(clean));
      await insertProject(upgraded, 'p3', 'u1', 't1');
      expect(
        await upgraded.getRepository(ProjectEntity).findOneByOrFail({ id: 'p3' }),
      ).toMatchObject({ threadId: 't1', inbox: false });
    } finally {
      await upgraded.destroy();
      await clean.destroy();
    }
  });

  it('allows one project per thread and any number without one', async () => {
    const ds = await fresh();
    try {
      await insertProject(ds, 'a1', 'u1', 't1');
      await expect(insertProject(ds, 'a2', 'u1', 't1')).rejects.toThrow(/UNIQUE/);
      await insertProject(ds, 'b1', 'u1', 't2');
      await insertProject(ds, 'c1', 'u1', null);
      await insertProject(ds, 'c2', 'u1', null);
    } finally {
      await ds.destroy();
    }
  });

  it('down() removes the column and the index, keeps the rows, and up() restores them', async () => {
    const ds = await fresh();
    try {
      const before = await schema(ds);
      await insertProject(ds, 'p1', 'u1', 't1');
      await insertProject(ds, 'p2', 'u1', null);
      await ds.undoLastMigration({ transaction: 'each' });
      const columns: { name: string }[] = await ds.query(`PRAGMA table_info("projects")`);
      expect(columns.map((c) => c.name)).not.toContain('thread_id');
      const indexes: { name: string }[] = await ds.query(`PRAGMA index_list("projects")`);
      expect(indexes.map((i) => i.name)).not.toContain('uq_projects_thread');
      // The chat's project stays as an ordinary project under its placeholder name.
      expect(await ds.query(`SELECT "id", "name" FROM "projects" ORDER BY "id"`)).toEqual([
        { id: 'p1', name: 'Chat files' },
        { id: 'p2', name: 'Chat files' },
      ]);
      await ds.runMigrations({ transaction: 'each' });
      expect(await schema(ds)).toEqual(before);
      expect(await ds.query(`SELECT "thread_id" FROM "projects" ORDER BY "id"`)).toEqual([
        { thread_id: null },
        { thread_id: null },
      ]);
    } finally {
      await ds.destroy();
    }
  });
});
