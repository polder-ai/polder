/**
 * Migration 000009 (uncited answers, issue #26): an upgraded database keeps
 * every message, marks none of them uncited, and stores the flag of new rows.
 */

import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { DataSource, MigrationInterface } from 'typeorm';

import { MIGRATIONS } from '../data-source-options';

import { Initial0000011700000000000 } from './000001-initial';
import { Specials0000021700000000000 } from './000002-specials';
import { PepperVersioning0000031700000000000 } from './000003-pepper-versioning';
import { ContentFilterBlocks0000041700000000000 } from './000004-content-filter-blocks';
import { MessageInterrupted0000051700000000000 } from './000005-message-interrupted';
import { AccessControl0000061700000000000 } from './000006-access-control';
import { ModelCatalog0000071700000000000 } from './000007-model-catalog';
import { EnglishRoleLabels0000081700000000000 } from './000008-english-role-labels';
import { MessageUncited0000091700000000000 } from './000009-message-uncited';

type MigrationClass = new () => MigrationInterface;

const BEFORE: MigrationClass[] = [
  Initial0000011700000000000,
  Specials0000021700000000000,
  PepperVersioning0000031700000000000,
  ContentFilterBlocks0000041700000000000,
  MessageInterrupted0000051700000000000,
  AccessControl0000061700000000000,
  ModelCatalog0000071700000000000,
  EnglishRoleLabels0000081700000000000,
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

describe('migration 000009 message-uncited', () => {
  let dir: string;
  let file: string;
  let ds: DataSource;

  beforeEach(async () => {
    dir = mkdtempSync(join(tmpdir(), 'polder-m9-'));
    file = join(dir, 'threads.db');
    ds = source(file, BEFORE);
    await ds.initialize();
    await ds.runMigrations({ transaction: 'each' });
  });
  afterEach(async () => {
    if (ds.isInitialized) await ds.destroy();
    rmSync(dir, { recursive: true, force: true });
  });

  it('is the last migration of the chain the app runs', () => {
    expect(MIGRATIONS[MIGRATIONS.length - 1]).toBe(MessageUncited0000091700000000000);
    expect(MIGRATIONS.slice(0, -1)).toEqual(BEFORE);
  });

  it('keeps every message, leaves them unmarked, and stores the flag of new rows', async () => {
    await ds.query(`INSERT INTO "users" ("id", "created_at", "last_seen_at") VALUES ('u1', 1, 2)`);
    await ds.query(
      `INSERT INTO "threads" ("id", "user_id", "title", "created_at", "updated_at")
       VALUES ('t1', 'u1', 'Title', 1, 2)`,
    );
    await ds.query(
      `INSERT INTO "messages" ("id", "thread_id", "role", "content", "mode", "created_at")
       VALUES ('m1', 't1', 'assistant', 'answer', 'local', 3)`,
    );
    await ds.destroy();

    ds = source(file, [...BEFORE, MessageUncited0000091700000000000]);
    await ds.initialize();
    const applied = await ds.runMigrations({ transaction: 'each' });
    expect(applied.map((m) => m.name)).toEqual(['MessageUncited0000091700000000000']);

    expect(await ds.query(`SELECT "id", "content", "uncited" FROM "messages"`)).toEqual([
      { id: 'm1', content: 'answer', uncited: 0 },
    ]);

    await ds.query(
      `INSERT INTO "messages" ("id", "thread_id", "role", "content", "mode", "created_at", "uncited")
       VALUES ('m2', 't1', 'assistant', 'other answer', 'local', 4, 1)`,
    );
    expect(await ds.query(`SELECT "uncited" FROM "messages" WHERE "id" = 'm2'`)).toEqual([
      { uncited: 1 },
    ]);

    // A second boot finds nothing to do.
    expect(await ds.runMigrations({ transaction: 'each' })).toEqual([]);
  });

  it('down leaves a database the app can still run', async () => {
    await ds.destroy();
    ds = source(file, [...BEFORE, MessageUncited0000091700000000000]);
    await ds.initialize();
    await ds.runMigrations({ transaction: 'each' });
    await ds.undoLastMigration({ transaction: 'each' });

    const executed: { name: string }[] = await ds.query(`SELECT "name" FROM "migrations"`);
    expect(executed.map((m) => m.name)).not.toContain('MessageUncited0000091700000000000');
  });
});
