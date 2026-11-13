/**
 * Migration 000008 (English system-role labels): an upgraded database keeps exactly one admin
 * and one default role, their old seeded labels become English with a version bump and an audit
 * row, and labels an admin chose are left alone.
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
import {
  EnglishRoleLabels0000081700000000000,
  SYSTEM_ROLE_RENAMES,
} from './000008-english-role-labels';

type MigrationClass = new () => MigrationInterface;

const BEFORE: MigrationClass[] = [
  Initial0000011700000000000,
  Specials0000021700000000000,
  PepperVersioning0000031700000000000,
  ContentFilterBlocks0000041700000000000,
  MessageInterrupted0000051700000000000,
  AccessControl0000061700000000000,
  ModelCatalog0000071700000000000,
];

/** The seeded labels of earlier releases, from the migration itself. */
const OLD_ADMIN = SYSTEM_ROLE_RENAMES[0][1];
const OLD_DEFAULT = SYSTEM_ROLE_RENAMES[1][1];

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

async function insertRole(
  ds: DataSource,
  id: string,
  kind: 'admin' | 'default' | 'custom',
  label: string,
  groupName: string | null = null,
): Promise<void> {
  await ds.query(
    `INSERT INTO "access_roles"
       ("id", "kind", "group_name", "group_name_norm", "label", "sources", "features", "models",
        "created_at", "updated_at", "updated_by")
     VALUES (?, ?, ?, ?, ?, ?, '{"localChat":true,"documents":true}', '[]', 1, 1, 'system')`,
    [
      id,
      kind,
      groupName,
      groupName?.toLowerCase() ?? null,
      label,
      kind === 'admin' ? '"all"' : '["filesystem"]',
    ],
  );
}

describe('migration 000008 english-role-labels', () => {
  let dir: string;
  let file: string;
  let ds: DataSource;

  /** Runs 000008 on the database the test filled through `ds`; `ds` is the upgraded one after. */
  async function upgrade(target: DataSource): Promise<string[]> {
    await target.destroy();
    ds = source(file, [...BEFORE, EnglishRoleLabels0000081700000000000]);
    await ds.initialize();
    return (await ds.runMigrations({ transaction: 'each' })).map((m) => m.name);
  }

  beforeEach(async () => {
    dir = mkdtempSync(join(tmpdir(), 'polder-m8-'));
    file = join(dir, 'threads.db');
    ds = source(file, BEFORE);
    await ds.initialize();
    await ds.runMigrations({ transaction: 'each' });
  });
  afterEach(async () => {
    if (ds.isInitialized) await ds.destroy();
    rmSync(dir, { recursive: true, force: true });
  });

  it('follows 000007 in the chain the app runs', () => {
    expect(MIGRATIONS.slice(0, BEFORE.length + 1)).toEqual([
      ...BEFORE,
      EnglishRoleLabels0000081700000000000,
    ]);
  });

  it('renames the seeded system roles, bumps their version and audits the change', async () => {
    await insertRole(ds, 'a1', 'admin', OLD_ADMIN);
    await insertRole(ds, 'd1', 'default', OLD_DEFAULT);
    await insertRole(ds, 'c1', 'custom', 'Finance', 'Team_Finance');

    expect(await upgrade(ds)).toEqual(['EnglishRoleLabels0000081700000000000']);

    const roles = await ds.query(
      `SELECT "id", "kind", "label", "version", "updated_by" FROM "access_roles" ORDER BY "id"`,
    );
    expect(roles).toEqual([
      { id: 'a1', kind: 'admin', label: 'Administrator', version: 2, updated_by: 'system' },
      { id: 'c1', kind: 'custom', label: 'Finance', version: 1, updated_by: 'system' },
      { id: 'd1', kind: 'default', label: 'Standard', version: 2, updated_by: 'system' },
    ]);

    const audit: {
      action: string;
      actor_sub: string;
      target_id: string;
      before_json: string;
      after_json: string;
    }[] = await ds.query(
      `SELECT "action", "actor_sub", "target_id", "before_json", "after_json" FROM "access_audit_log" ORDER BY "target_id"`,
    );
    expect(audit.map((a) => [a.action, a.actor_sub, a.target_id])).toEqual([
      ['role.updated', 'system', 'a1'],
      ['role.updated', 'system', 'd1'],
    ]);
    expect(JSON.parse(audit[0].before_json)).toMatchObject({
      label: OLD_ADMIN,
      version: 1,
      sources: 'all',
    });
    expect(JSON.parse(audit[0].after_json)).toMatchObject({ label: 'Administrator', version: 2 });
  });

  it('never creates a second system role: the seed is keyed by kind', async () => {
    await insertRole(ds, 'a1', 'admin', OLD_ADMIN);
    await upgrade(ds);
    // What a seed that keyed by label would have tried, and the index refuses.
    await expect(insertRole(ds, 'a2', 'admin', 'Administrator')).rejects.toThrow(
      /UNIQUE constraint failed/,
    );
    const [{ n }] = await ds.query(
      `SELECT COUNT(*) AS n FROM "access_roles" WHERE "kind" = 'admin'`,
    );
    expect(n).toBe(1);
  });

  it('keeps a default-role label an admin chose', async () => {
    await insertRole(ds, 'd1', 'default', 'Everyone');
    await upgrade(ds);
    expect(await ds.query(`SELECT "label", "version" FROM "access_roles"`)).toEqual([
      { label: 'Everyone', version: 1 },
    ]);
    expect(await ds.query(`SELECT * FROM "access_audit_log"`)).toEqual([]);
  });

  it('skips a rename whose new label another role already uses', async () => {
    await insertRole(ds, 'd1', 'default', OLD_DEFAULT);
    await insertRole(ds, 'c1', 'custom', 'standard', 'Polder_Standard');
    await upgrade(ds);
    expect(await ds.query(`SELECT "label" FROM "access_roles" WHERE "id" = 'd1'`)).toEqual([
      { label: OLD_DEFAULT },
    ]);
  });

  it('does nothing on a fresh database (the seed writes English labels)', async () => {
    expect(await upgrade(ds)).toEqual(['EnglishRoleLabels0000081700000000000']);
    expect(await ds.query(`SELECT * FROM "access_roles"`)).toEqual([]);
  });
});
