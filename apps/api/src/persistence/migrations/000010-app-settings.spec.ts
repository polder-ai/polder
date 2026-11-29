/**
 * Migration 000010 (runtime settings, ADR 0011): an upgraded database keeps its rows and gains
 * an empty `app_settings` table; `down` drops it again.
 */

import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { DataSource, MigrationInterface } from 'typeorm';

import { MIGRATIONS } from '../data-source-options';

import { AppSettings0000101700000000000 } from './000010-app-settings';

type MigrationClass = new () => MigrationInterface;

const BEFORE = MIGRATIONS.slice(
  0,
  MIGRATIONS.indexOf(AppSettings0000101700000000000),
) as unknown as MigrationClass[];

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

async function tables(ds: DataSource): Promise<string[]> {
  const rows: { name: string }[] = await ds.query(
    `SELECT "name" FROM "sqlite_master" WHERE "type" = 'table'`,
  );
  return rows.map((r) => r.name);
}

describe('migration 000010 app-settings', () => {
  let dir: string;
  let file: string;
  let ds: DataSource;

  beforeEach(async () => {
    dir = mkdtempSync(join(tmpdir(), 'polder-m10-'));
    file = join(dir, 'threads.db');
    ds = source(file, BEFORE);
    await ds.initialize();
    await ds.runMigrations({ transaction: 'each' });
  });
  afterEach(async () => {
    if (ds.isInitialized) await ds.destroy();
    rmSync(dir, { recursive: true, force: true });
  });

  it('follows 000009 in the chain the app runs', () => {
    expect(BEFORE).toHaveLength(9);
    expect(MIGRATIONS[BEFORE.length]).toBe(AppSettings0000101700000000000);
  });

  it('up keeps existing rows and adds an empty app_settings table', async () => {
    await ds.query(`INSERT INTO "users" ("id", "created_at", "last_seen_at") VALUES ('u1', 1, 2)`);
    expect(await tables(ds)).not.toContain('app_settings');
    await ds.destroy();

    ds = source(file, [...BEFORE, AppSettings0000101700000000000]);
    await ds.initialize();
    const applied = await ds.runMigrations({ transaction: 'each' });
    expect(applied.map((m) => m.name)).toEqual(['AppSettings0000101700000000000']);

    expect(await ds.query(`SELECT "id" FROM "users"`)).toEqual([{ id: 'u1' }]);
    expect(await ds.query(`SELECT * FROM "app_settings"`)).toEqual([]);

    await ds.query(
      `INSERT INTO "app_settings" ("key", "value", "updated_at", "updated_by")
       VALUES ('language', '"nl"', 5, 'u1')`,
    );
    // The key is the primary key: a second row for it is refused.
    await expect(
      ds.query(
        `INSERT INTO "app_settings" ("key", "value", "updated_at", "updated_by")
         VALUES ('language', '"en"', 6, 'u1')`,
      ),
    ).rejects.toThrow(/UNIQUE|PRIMARY/i);

    expect(await ds.runMigrations({ transaction: 'each' })).toEqual([]);
  });

  it('down drops the table and leaves a database the previous release can run', async () => {
    await ds.destroy();
    ds = source(file, [...BEFORE, AppSettings0000101700000000000]);
    await ds.initialize();
    await ds.runMigrations({ transaction: 'each' });
    expect(await tables(ds)).toContain('app_settings');

    await ds.undoLastMigration({ transaction: 'each' });

    expect(await tables(ds)).not.toContain('app_settings');
    const executed: { name: string }[] = await ds.query(`SELECT "name" FROM "migrations"`);
    expect(executed.map((m) => m.name)).not.toContain('AppSettings0000101700000000000');
  });
});
