/**
 * Migration 000016 (stored ask options and question filters, #458, #479): a 0.1.1 database keeps
 * every message without either and ends with the same schema as a fresh database; ThreadsService
 * loads the old rows; `down()` drops the two columns only, keeps the messages, and `up()` runs
 * again after it.
 */

import { ConfigService } from '@nestjs/config';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { DataSource, MigrationInterface } from 'typeorm';

import { ThreadsService } from '../../threads/threads.service';
import { MIGRATIONS } from '../data-source-options';
import { MessageEntity } from '../entities/message.entity';
import { ThreadEntity } from '../entities/thread.entity';

import { ProjectConversation0000151700000000000 } from './000015-project-conversation';
import { MessageAskOptions0000161700000000000 } from './000016-message-ask-options';

type MigrationClass = new () => MigrationInterface;

const ALL = [...MIGRATIONS] as unknown as MigrationClass[];
const BEFORE = ALL.slice(0, ALL.indexOf(MessageAskOptions0000161700000000000));
const THROUGH = ALL.slice(0, ALL.indexOf(MessageAskOptions0000161700000000000) + 1);

function source(file: string, migrations: MigrationClass[]): DataSource {
  return new DataSource({
    type: 'better-sqlite3',
    database: file,
    entities: [ThreadEntity, MessageEntity],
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

/** A user, a thread and three messages, as 0.1.1 stores them. */
async function fill(ds: DataSource): Promise<void> {
  await ds.query(`INSERT INTO "users" ("id", "created_at", "last_seen_at") VALUES ('u1', 1, 2)`);
  await ds.query(
    `INSERT INTO "threads" ("id", "user_id", "title", "created_at", "updated_at", "message_count")
     VALUES ('t1', 'u1', 'Title', 1, 2, 3)`,
  );
  for (const [id, role, content, at] of [
    ['m1', 'user', 'question', 3],
    ['m2', 'assistant', 'answer', 4],
    ['m3', 'error', 'stream_failed', 5],
  ]) {
    await ds.query(
      `INSERT INTO "messages" ("id", "thread_id", "role", "content", "mode", "created_at")
       VALUES (?, 't1', ?, ?, 'local', ?)`,
      [id, role, content, at],
    );
  }
}

describe('migration 000016 message ask options', () => {
  let dir: string;
  let ds: DataSource;

  beforeEach(async () => {
    dir = mkdtempSync(join(tmpdir(), 'polder-m16-'));
    ds = source(join(dir, 'threads.db'), BEFORE);
    await ds.initialize();
    await ds.runMigrations({ transaction: 'each' });
    await fill(ds);
    await ds.destroy();
    ds = source(join(dir, 'threads.db'), THROUGH);
    await ds.initialize();
  });
  afterEach(async () => {
    if (ds.isInitialized) await ds.destroy();
    rmSync(dir, { recursive: true, force: true });
  });

  it('follows 000015 in the chain the app runs', () => {
    expect(BEFORE[BEFORE.length - 1]).toBe(ProjectConversation0000151700000000000);
  });

  it('keeps and loads the old messages, and matches a fresh database', async () => {
    const applied = await ds.runMigrations({ transaction: 'each' });
    expect(applied.map((m) => m.name)).toEqual(['MessageAskOptions0000161700000000000']);
    expect(await ds.query(`SELECT "id", "ask", "question_filters" FROM "messages"`)).toEqual(
      ['m1', 'm2', 'm3'].map((id) => ({ id, ask: '', question_filters: '' })),
    );

    const threads = new ThreadsService(
      { get: () => undefined } as unknown as ConfigService,
      ds.getRepository(ThreadEntity),
      ds.getRepository(MessageEntity),
    );
    await threads.persistMessage({
      threadId: 't1',
      role: 'user',
      content: 'next',
      ask: { mode: 'calculate', projectId: 'p1' },
    });
    const { messages } = await threads.detail('u1', 't1');
    expect(messages.map((m) => [m.content, m.ask, m.questionFilters])).toEqual([
      ['question', undefined, undefined],
      ['answer', undefined, undefined],
      ['stream_failed', undefined, undefined],
      ['next', { mode: 'calculate', projectId: 'p1' }, undefined],
    ]);

    const fresh = source(join(dir, 'fresh.db'), THROUGH);
    await fresh.initialize();
    try {
      await fresh.runMigrations({ transaction: 'each' });
      expect(await schema(ds)).toEqual(await schema(fresh));
    } finally {
      await fresh.destroy();
    }
  });

  it('down() removes the two columns, keeps the messages, and up() runs again', async () => {
    const before = await schema(ds);
    await ds.runMigrations({ transaction: 'each' });
    const after = await schema(ds);
    await ds.undoLastMigration({ transaction: 'each' });

    expect(await schema(ds)).toEqual(before);
    expect(await ds.query(`SELECT "id", "content" FROM "messages" ORDER BY "id"`)).toEqual([
      { id: 'm1', content: 'question' },
      { id: 'm2', content: 'answer' },
      { id: 'm3', content: 'stream_failed' },
    ]);

    await ds.runMigrations({ transaction: 'each' });
    expect(await schema(ds)).toEqual(after);
  });
});
