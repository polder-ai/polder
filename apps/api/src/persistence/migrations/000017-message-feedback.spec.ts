/**
 * Migration 000017 (ratings of answers, #299): a database filled before it keeps every message
 * and ends with the same schema as a fresh one; questions without recorded options are marked,
 * which every reader but the feedback one ignores, and questions asked later are not; `down()`
 * drops the table and the marks only, and `up()` runs again after it.
 */

import { ConfigService } from '@nestjs/config';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { DataSource, MigrationInterface } from 'typeorm';

import { ThreadsService } from '../../threads/threads.service';
import { MIGRATIONS } from '../data-source-options';
import { MessageFeedbackEntity } from '../entities/message-feedback.entity';
import { MessageEntity } from '../entities/message.entity';
import { ThreadEntity } from '../entities/thread.entity';

import { MessageAskOptions0000161700000000000 } from './000016-message-ask-options';
import { MessageFeedback0000171700000000000, UNRECORDED_ASK } from './000017-message-feedback';

type MigrationClass = new () => MigrationInterface;

const ALL = [...MIGRATIONS] as unknown as MigrationClass[];
const BEFORE = ALL.slice(0, ALL.indexOf(MessageFeedback0000171700000000000));
const THROUGH = ALL.slice(0, ALL.indexOf(MessageFeedback0000171700000000000) + 1);
const PICKED = '{"picks":["jira"]}';

function source(file: string, migrations: MigrationClass[]): DataSource {
  return new DataSource({
    type: 'better-sqlite3',
    database: file,
    entities: [ThreadEntity, MessageEntity, MessageFeedbackEntity],
    migrations,
    synchronize: false,
    logging: false,
  });
}

async function schema(ds: DataSource): Promise<unknown[]> {
  return ds.query(
    `SELECT "type", "name", "tbl_name", "sql" FROM "sqlite_master" ORDER BY "type", "name"`,
  );
}

const asks = async (ds: DataSource): Promise<string[]> =>
  (await ds.query(`SELECT "ask" FROM "messages" ORDER BY "created_at"`)).map(
    (row: { ask: string }) => row.ask,
  );

describe('migration 000017 message feedback', () => {
  let dir: string;
  let ds: DataSource;

  beforeEach(async () => {
    dir = mkdtempSync(join(tmpdir(), 'polder-m17-'));
    ds = source(join(dir, 'threads.db'), BEFORE);
    await ds.initialize();
    await ds.runMigrations({ transaction: 'each' });
    await ds.query(`INSERT INTO "users" ("id", "created_at", "last_seen_at") VALUES ('u1', 1, 2)`);
    await ds.query(
      `INSERT INTO "threads" ("id", "user_id", "title", "created_at", "updated_at", "message_count")
       VALUES ('t1', 'u1', 'Title', 1, 2, 3)`,
    );
    for (const [id, role, ask, at] of [
      ['m1', 'user', '', 3],
      ['m2', 'assistant', '', 4],
      ['m3', 'user', PICKED, 5],
    ]) {
      await ds.query(
        `INSERT INTO "messages" ("id", "thread_id", "role", "content", "mode", "ask", "created_at")
         VALUES (?, 't1', ?, 'text', 'local', ?, ?)`,
        [id, role, ask, at],
      );
    }
    await ds.destroy();
    ds = source(join(dir, 'threads.db'), THROUGH);
    await ds.initialize();
  });
  afterEach(async () => {
    if (ds.isInitialized) await ds.destroy();
    rmSync(dir, { recursive: true, force: true });
  });

  it('follows 000016 in the chain the app runs', () => {
    expect(BEFORE[BEFORE.length - 1]).toBe(MessageAskOptions0000161700000000000);
  });

  it('marks the old questions, keeps the messages, and matches a fresh database', async () => {
    const applied = await ds.runMigrations({ transaction: 'each' });
    expect(applied.map((m) => m.name)).toEqual(['MessageFeedback0000171700000000000']);

    const threads = new ThreadsService(
      { get: () => undefined } as unknown as ConfigService,
      ds.getRepository(ThreadEntity),
      ds.getRepository(MessageEntity),
    );
    await threads.persistMessage({ threadId: 't1', role: 'user', content: 'next' });
    expect(await asks(ds)).toEqual([UNRECORDED_ASK, '', PICKED, '']);
    const { messages } = await threads.detail('u1', 't1');
    expect(messages.map((m) => m.ask)).toEqual([
      undefined,
      undefined,
      { picks: ['jira'] },
      undefined,
    ]);
    expect(await ds.getRepository(MessageFeedbackEntity).find()).toEqual([]);

    const fresh = source(join(dir, 'fresh.db'), THROUGH);
    await fresh.initialize();
    try {
      await fresh.runMigrations({ transaction: 'each' });
      expect(await schema(ds)).toEqual(await schema(fresh));
    } finally {
      await fresh.destroy();
    }
  });

  it('allows one rating per message, and any number of pruned ones', async () => {
    await ds.runMigrations({ transaction: 'each' });
    const insert = (id: string, messageId: string | null): Promise<unknown> =>
      ds.query(
        `INSERT INTO "message_feedback"
           ("id", "message_id", "thread_id", "user_id", "rating", "created_at", "updated_at")
         VALUES (?, ?, '', '', 'up', 1, 1)`,
        [id, messageId],
      );
    await insert('f1', 'm2');
    await expect(insert('f2', 'm2')).rejects.toThrow(/UNIQUE/);
    await insert('f3', null);
    await insert('f4', null);
  });

  it('down() drops the table and the marks, and up() runs again', async () => {
    const before = await schema(ds);
    await ds.runMigrations({ transaction: 'each' });
    const after = await schema(ds);
    await ds.undoLastMigration({ transaction: 'each' });
    expect(await schema(ds)).toEqual(before);
    expect(await asks(ds)).toEqual(['', '', PICKED]);
    await ds.runMigrations({ transaction: 'each' });
    expect(await schema(ds)).toEqual(after);
  });
});
