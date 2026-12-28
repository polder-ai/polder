/**
 * The copy of the threads database before a migration, and the refusal of a newer database (#536,
 * ADR 0032): a pending migration makes a copy first, with the data and the schema from before it;
 * without one, for a new file and in memory there is no copy; a failed copy stops the migration and
 * leaves the database as it was; copies are limited, private, and never lost to a restart loop; a
 * database with migrations this version does not know is refused unchanged, and its copy opens.
 */

import {
  existsSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  readdirSync,
  renameSync,
  copyFileSync,
  rmSync,
  statSync,
  symlinkSync,
  utimesSync,
  writeFileSync,
} from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { ConfigService } from '@nestjs/config';
import { Logger } from '@nestjs/common';
import { DataSource, MigrationInterface, QueryRunner } from 'typeorm';

import { MIGRATIONS } from './data-source-options';
import { COPIES_DIR, KEPT_COPIES, migrateDatabase } from './migration-copy';
import { DATA_SOURCE, PersistenceModule } from './persistence.module';

type MigrationClass = new () => MigrationInterface;

const posixIt = process.platform !== 'win32' ? it : it.skip;
const CHAIN = [...MIGRATIONS] as unknown as MigrationClass[];
const nameOf = (m: MigrationClass): string => new m().name ?? m.name;
const numberOf = (m: MigrationClass): string => /(\d{6})1700000000000$/.exec(nameOf(m))![1];
const LAST = CHAIN[CHAIN.length - 1];
const PREVIOUS = CHAIN[CHAIN.length - 2];

/** A migration of a later version, which adds one table. */
function later(number: number, up?: (runner: QueryRunner) => Promise<void>): MigrationClass {
  const name = `Later${String(number).padStart(6, '0')}1700000000000`;
  return class {
    name = name;
    up = up ?? ((runner: QueryRunner) => runner.query(`CREATE TABLE "later_${number}" ("a" TEXT)`));
    down = (runner: QueryRunner) => runner.query(`DROP TABLE "later_${number}"`);
  } as unknown as MigrationClass;
}

describe('the database before a migration', () => {
  let dir: string;
  let file: string;
  let lines: string[];
  let open: DataSource[];

  beforeEach(() => {
    dir = mkdtempSync(join(tmpdir(), 'polder-copy-'));
    file = join(dir, 'threads.db');
    lines = [];
    open = [];
  });
  afterEach(async () => {
    for (const ds of open) if (ds.isInitialized) await ds.destroy();
    jest.restoreAllMocks();
    rmSync(dir, { recursive: true, force: true });
  });

  const copies = (): string[] =>
    existsSync(join(dir, COPIES_DIR)) ? readdirSync(join(dir, COPIES_DIR)).sort() : [];
  const copyOf = (m: MigrationClass): string => `threads-before-update-${numberOf(m)}.db`;

  async function connect(migrations: MigrationClass[], database = file): Promise<DataSource> {
    const ds = new DataSource({ type: 'better-sqlite3', database, migrations, entities: [] });
    open.push(await ds.initialize());
    return ds;
  }

  /** One start of the gateway with `migrations`; closes the database again. */
  async function start(
    migrations: MigrationClass[],
    options: { autoMigrate?: boolean; database?: string } = {},
  ): Promise<void> {
    const ds = await connect(migrations, options.database);
    try {
      await migrateDatabase(ds, {
        dbPath: options.database ?? file,
        autoMigrate: options.autoMigrate ?? true,
        makeFolder: (folder) => void mkdirSync(folder, { recursive: true, mode: 0o700 }),
        log: (message) => lines.push(message),
        warn: (message) => lines.push(message),
      });
    } finally {
      await ds.destroy();
    }
  }

  async function read<T>(database: string, sql: string): Promise<T[]> {
    const ds = await connect([], database);
    const rows = (await ds.query(sql)) as T[];
    await ds.destroy();
    return rows;
  }

  const addThread = async (id: string): Promise<void> => {
    const ds = await connect([]);
    await ds.query(`INSERT OR IGNORE INTO "users" VALUES ('user-a', 1, 1)`);
    await ds.query(
      `INSERT INTO "threads" ("id", "user_id", "title", "created_at", "updated_at") ` +
        `VALUES (?, 'user-a', 'A chat', 1, 1)`,
      [id],
    );
    await ds.destroy();
  };
  const threads = async (database: string): Promise<string[]> =>
    (await read<{ id: string }>(database, `SELECT "id" FROM "threads" ORDER BY "id"`)).map(
      (row) => row.id,
    );
  const recorded = async (database: string): Promise<string[]> =>
    (await read<{ name: string }>(database, `SELECT "name" FROM "migrations"`)).map((r) => r.name);

  it('copies the database first, with its data and the schema from before', async () => {
    await start(CHAIN.slice(0, -1));
    await addThread('t-1');
    await start(CHAIN);

    expect(copies()).toEqual([copyOf(PREVIOUS)]);
    const copy = join(dir, COPIES_DIR, copyOf(PREVIOUS));
    expect(await threads(copy)).toEqual(['t-1']);
    expect(await recorded(copy)).not.toContain(nameOf(LAST));
    expect(await recorded(file)).toContain(nameOf(LAST));
    expect(await threads(file)).toEqual(['t-1']);
    expect(lines.join('\n')).toContain(copy);
  });

  it('makes no copy of a new database, without a pending migration, or in memory', async () => {
    await start(CHAIN);
    await start(CHAIN);
    await start(CHAIN, { database: ':memory:' });
    expect(readdirSync(dir)).toEqual(['threads.db']);
    expect(existsSync(COPIES_DIR)).toBe(false);
  });

  it('makes no copy while autoMigrate is off: nothing is migrated', async () => {
    await start(CHAIN.slice(0, -1));
    await start(CHAIN, { autoMigrate: false });
    expect(copies()).toEqual([]);
    expect(await recorded(file)).not.toContain(nameOf(LAST));
  });

  it('a failed copy stops the migration, says why, and leaves the database as it was', async () => {
    await start(CHAIN.slice(0, -1));
    const before = readFileSync(file);
    writeFileSync(join(dir, COPIES_DIR), 'a file where the folder should be');

    await expect(start(CHAIN)).rejects.toThrow(
      /could not copy the database .*EEXIST.*did not run, and nothing in the database was changed/s,
    );
    expect(readFileSync(file).equals(before)).toBe(true);
  });

  it('a copy that breaks off leaves no half copy, and keeps the earlier one', async () => {
    await start(CHAIN.slice(0, -1));
    const folder = join(dir, COPIES_DIR);
    mkdirSync(folder);
    writeFileSync(join(folder, copyOf(PREVIOUS)), 'the earlier copy');
    const ds = await connect(CHAIN);
    const query = ds.query.bind(ds);
    ds.query = async (sql: string, params?: unknown[]) => {
      if (!sql.startsWith('VACUUM')) return query(sql, params);
      writeFileSync(params![0] as string, 'half');
      throw new Error('database or disk is full');
    };
    await expect(
      migrateDatabase(ds, {
        dbPath: file,
        autoMigrate: true,
        makeFolder: () => undefined,
        log: () => undefined,
        warn: () => undefined,
      }),
    ).rejects.toThrow('database or disk is full');
    await ds.destroy();
    expect(copies()).toEqual([copyOf(PREVIOUS)]);
    expect(readFileSync(join(folder, copyOf(PREVIOUS)), 'utf8')).toBe('the earlier copy');
    expect(await recorded(file)).not.toContain(nameOf(LAST));
  });

  it('replaces what a crash left of an earlier copy', async () => {
    await start(CHAIN.slice(0, -1));
    mkdirSync(join(dir, COPIES_DIR));
    writeFileSync(join(dir, COPIES_DIR, `${copyOf(PREVIOUS)}.${process.pid}.partial`), 'half');
    writeFileSync(join(dir, COPIES_DIR, `${copyOf(PREVIOUS)}.1234567.partial`), 'half');
    await start(CHAIN);
    expect(copies()).toEqual([copyOf(PREVIOUS)]);
  });

  it('the copy does not hold the text of chats deleted before it', async () => {
    await start(CHAIN.slice(0, -1));
    const ds = await connect([]);
    await ds.query(`INSERT INTO "users" VALUES ('user-a', 1, 1)`);
    await ds.query(
      `INSERT INTO "threads" ("id", "user_id", "title", "created_at", "updated_at") ` +
        `VALUES ('t-1', 'user-a', ?, 1, 1)`,
      ['deleted words '.repeat(1000)],
    );
    await ds.query(`DELETE FROM "threads"`);
    await ds.destroy();
    expect(readFileSync(file).includes('deleted words')).toBe(true);
    await start(CHAIN);
    const copy = readFileSync(join(dir, COPIES_DIR, copyOf(PREVIOUS)));
    expect(copy.includes('deleted words')).toBe(false);
  });

  it('two gateways that start at once: the later one does not replace the copy', async () => {
    await start(CHAIN.slice(0, -1));
    await addThread('t-1');
    const late = await connect(CHAIN);
    const query = late.query.bind(late);
    late.query = async (sql: string, params?: unknown[]) => {
      // The other gateway copies and migrates after this one saw a pending migration.
      if (sql.startsWith('VACUUM')) await start(CHAIN);
      return query(sql, params);
    };
    await expect(
      migrateDatabase(late, {
        dbPath: file,
        autoMigrate: true,
        makeFolder: (folder) => void mkdirSync(folder, { recursive: true }),
        log: () => undefined,
        warn: () => undefined,
      }),
    ).rejects.toThrow('another Polder updated the database');
    await late.destroy();
    expect(copies()).toEqual([copyOf(PREVIOUS)]);
    const copy = join(dir, COPIES_DIR, copyOf(PREVIOUS));
    expect(await recorded(copy)).not.toContain(nameOf(LAST));
    expect(await threads(copy)).toEqual(['t-1']);
  });

  posixIt('a broken link in the folder does not stop the start', async () => {
    await start(CHAIN.slice(0, -1));
    mkdirSync(join(dir, COPIES_DIR));
    symlinkSync(join(dir, 'gone.db'), join(dir, COPIES_DIR, 'threads-before-update-000001.db'));
    await start(CHAIN);
    expect(copies()).toEqual(['threads-before-update-000001.db', copyOf(PREVIOUS)]);
  });

  posixIt('the copy is for the user alone, whatever the umask', async () => {
    await start(CHAIN.slice(0, -1));
    const umask = process.umask(0);
    try {
      await start(CHAIN);
    } finally {
      process.umask(umask);
    }
    expect(statSync(join(dir, COPIES_DIR, copyOf(PREVIOUS))).mode & 0o777).toBe(0o600);
  });

  it(`keeps the newest ${KEPT_COPIES} copies, and no other file is touched`, async () => {
    const chain = [...CHAIN];
    // Names a user may choose for a copy made by hand.
    const mine = ['mine.db', 'threads-000001.db', 'threads-000002.db'];
    await start(chain);
    writeFileSync(join(dir, 'notes.txt'), 'mine');
    for (let i = 1; i <= KEPT_COPIES + 2; i += 1) {
      chain.push(later(900 + i));
      await start(chain);
      // Every copy one minute older than the next: file times are too coarse for this loop.
      for (const name of copies()) {
        const path = join(dir, COPIES_DIR, name);
        const time = statSync(path).mtimeMs / 1000 - 60;
        utimesSync(path, time, time);
      }
      if (i === 1) for (const name of mine) writeFileSync(join(dir, COPIES_DIR, name), 'mine');
    }
    expect(copies()).toEqual([
      ...mine,
      ...[2, 3, 4].map((i) => `threads-before-update-${String(900 + i).padStart(6, '0')}.db`),
    ]);
  });

  it('a migration that fails at every start keeps the copies, and names the one to go back to', async () => {
    await start(CHAIN.slice(0, -1));
    await start(CHAIN);
    const broken = later(901, () => Promise.reject(new Error('it broke')));
    for (let i = 0; i < KEPT_COPIES + 1; i += 1) {
      await expect(start([...CHAIN, broken])).rejects.toThrow(
        new RegExp(`auto-migration failed: it broke; the database .*${copyOf(LAST)}`),
      );
    }
    expect(copies()).toEqual([copyOf(PREVIOUS), copyOf(LAST)]);
  });

  describe('a database of a newer version', () => {
    beforeEach(async () => {
      await start(CHAIN);
      await addThread('before');
      await start([...CHAIN, later(901)]);
      await addThread('since');
    });

    it.each([true, false])(
      'is refused and not changed (autoMigrate %s), with the copy to go back to',
      async (autoMigrate) => {
        const before = readFileSync(file);
        const failure = await start(CHAIN, { autoMigrate }).then(
          () => '',
          (err: Error) => err.message,
        );
        expect(failure).toContain('was used by a newer Polder');
        // run-all shows the first 500 characters of the error: the way back must be in them.
        expect(failure).toContain('Later0009011700000000000');
        // A journal that stays behind would be applied to the copy put in its place.
        expect(failure.slice(0, 500)).toContain('move threads.db and any threads.db-* to');
        expect(failure.slice(0, 500)).toContain(
          `copy ${join(COPIES_DIR, copyOf(LAST))} to its place as threads.db`,
        );
        expect(readFileSync(file).equals(before)).toBe(true);
        expect(copies()).toEqual([copyOf(LAST)]);
      },
    );

    it('opens again after the steps the message gives, with the chats from before', async () => {
      renameSync(file, join(dir, 'threads-newer.db'));
      copyFileSync(join(dir, COPIES_DIR, copyOf(LAST)), file);
      await start(CHAIN);
      expect(await threads(file)).toEqual(['before']);
      expect(await threads(join(dir, 'threads-newer.db'))).toEqual(['before', 'since']);
    });

    it('never names a copy that is itself too new', async () => {
      renameSync(
        join(dir, COPIES_DIR, copyOf(LAST)),
        join(dir, COPIES_DIR, 'threads-before-update-000901.db'),
      );
      await expect(start(CHAIN)).rejects.toThrow(/none was found in/);
    });
  });

  it('the gateway does all this at its start (PersistenceModule)', async () => {
    jest.spyOn(Logger.prototype, 'log').mockImplementation(() => undefined);
    jest.spyOn(Logger.prototype, 'warn').mockImplementation(() => undefined);
    const error = jest.spyOn(Logger.prototype, 'error').mockImplementation(() => undefined);
    const config = join(dir, 'polder.yaml');
    writeFileSync(
      config,
      `identity:\n  allowAnonymousIdentity: true\nthreads:\n  databasePath: ${JSON.stringify(file)}\n`,
    );
    const saved = process.env['POLDER_CONFIG'];
    process.env['POLDER_CONFIG'] = config;
    const provider = PersistenceModule.forRoot().providers!.find(
      (p) => (p as { provide: symbol }).provide === DATA_SOURCE,
    ) as { useFactory: (cfg: ConfigService) => Promise<DataSource> };
    const boot = () =>
      provider.useFactory(
        new ConfigService({
          threads: { databasePath: file },
          persistence: { autoMigrate: true, allowUnlimitedDataFolder: true },
          root: dir,
        }),
      );
    try {
      await start(CHAIN.slice(0, -1));
      await (await boot()).destroy();
      expect(copies()).toEqual([copyOf(PREVIOUS)]);

      await start([...CHAIN, later(901)]);
      await expect(boot()).rejects.toThrow('was used by a newer Polder');
      expect(error).toHaveBeenCalledWith(expect.stringContaining('newer Polder'));
    } finally {
      if (saved === undefined) delete process.env['POLDER_CONFIG'];
      else process.env['POLDER_CONFIG'] = saved;
    }
  });
});
