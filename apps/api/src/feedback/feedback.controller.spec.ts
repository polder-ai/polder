/**
 * Ratings of answers over HTTP (#299, ADR 0031), with the real settings, threads and guards on an
 * in-memory database. The rules this file holds the gateway to:
 *
 *   - off by default, and every route is then a 404, except taking the own rating back;
 *   - a rating is its user's own: another user gets a 404, and the thread shows it to its owner;
 *   - an administrator sees shared ratings only, without a user, thread, message or time of day,
 *     and nobody else sees them at all (403);
 *   - an answer from a project, a calculation, the chat's own files, or an unknown origin cannot
 *     be shared;
 *   - a deleted chat takes its ratings along; a pruned one leaves shared snapshots of nobody.
 */

import { randomUUID } from 'node:crypto';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';

import { type INestApplication, Logger } from '@nestjs/common';
import { ConfigModule } from '@nestjs/config';
import { Test } from '@nestjs/testing';
import type {
  FeedbackItem,
  FeedbackListResponse,
  MessageFeedback,
  StoredAsk,
} from '@polder-ai/shared-types';
import cookieParser from 'cookie-parser';
import type { NextFunction, Request, Response } from 'express';
import request from 'supertest';
import type { DataSource } from 'typeorm';

import { ADMIN_COOKIE, ADMIN_TOKEN, AdminSessionService } from '../admin/admin-session.service';
import type { AdminToken } from '../admin/admin-token';
import { MessageFeedbackEntity } from '../persistence/entities/message-feedback.entity';
import { MessageEntity } from '../persistence/entities/message.entity';
import { ProjectEntity } from '../persistence/entities/project.entity';
import { UserEntity } from '../persistence/entities/user.entity';
import { UNRECORDED_ASK } from '../persistence/migrations/000017-message-feedback';
import { PersistenceModule } from '../persistence/persistence.module';
import { createInMemoryDataSource } from '../persistence/test-utils';
import { SettingsModule } from '../settings/settings.module';
import { SettingsService } from '../settings/settings.service';
import { TEST_ACTOR, testConfig } from '../settings/settings.test-utils';
import { ThreadRelevanceService } from '../threads/thread-relevance.service';
import { ThreadsModule } from '../threads/threads.module';
import { ThreadsService } from '../threads/threads.service';

import { FEEDBACK_MAX_ITEMS } from './feedback.dto';
import { FeedbackModule } from './feedback.module';

const TOKEN: AdminToken = { value: 'k'.repeat(43), source: 'file', path: null };
const HOST = '127.0.0.1:3000';
const DAY_MS = 86_400_000;
const EXPORT_FIXTURE = join(__dirname, '../../../../tools/tests/fixtures/feedback-export.json');

/** One stored turn: what the question and its answer hold besides their text. */
interface Turn {
  question?: string;
  ask?: StoredAsk;
  /** `source` and `title` of the snippets; all of them are cited unless `cited` says otherwise. */
  snippets?: { source: string; title: string }[];
  cited?: number[];
  at?: number;
}

describe('feedback HTTP API (#299)', () => {
  let app: INestApplication;
  let ds: DataSource;
  let threads: ThreadsService;

  async function start(raw: Record<string, unknown> = { feedback: { enabled: true } }) {
    jest.spyOn(Logger.prototype, 'warn').mockImplementation(() => undefined);
    jest.spyOn(Logger.prototype, 'log').mockImplementation(() => undefined);
    const config = testConfig(raw);
    ds = await createInMemoryDataSource();
    for (const id of ['ann', 'ben']) {
      await ds.getRepository(UserEntity).insert({ id, createdAt: 1, lastSeenAt: 1 });
    }
    const moduleRef = await Test.createTestingModule({
      imports: [
        ConfigModule.forRoot({ isGlobal: true, ignoreEnvFile: true, load: [() => config] }),
        PersistenceModule.forTesting(ds),
        SettingsModule,
        ThreadsModule,
        FeedbackModule,
      ],
    })
      .overrideProvider(ADMIN_TOKEN)
      .useValue(TOKEN)
      .overrideProvider(ThreadRelevanceService)
      .useValue({})
      .compile();
    app = moduleRef.createNestApplication({ logger: false });
    app.use(cookieParser());
    app.use((req: Request & { userId?: string }, _res: Response, next: NextFunction) => {
      req.userId = req.header('x-test-user') ?? 'ann';
      next();
    });
    await app.init();
    threads = app.get(ThreadsService);
  }

  afterEach(async () => {
    jest.restoreAllMocks();
    await app?.close();
    if (ds?.isInitialized) await ds.destroy();
  });

  const http = () => request(app.getHttpServer() as Parameters<typeof request>[0]);
  const admin = () => `${ADMIN_COOKIE}=${app.get(AdminSessionService).issue()}`;

  /** Stores a turn in `threadId` (a new thread of `userId` without one) and returns its ids. */
  async function turn(
    options: Turn = {},
    userId = 'ann',
    threadId?: string,
  ): Promise<{ threadId: string; messageId: string; url: string }> {
    const thread = threadId ?? (await threads.create(userId, 'Chat')).id;
    const snippets = (options.snippets ?? []).map((s, i) => ({
      id: `s-${i}`,
      url: '',
      score: 1,
      text: 'SECRET SNIPPET TEXT',
      metadata: {},
      ...s,
    }));
    const question = await threads.persistMessage({
      threadId: thread,
      role: 'user',
      content: options.question ?? 'How many days of leave do I have?',
      ask: options.ask,
    });
    const answer = await threads.persistMessage({
      threadId: thread,
      role: 'assistant',
      content: 'SECRET ANSWER TEXT',
      snippets,
      citations: (options.cited ?? snippets.map((_, i) => i)).map((i) => ({
        snippetId: `s-${i}`,
        positions: [0],
      })),
    });
    const at = options.at ?? Date.now();
    const messages = ds.getRepository(MessageEntity);
    await messages.update({ id: question.id }, { createdAt: at });
    await messages.update({ id: answer.id }, { createdAt: at + 1 });
    return {
      threadId: thread,
      messageId: answer.id,
      url: `/api/threads/${thread}/messages/${answer.id}/feedback`,
    };
  }

  const put = (url: string, body: object, user = 'ann') =>
    http().put(url).set('Host', HOST).set('x-test-user', user).send(body);
  const list = async (): Promise<FeedbackItem[]> => {
    const res = await http().get('/api/feedback').set('Host', HOST).set('Cookie', admin());
    expect(res.status).toBe(200);
    return res.body.items as FeedbackItem[];
  };
  const stored = () => ds.getRepository(MessageFeedbackEntity).find();
  const ownRatings = async (threadId: string, user = 'ann') =>
    (await threads.detail(user, threadId)).messages.map((m) => m.feedback);

  const DOCS = [
    { source: 'filesystem', title: 'handbook.md' },
    { source: 'confluence', title: 'Leave policy' },
  ];

  describe('off (the default)', () => {
    it('answers 404 feedback_disabled on every other route, to an administrator too', async () => {
      await start({});
      const { url, threadId } = await turn();
      const answers = [
        await put(url, { rating: 'up', shared: false }),
        await http().get('/api/feedback').set('Host', HOST).set('Cookie', admin()),
        await http().get('/api/feedback').set('Host', HOST),
        await http().post('/api/feedback/export').set('Host', HOST).set('Cookie', admin()).send({}),
        await http().delete('/api/feedback/x').set('Host', HOST).set('Cookie', admin()),
      ];
      for (const res of answers) {
        expect([res.status, res.body.code]).toEqual([404, 'feedback_disabled']);
      }
      expect(await stored()).toEqual([]);
      expect(await ownRatings(threadId)).toEqual([undefined, undefined]);
    });

    it('lets a user take the own rating back, and nothing else', async () => {
      await start();
      const { url, threadId } = await turn({ snippets: DOCS });
      const other = await turn();
      const at = (t: string, m: string) => `/api/threads/${t}/messages/${m}/feedback`;
      const [question] = (await threads.detail('ann', threadId)).messages;
      await put(url, { rating: 'up', shared: true });
      await app.get(SettingsService).update({ 'feedback.enabled': 'false' }, TEST_ACTOR);

      const remove = (path: string, user = 'ann') =>
        http().delete(path).set('Host', HOST).set('x-test-user', user);
      for (const res of [
        await remove(url, 'ben'),
        await remove(at(threadId, question.id)),
        await remove(at(threadId, randomUUID())),
        await remove(at(threadId, other.messageId)),
      ]) {
        expect([res.status, res.body.code]).toEqual([404, 'feedback_message_not_found']);
      }
      expect(await stored()).toHaveLength(1);
      expect((await remove(url)).status).toBe(204);
      expect(await stored()).toEqual([]);
    });

    it('still shows the user what is shared, to take it back, and no private rating', async () => {
      await start();
      const { url, threadId } = await turn({ snippets: DOCS });
      const off = () =>
        app.get(SettingsService).update({ 'feedback.enabled': 'false' }, TEST_ACTOR);
      await put(url, { rating: 'down', reason: 'wrong', shared: true });
      await off();
      // No preview: that is for sharing, which is off.
      expect((await ownRatings(threadId))[1]).toEqual({
        rating: 'down',
        reason: 'wrong',
        shared: true,
      });
      await http().delete(url).set('Host', HOST).set('x-test-user', 'ann').expect(204);
      expect(await ownRatings(threadId)).toEqual([undefined, undefined]);
    });

    it('follows the runtime setting at once, and shows no private rating while it is off', async () => {
      await start({});
      const { url, threadId } = await turn();
      const settings = app.get(SettingsService);
      await settings.update({ 'feedback.enabled': 'true' }, TEST_ACTOR);
      expect((await put(url, { rating: 'up', shared: false })).status).toBe(200);
      expect((await ownRatings(threadId))[1]).toMatchObject({ rating: 'up' });
      await settings.update({ 'feedback.enabled': 'false' }, TEST_ACTOR);
      expect((await ownRatings(threadId))[1]).toBeUndefined();
      expect((await put(url, { rating: 'down', shared: false })).status).toBe(404);
    });
  });

  describe('the user’s own rating', () => {
    it('is private until it is shared, comes back with the thread, and can be taken back', async () => {
      await start();
      const { url, threadId } = await turn({ snippets: DOCS });

      const rated = await put(url, { rating: 'down', reason: 'incomplete', shared: false });
      expect(rated.status).toBe(200);
      const own: MessageFeedback = {
        rating: 'down',
        reason: 'incomplete',
        shared: false,
        // What sharing it would give away, for the user to read first.
        preview: {
          question: 'How many days of leave do I have?',
          citedTitles: ['handbook.md', 'Leave policy'],
        },
      };
      expect(rated.body).toEqual(own);
      expect(await ownRatings(threadId)).toEqual([undefined, own]);
      expect(await list()).toEqual([]);
      // Not only filtered: the row of a private rating holds no question and no title.
      expect((await stored()).map((r) => r.snapshot)).toEqual(['']);

      await put(url, { rating: 'down', reason: 'incomplete', shared: true });
      expect(await list()).toHaveLength(1);

      await put(url, { rating: 'up', shared: false });
      expect(await list()).toEqual([]);
      expect((await stored()).map((r) => [r.rating, r.reason, r.snapshot])).toEqual([
        ['up', '', ''],
      ]);

      await put(url, { rating: 'up', shared: true });
      expect((await http().delete(url).set('Host', HOST)).status).toBe(204);
      expect(await list()).toEqual([]);
      expect(await stored()).toEqual([]);
    });

    it('is refused for a message that is not the caller’s stored answer', async () => {
      await start();
      const { url, threadId, messageId } = await turn({ snippets: DOCS });
      const other = await turn();
      const [question] = (await threads.detail('ann', threadId)).messages;
      await put(url, { rating: 'up', shared: false });
      const body = { rating: 'down', shared: true };
      const at = (t: string, m: string) => `/api/threads/${t}/messages/${m}/feedback`;
      for (const res of [
        await put(url, body, 'ben'),
        await http().delete(url).set('Host', HOST).set('x-test-user', 'ben'),
        await put(at(threadId, question.id), body),
        await put(at(threadId, randomUUID()), body),
        await put(at(other.threadId, messageId), body),
        // What an incognito chat would have to send: it has no thread and no stored message.
        await put(at('incognito', randomUUID()), body),
      ]) {
        expect([res.status, res.body.code]).toEqual([404, 'feedback_message_not_found']);
      }
      expect((await stored()).map((r) => [r.userId, r.rating])).toEqual([['ann', 'up']]);
    });

    it.each([
      [{ rating: 'good', shared: false }, 'rating'],
      [{ rating: 'down', reason: 'because', shared: false }, 'reason'],
      [{ rating: 'up', reason: 'wrong', shared: false }, 'reason'],
      // Sharing is never a default.
      [{ rating: 'up' }, 'shared'],
      [{ rating: 'up', shared: 'true' }, 'shared'],
      // No free text, whatever a client calls it.
      [{ rating: 'down', shared: false, comment: 'Jan says no' }, 'body'],
      [[], 'body'],
    ])('refuses %j', async (body, field) => {
      await start();
      const { url } = await turn();
      const res = await put(url, body);
      expect([res.status, res.body.code, res.body.field]).toEqual([400, 'invalid_request', field]);
      expect(JSON.stringify(res.body)).not.toContain('Jan');
      expect(await stored()).toEqual([]);
    });
  });

  describe('what may be shared', () => {
    const project = (threadId: string, createdAt: number) =>
      ds.getRepository(ProjectEntity).insert({
        id: randomUUID(),
        userId: 'ann',
        name: 'Chat files',
        createdAt,
        updatedAt: createdAt,
        inbox: false,
        threadId,
      });
    const AT = 1_000_000;

    /** Rates `url` privately (always allowed) and then tries to share it. */
    async function expectPrivate(url: string, threadId: string): Promise<void> {
      const rated = await put(url, { rating: 'down', shared: false });
      expect([rated.status, rated.body.preview]).toEqual([200, undefined]);
      const res = await put(url, { rating: 'down', shared: true });
      expect([res.status, res.body.code, res.body.field]).toEqual([
        400,
        'invalid_request',
        'shared',
      ]);
      expect((await ownRatings(threadId)).at(-1)).toEqual({
        rating: 'down',
        shared: false,
      });
      expect(await list()).toEqual([]);
    }

    it.each<[string, Turn]>([
      ['of a project', { ask: { projectId: 'p-1' }, snippets: DOCS }],
      ['of a project, without any source', { ask: { projectId: 'p-1' } }],
      ['of a calculation', { ask: { mode: 'calculate', projectId: 'p-1' } }],
      ['of the chat’s own files, picked', { ask: { picks: ['conversation'] } }],
      ['of a pick next to the chat’s files', { ask: { picks: ['jira', 'conversation'] } }],
      ['with a project snippet', { snippets: [{ source: 'project', title: 'Contract.pdf' }] }],
      [
        'with an uncited snippet of the chat’s files',
        { snippets: [...DOCS, { source: 'conversation', title: 'Payslip.pdf' }], cited: [0] },
      ],
      ['with a citation whose snippet was purged', { snippets: DOCS, cited: [0, 7] }],
    ])('never an answer %s', async (_what, options) => {
      await start();
      const { url, threadId } = await turn(options);
      await expectPrivate(url, threadId);
    });

    it.each([
      ['options that were never recorded', UNRECORDED_ASK],
      ['options that do not parse', '{'],
      ['an option of a later version', '{"notebookId":"n-1"}'],
    ])('never an answer to a question with %s', async (_what, ask) => {
      await start();
      const { url, threadId } = await turn({ snippets: DOCS });
      await ds.getRepository(MessageEntity).update({ threadId, role: 'user' }, { ask });
      await expectPrivate(url, threadId);
    });

    it('never an answer given while its chat had files, whatever it cites', async () => {
      await start();
      const before = await turn({ snippets: DOCS, at: AT });
      await project(before.threadId, AT + 10);
      const after = await turn({ snippets: DOCS, at: AT + 20 }, 'ann', before.threadId);
      await expectPrivate(after.url, after.threadId);
      // The answer from before the first file is not about it.
      expect((await put(before.url, { rating: 'up', shared: true })).status).toBe(200);
    });

    it('never an answer after a stopped question of a project', async () => {
      await start();
      const { id } = await threads.create('ann', 'Chat');
      const asked = await threads.persistMessage({
        threadId: id,
        role: 'user',
        content: 'stopped',
        ask: { projectId: 'p-1' },
      });
      await ds.getRepository(MessageEntity).update({ id: asked.id }, { createdAt: AT - 1 });
      const { url } = await turn({ snippets: DOCS, at: AT }, 'ann', id);
      await expectPrivate(url, id);
    });
  });

  describe('a follow-up question', () => {
    it.each<[string, Turn]>([
      ['a question of a project', { ask: { projectId: 'p-1' } }],
      ['an answer from a private file', { snippets: [{ source: 'project', title: 'Pay.pdf' }] }],
      ['an answer whose source was purged', { cited: [7] }],
      ['a question with unknown options', { ask: { notebookId: 'n-1' } as StoredAsk }],
    ])('is never shared after %s, however many turns later', async (_what, options) => {
      await start();
      const AT = 1_000_000;
      const before = await turn({ snippets: DOCS, at: AT });
      const chat = before.threadId;
      await turn({ ...options, at: AT + 10 }, 'ann', chat);
      for (const at of [AT + 20, AT + 30]) {
        const later = await turn({ snippets: DOCS, at }, 'ann', chat);
        const rated = await put(later.url, { rating: 'down', shared: false });
        expect([rated.status, rated.body.preview]).toEqual([200, undefined]);
        const res = await put(later.url, { rating: 'down', shared: true });
        expect([res.status, res.body.field]).toEqual([400, 'shared']);
      }
      expect(await list()).toEqual([]);
      // The answer from before the private turn is not about it.
      expect((await put(before.url, { rating: 'up', shared: true })).status).toBe(200);
    });

    it('is shared after turns that can be shared', async () => {
      await start();
      const first = await turn({ snippets: DOCS, at: 1_000_000 });
      const next = await turn(
        { question: 'And for part-timers?', at: 1_000_010 },
        'ann',
        first.threadId,
      );
      expect((await put(next.url, { rating: 'up', shared: true })).status).toBe(200);
      expect((await list()).map((item) => item.question)).toEqual(['And for part-timers?']);
    });
  });

  describe('what an administrator sees', () => {
    it('is the question, the cited titles and the day, and nothing that names the user', async () => {
      await start();
      const { url, threadId, messageId } = await turn({
        snippets: [...DOCS, DOCS[0], { source: 'jira', title: 'Not cited' }],
        cited: [0, 1, 2],
      });
      await put(url, { rating: 'down', reason: 'wrong', shared: true });
      const res = await http().get('/api/feedback').set('Host', HOST).set('Cookie', admin());
      expect(res.headers['cache-control']).toBe('no-store');
      const [item] = res.body.items as FeedbackItem[];
      expect(item).toEqual({
        id: expect.any(String),
        rating: 'down',
        reason: 'wrong',
        question: 'How many days of leave do I have?',
        citedTitles: ['handbook.md', 'Leave policy'],
        sources: ['filesystem', 'confluence'],
        createdAt: expect.stringMatching(/^\d{4}-\d\d-\d\dT00:00:00\.000Z$/),
      });
      for (const secret of ['ann', threadId, messageId, 'SECRET', 'Not cited']) {
        expect(res.text).not.toContain(secret);
      }
    });

    it('orders by day, and within a day not by time', async () => {
      await start();
      const day = 20_000 * DAY_MS;
      for (const [id, at] of [
        ['c', day + 1],
        ['a', day + 2],
        ['b', day + DAY_MS],
      ] as const) {
        const { url, messageId } = await turn();
        await put(url, { rating: 'up', shared: true });
        await ds.getRepository(MessageFeedbackEntity).update({ messageId }, { id, createdAt: at });
      }
      expect((await list()).map((item) => item.id)).toEqual(['b', 'a', 'c']);
    });

    it('comes in pages that reach every shared rating once, also when one goes meanwhile', async () => {
      await start();
      const day = 20_000 * DAY_MS;
      const count = 2 * FEEDBACK_MAX_ITEMS + 3;
      const snapshot = JSON.stringify({ question: 'Q', citedTitles: [], sources: [], picks: [] });
      const row = (i: number, over: object = {}) => ({
        id: `r-${String((i * 7) % count).padStart(4, '0')}`,
        messageId: `m-${i}`,
        threadId: 't',
        userId: 'ann',
        rating: 'up' as const,
        shared: 1,
        snapshot,
        // Three days; the time within a day follows neither the id nor the page.
        createdAt: day + (i % 3) * DAY_MS + i,
        updatedAt: 0,
        ...over,
      });
      const rows = ds.getRepository(MessageFeedbackEntity);
      await rows.save(
        Array.from({ length: count }, (_, i) => row(i)),
        { chunk: 50 },
      );
      await rows.save(row(count, { id: 'r-private', shared: 0, snapshot: '' }));
      const page = async (cursor?: string): Promise<FeedbackListResponse> => {
        const res = await http()
          .get('/api/feedback')
          .query(cursor === undefined ? {} : { cursor })
          .set('Host', HOST)
          .set('Cookie', admin());
        expect(res.status).toBe(200);
        return res.body as FeedbackListResponse;
      };

      const first = await page();
      // The one the cursor names is withdrawn before the next page is asked for.
      await rows.update({ id: first.items.at(-1)!.id }, { shared: 0, snapshot: '' });
      const second = await page(first.nextCursor!);
      const third = await page(second.nextCursor!);
      expect([first, second, third].map((p) => p.items.length)).toEqual([500, 500, 3]);
      expect(third.nextCursor).toBeNull();
      const all = [first, second, third].flatMap((p) => p.items);
      expect(new Set(all.map((item) => item.id)).size).toBe(count);
      const order = all.map((item) => [item.createdAt, item.id] as const);
      expect(order).toEqual(
        [...order].sort((a, b) => b[0].localeCompare(a[0]) || a[1].localeCompare(b[1])),
      );
    });

    it.each(['x', 'MXx8', '%00', 'a'.repeat(300)])('refuses the cursor %j', async (cursor) => {
      await start();
      const res = await http()
        .get(`/api/feedback?cursor=${cursor}`)
        .set('Host', HOST)
        .set('Cookie', admin());
      expect([res.status, res.body.code, res.body.field]).toEqual([
        400,
        'invalid_request',
        'cursor',
      ]);
    });

    it('is for administrators only', async () => {
      await start();
      for (const res of [
        await http().get('/api/feedback').set('Host', HOST),
        await http().post('/api/feedback/export').set('Host', HOST).send({ items: [] }),
        await http().delete('/api/feedback/x').set('Host', HOST),
      ]) {
        expect([res.status, res.body.code]).toEqual([403, 'admin_required']);
      }
      const foreign = await http()
        .get('/api/feedback')
        .set('Host', HOST)
        .set('Origin', 'https://evil.example')
        .set('Cookie', admin());
      expect(foreign.status).toBe(403);
    });

    it('can be removed; the user keeps the rating, no longer shared', async () => {
      await start();
      const { url, threadId } = await turn();
      await put(url, { rating: 'up', shared: true });
      const [{ id }] = await list();
      const res = await http()
        .delete(`/api/feedback/${id}`)
        .set('Host', HOST)
        .set('Cookie', admin());
      expect(res.status).toBe(204);
      expect(await list()).toEqual([]);
      expect((await stored()).map((r) => r.snapshot)).toEqual(['']);
      expect((await ownRatings(threadId))[1]).toMatchObject({ rating: 'up', shared: false });
    });
  });

  describe('the export', () => {
    const exportOf = (items: object[]) =>
      http().post('/api/feedback/export').set('Host', HOST).set('Cookie', admin()).send({ items });

    /** Shares a turn and gives its row a known id. */
    async function shared(id: string, options: Turn): Promise<void> {
      const { url, messageId } = await turn(options);
      expect((await put(url, { rating: 'up', shared: true })).status).toBe(200);
      await ds.getRepository(MessageFeedbackEntity).update({ messageId }, { id });
    }

    it('is a question set of tools/eval_citations.py (its test loads the same file)', async () => {
      await start();
      await shared('item-up', {
        question: 'How many days in advance do I request leave?',
        snippets: DOCS,
      });
      await shared('item-picked', {
        question: 'Which issues block the release?',
        ask: { picks: ['jira'] },
        snippets: [{ source: 'jira', title: 'PORTAL-12 Release checklist' }],
      });
      await shared('item-down', { question: 'What does the canteen cost?' });
      const res = await exportOf([
        { id: 'item-up', expected: ['Leave policy', ' handbook.md ', ''] },
        { id: 'item-picked', expected: ['PORTAL-12 Release checklist'], expect: 'answer' },
        { id: 'item-down', expect: 'abstain' },
      ]);
      expect(res.status).toBe(200);
      expect(res.headers['cache-control']).toBe('no-store');
      expect(res.body).toEqual(JSON.parse(readFileSync(EXPORT_FIXTURE, 'utf8')));
    });

    it('refuses a rating that is not shared (any more), and gives nothing away', async () => {
      await start();
      await shared('gone', { question: 'withdrawn question' });
      await ds.getRepository(MessageFeedbackEntity).update({ id: 'gone' }, { shared: 0 });
      await shared('there', {});
      const res = await exportOf([{ id: 'there' }, { id: 'gone' }]);
      expect([res.status, res.body.field]).toEqual([400, 'items[1].id']);
      expect(res.text).not.toContain('withdrawn');
    });

    it.each<[object[], string]>([
      [[], 'items'],
      [[{ id: 'x' }, { id: 'x' }], 'items[1].id'],
      [[{ id: 'x', expect: 'maybe' }], 'items[0].expect'],
      [[{ id: 'x', expect: 'abstain', expected: ['a'] }], 'items[0].expected'],
      [[{ id: 'x', expected: 'a' }], 'items[0].expected'],
      [[{ id: 'x', question: 'my own' }], 'items[0]'],
    ])('refuses %j', async (items, field) => {
      await start();
      const res = await exportOf(items);
      expect([res.status, res.body.code, res.body.field]).toEqual([400, 'invalid_request', field]);
    });
  });

  describe('the life of a chat', () => {
    it('a deleted chat takes its ratings along, shared or not, also while feedback is off', async () => {
      await start();
      const one = await turn();
      const two = await turn({}, 'ann', one.threadId);
      const other = await turn();
      await put(one.url, { rating: 'up', shared: true });
      await put(two.url, { rating: 'up', shared: false });
      await put(other.url, { rating: 'up', shared: true });
      await app.get(SettingsService).update({ 'feedback.enabled': 'false' }, TEST_ACTOR);
      await threads.remove('ann', one.threadId);
      expect((await stored()).map((r) => r.messageId)).toEqual([other.messageId]);
    });

    it('a chat that could not be deleted keeps its ratings', async () => {
      await start();
      const { url, threadId } = await turn();
      await put(url, { rating: 'up', shared: true });
      const before = await stored();
      threads.onRemoval({
        remove: () => Promise.reject(new Error('agent down')),
        afterPrune: () => Promise.resolve(),
      });
      await expect(threads.remove('ann', threadId)).rejects.toThrow('agent down');
      expect(await stored()).toEqual(before);
    });

    it('a pruned chat leaves only its shared snapshots, of nobody', async () => {
      await start({ feedback: { enabled: true }, threads: { lastN: 1 } });
      const old = await turn({ snippets: DOCS });
      const second = await turn({}, 'ann', old.threadId);
      await put(old.url, { rating: 'down', shared: true });
      await put(second.url, { rating: 'up', shared: false });
      await new Promise((resolve) => setTimeout(resolve, 5));
      await threads.create('ann', 'Newer');
      await expect(threads.getOwned('ann', old.threadId)).rejects.toThrow();
      // The clean-up runs in the background.
      for (let i = 0; i < 50 && (await stored()).length > 1; i++) {
        await new Promise((resolve) => setTimeout(resolve, 10));
      }
      await new Promise((resolve) => setTimeout(resolve, 20));
      expect((await stored()).map((r) => [r.userId, r.threadId, r.messageId, r.shared])).toEqual([
        ['', '', null, 1],
      ]);
      const [item] = await list();
      expect(item.citedTitles).toEqual(['handbook.md', 'Leave policy']);
      // Nobody is left to take it back, so an administrator can.
      await http().delete(`/api/feedback/${item.id}`).set('Host', HOST).set('Cookie', admin());
      expect(await stored()).toEqual([]);
    });
  });
});
