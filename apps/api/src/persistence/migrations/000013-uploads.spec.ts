/**
 * Migration 000013 (uploads into the shared documents folder, ADR 0020): it follows 000012 in
 * the chain; a fresh database and an upgraded one end with the same schema, the upgrade keeps
 * every row, the table matches the entity, and `down()` drops exactly that table.
 */

import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { DataSource, MigrationInterface } from 'typeorm';

import { MIGRATIONS } from '../data-source-options';
import { UploadEntity } from '../entities/upload.entity';

import { Projects0000121700000000000 } from './000012-projects';
import { Uploads0000131700000000000 } from './000013-uploads';

type MigrationClass = new () => MigrationInterface;

const ALL = [...MIGRATIONS] as unknown as MigrationClass[];
const BEFORE = ALL.slice(0, ALL.indexOf(Uploads0000131700000000000));
const THROUGH = ALL.slice(0, ALL.indexOf(Uploads0000131700000000000) + 1);

const UID = 'cccccccc-cccc-4ccc-8ccc-cccccccccccc';

function source(file: string, migrations: MigrationClass[], entities: unknown[] = []): DataSource {
  return new DataSource({
    type: 'better-sqlite3',
    database: file,
    entities: entities as (typeof UploadEntity)[],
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

async function tables(ds: DataSource): Promise<string[]> {
  const rows: { name: string }[] = await ds.query(
    `SELECT "name" FROM "sqlite_master" WHERE "type" = 'table' ORDER BY "name"`,
  );
  return rows.map((r) => r.name);
}

describe('migration 000013 uploads', () => {
  let dir: string;

  beforeEach(() => {
    dir = mkdtempSync(join(tmpdir(), 'polder-m13-'));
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

  it('follows 000012 in the chain the app runs', () => {
    expect(BEFORE[BEFORE.length - 1]).toBe(Projects0000121700000000000);
  });

  it('an upgraded database keeps its rows and matches a fresh one', async () => {
    const file = join(dir, 'upgraded.db');
    const old = source(file, BEFORE);
    await old.initialize();
    await old.runMigrations({ transaction: 'each' });
    await old.query(
      `INSERT INTO "projects" ("id", "user_id", "name", "created_at", "updated_at")
       VALUES ('p1', 'u1', 'Synthetic', 1, 2)`,
    );
    expect(await tables(old)).not.toContain('uploads');
    await old.destroy();

    const upgraded = source(file, THROUGH);
    await upgraded.initialize();
    const clean = await fresh();
    try {
      const applied = await upgraded.runMigrations({ transaction: 'each' });
      expect(applied.map((m) => m.name)).toEqual(['Uploads0000131700000000000']);
      expect(await upgraded.query(`SELECT "id" FROM "projects"`)).toEqual([{ id: 'p1' }]);
      expect(await schema(upgraded)).toEqual(await schema(clean));
    } finally {
      await upgraded.destroy();
      await clean.destroy();
    }
  });

  it('the entity reads and writes the table', async () => {
    const ds = await fresh([UploadEntity]);
    const row = {
      id: UID,
      userId: 'u1',
      displayName: 'Quarterly report.pdf',
      storedName: 'Quarterly report (2).pdf',
      extension: 'pdf',
      size: 10,
      sha256: 'ab'.repeat(32),
      createdAt: 3,
    };
    try {
      await ds.getRepository(UploadEntity).insert(row);
      expect(await ds.getRepository(UploadEntity).findOneByOrFail({ id: UID })).toEqual(row);
    } finally {
      await ds.destroy();
    }
  });

  it('down() drops exactly the table, and up() again restores it', async () => {
    const ds = await fresh();
    try {
      const before = await schema(ds);
      await ds.undoLastMigration({ transaction: 'each' });
      const after = await tables(ds);
      expect(after).not.toContain('uploads');
      expect(after).toEqual(expect.arrayContaining(['projects', 'project_documents', 'threads']));
      await ds.runMigrations({ transaction: 'each' });
      expect(await schema(ds)).toEqual(before);
    } finally {
      await ds.destroy();
    }
  });
});
