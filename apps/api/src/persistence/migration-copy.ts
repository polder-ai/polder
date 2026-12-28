/**
 * What happens to the threads database before a migration touches it (#536, ADR 0032).
 *
 * migrateDatabase, at every start of the gateway:
 * 1. compares the changes the database records (its `migrations` table) with the ones this version
 *    knows. A database that holds unknown ones was used by a newer Polder: it is refused, also with
 *    `autoMigrate` off, and nothing is written to it;
 * 2. when a migration is pending and the database holds anything, copies it first with SQLite's
 *    `VACUUM INTO`, into `before-update/` next to it. Without a copy no migration runs;
 * 3. applies the migrations, and keeps the newest KEPT_COPIES copies.
 *
 * `VACUUM INTO` writes only what is in the tables: a page-by-page copy would also hold the text of
 * deleted chats, which SQLite leaves in the free space of the file.
 *
 * A copy is named after the last change it holds (`threads-before-update-000016.db`), so there is
 * one per state of the database: a gateway that starts again and again on a migration that fails
 * replaces its own copy and never pushes out an older one. Only files with such a name are ever
 * removed. A copy is written as `.partial`, with the process id in its name, and renamed when it is
 * complete and the database has no new change: with two gateways that start at once, the later copy
 * could hold the database as the other one just changed it. The folder is private to the user, made
 * by the caller's `makeFolder` (ensurePrivateDataDir, which also covers Windows), and the file has
 * mode 0600 where modes exist.
 *
 * An in-memory database is never copied. The TypeORM command line (`migration:run`) does not come
 * through here and makes no copy.
 */

import {
  chmodSync,
  closeSync,
  fsyncSync,
  lstatSync,
  openSync,
  readdirSync,
  renameSync,
  rmSync,
} from 'node:fs';
import { basename, dirname, join, parse } from 'node:path';
import type { DataSource } from 'typeorm';

/** The folder of the copies, next to the database. */
export const COPIES_DIR = 'before-update';
/** How many copies stay after a migration that succeeded. */
export const KEPT_COPIES = 3;
/**
 * Where the user reads how to go back. The messages below put what to do first: `polder start` and
 * `polder status` show the first 500 characters of the gateway's last error.
 */
const GUIDE = '"Go back to the previous version" in the install guide';

/** The changes a database holds, against the ones this version of the gateway knows. */
export interface SchemaState {
  /** No table at all: a new file. */
  empty: boolean;
  applied: string[];
  pending: string[];
  /** Applied, but not known here: a newer version made them. */
  unknown: string[];
}

export interface MigrateOptions {
  /** The database file, or `:memory:`. */
  dbPath: string;
  autoMigrate: boolean;
  /** Creates a folder private to the user, or throws; an existing one is only checked. */
  makeFolder: (dir: string) => void;
  log: (message: string) => void;
  warn: (message: string) => void;
}

const reason = (err: unknown): string => (err instanceof Error ? err.message : String(err));

/** The number in a migration's name (`Uploads0000131700000000000` → `000013`), or null. */
function migrationNumber(name: string): string | null {
  return /(\d{6})1700000000000$/.exec(name)?.[1] ?? null;
}

/** The highest migration number among `names`; `000000` when none has one. */
function lastNumber(names: readonly string[]): string {
  return names.reduce((last, name) => {
    const number = migrationNumber(name) ?? '000000';
    return number > last ? number : last;
  }, '000000');
}

/** Reads what the database holds; writes nothing (TypeORM's showMigrations creates a table). */
export async function readSchemaState(ds: DataSource): Promise<SchemaState> {
  const table = ds.options.migrationsTableName ?? 'migrations';
  const tables = (
    (await ds.query(
      `SELECT "name" FROM "sqlite_master" WHERE "type" = 'table' AND "name" NOT LIKE 'sqlite_%'`,
    )) as { name: string }[]
  ).map((row) => row.name);
  const applied = tables.includes(table)
    ? ((await ds.query(`SELECT "name" FROM "${table}" ORDER BY "id"`)) as { name: string }[]).map(
        (row) => row.name,
      )
    : [];
  const known = ds.migrations.map((m) => m.name ?? m.constructor.name);
  return {
    empty: tables.length === 0,
    applied,
    pending: known.filter((name) => !applied.includes(name)),
    unknown: applied.filter((name) => !known.includes(name)),
  };
}

/** The name of the copy of `dbPath` whose last change is `number`. */
function copyName(dbPath: string, number: string): string {
  const { name, ext } = parse(dbPath);
  return `${name}-before-update-${number}${ext}`;
}

/**
 * The copies of `dbPath`, newest first: the finished ones, or the `partial` ones. Only files; an
 * entry that cannot be read is skipped, because after a migration nothing here may stop the start.
 */
function listCopies(dbPath: string, partial = false): { path: string; number: string }[] {
  const dir = join(dirname(dbPath), COPIES_DIR);
  let entries: string[];
  try {
    entries = readdirSync(dir);
  } catch {
    return [];
  }
  return entries
    .flatMap((entry) => {
      const file = partial ? entry.replace(/\.\d+\.partial$/, '') : entry;
      const number = /-(\d{6})(?:\.[^.]*)?$/.exec(file)?.[1];
      if (number === undefined || file !== copyName(dbPath, number)) return [];
      if (partial && file === entry) return [];
      const path = join(dir, entry);
      try {
        const info = lstatSync(path);
        return info.isFile() ? [{ path, number, time: info.mtimeMs }] : [];
      } catch {
        return [];
      }
    })
    .sort((a, b) => b.time - a.time || b.number.localeCompare(a.number));
}

/** The refusal of a database that a newer version used, with the way back. */
function newerDatabase(dbPath: string, state: SchemaState, known: readonly string[]): Error {
  const newest = lastNumber(known);
  // The one closest to this version: the least is lost with it.
  const [copy] = listCopies(dbPath)
    .filter((c) => c.number <= newest)
    .sort((a, b) => b.number.localeCompare(a.number));
  const back = copy
    ? `copy ${join(COPIES_DIR, basename(copy.path))} to its place as ${basename(dbPath)}`
    : `put a copy from before the update in its place (none was found in ${COPIES_DIR})`;
  return new Error(
    `the database ${dbPath} was used by a newer Polder, so this version did not start and changed ` +
      `nothing in it. Start the newer version again, or go back: stop Polder, move ` +
      `${basename(dbPath)} and any ${basename(dbPath)}-* to another folder, and ${back}. ` +
      `See ${GUIDE}. Changes this version does not know: ${state.unknown.join(', ')}`,
  );
}

/**
 * Copies the open database `ds` to its place in COPIES_DIR; returns the path of the copy, or null
 * when another gateway changed the database meanwhile (then an earlier copy is left alone).
 */
async function copyDatabase(
  ds: DataSource,
  state: SchemaState,
  options: MigrateOptions,
): Promise<string | null> {
  const { dbPath, makeFolder } = options;
  const dir = join(dirname(dbPath), COPIES_DIR);
  const target = join(dir, copyName(dbPath, lastNumber(state.applied)));
  const partial = `${target}.${process.pid}.partial`;
  const discard = (): void => rmSync(partial, { force: true });
  // Changes are only ever added: the same ones after the copy means that the copy holds the same.
  const changed = async (): Promise<boolean> =>
    (await readSchemaState(ds)).applied.join() !== state.applied.join();
  try {
    makeFolder(dir);
    discard(); // a copy that a crash cut short
    // Made here, not by SQLite, which would follow the umask. Exclusive: never an existing file.
    closeSync(openSync(partial, 'wx', 0o600));
    if (process.platform !== 'win32') chmodSync(partial, 0o600);
    await ds.query('VACUUM INTO ?', [partial]);
    // SQLite does not wait for the disk here, and the migration that follows does.
    const written = openSync(partial, 'r+');
    try {
      fsyncSync(written);
    } finally {
      closeSync(written);
    }
    if (await changed()) {
      discard();
      return null;
    }
    renameSync(partial, target);
    return target;
  } catch (err) {
    // No `cause` below: run-all shows the last error line, which would then be SQLite's text
    // instead of what to do.
    try {
      discard();
    } catch {
      // The reason of the failure counts, not the leftover: pruneCopies removes it.
    }
    // The other gateway's pruneCopies may have removed the unfinished copy.
    if (await changed().catch(() => false)) return null;
    throw new Error(
      `could not copy the database ${dbPath} to ${COPIES_DIR} before updating it: ` +
        `${reason(err)}. The update did not run, and nothing in the database was changed. Make ` +
        'sure the disk has room for a second copy and the folder can be written, then start ' +
        'Polder again',
    );
  }
}

/**
 * After a migration: removes all but the newest KEPT_COPIES copies, and every unfinished one: a
 * crash left it, or another gateway is making it, of a database that has changed since. One that
 * stays behind does no harm.
 */
function pruneCopies(dbPath: string, warn: MigrateOptions['warn']): void {
  for (const { path } of [...listCopies(dbPath).slice(KEPT_COPIES), ...listCopies(dbPath, true)]) {
    try {
      rmSync(path, { force: true });
    } catch (err) {
      warn(`could not remove the old database copy ${path}: ${reason(err)}`);
    }
  }
}

/**
 * Checks, copies and migrates the open database `ds` (see above). Throws, with a message for the
 * user, when the database is from a newer version, when it could not be copied (then no migration
 * ran), or when a migration failed (then the message names the copy).
 */
export async function migrateDatabase(ds: DataSource, options: MigrateOptions): Promise<void> {
  const { dbPath, autoMigrate, log, warn } = options;
  const state = await readSchemaState(ds);
  if (state.unknown.length > 0) {
    throw newerDatabase(
      dbPath,
      state,
      ds.migrations.map((m) => m.name ?? m.constructor.name),
    );
  }
  if (!autoMigrate) return;
  if (state.pending.length === 0) {
    log('no pending migrations');
    return;
  }
  let copy: string | null = null;
  if (!state.empty && dbPath !== ':memory:') {
    copy = await copyDatabase(ds, state, options);
    if (copy === null) {
      throw new Error(
        `another Polder updated the database ${dbPath} at the same time, so this one stopped. ` +
          'Start Polder again',
      );
    }
    log(`copied the database to ${copy} before updating it`);
  }
  let applied;
  try {
    applied = await ds.runMigrations({ transaction: 'each' });
  } catch (err) {
    const where = copy === null ? '' : `; the database as it was before is in ${copy} (${GUIDE})`;
    throw new Error(`auto-migration failed: ${reason(err)}${where}`);
  }
  log(`applied ${applied.length} migration(s): ${applied.map((m) => m.name).join(', ')}`);
  if (copy !== null) pruneCopies(dbPath, warn);
}
