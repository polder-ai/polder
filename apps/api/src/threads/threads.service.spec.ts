/**
 * Unit tests for ThreadsService against an in-memory SQLite DataSource.
 * Covers create/list/rename/delete, ownership filtering and auto-prune, the
 * removal listeners (#413: a delete waits for them and stops when one fails, a
 * prune tells them afterwards and ignores their failure), and the snippet
 * purge for `project` and `conversation` snippets.
 */

import { ConfigService } from '@nestjs/config';
import { Logger, NotFoundException, ServiceUnavailableException } from '@nestjs/common';
import type { QuestionFilter, Snippet } from '@polder-ai/shared-types';
import { DataSource } from 'typeorm';

import { storedAsk, type ThreadRemovalListener, ThreadsService } from './threads.service';
import { createInMemoryDataSource } from '../persistence/test-utils';
import { UserEntity } from '../persistence/entities/user.entity';
import { ThreadEntity } from '../persistence/entities/thread.entity';
import { MessageEntity } from '../persistence/entities/message.entity';

function buildSvc(ds: DataSource, lastN = 5): { svc: ThreadsService } {
  const cfg = {
    get: (key: string) =>
      key === 'threads'
        ? {
            databasePath: ':memory:',
            lastN,
            followupContextTurns: 1,
            autoTitleMaxChars: 60,
          }
        : undefined,
  } as unknown as ConfigService;
  const svc = new ThreadsService(
    cfg,
    ds.getRepository(ThreadEntity),
    ds.getRepository(MessageEntity),
  );
  return { svc };
}

async function seedUser(ds: DataSource, id: string): Promise<void> {
  await ds.getRepository(UserEntity).insert({ id, createdAt: Date.now(), lastSeenAt: Date.now() });
}

describe('ThreadsService', () => {
  let ds: DataSource;
  beforeEach(async () => {
    ds = await createInMemoryDataSource();
    await seedUser(ds, 'user-a');
    await seedUser(ds, 'user-b');
  });
  afterEach(async () => {
    await ds.destroy();
  });

  it('create + list returns the thread under the right user only', async () => {
    const { svc } = buildSvc(ds);
    const tA = await svc.create('user-a', 'first');
    await svc.create('user-b', 'other');

    const aList = await svc.list('user-a');
    expect(aList).toHaveLength(1);
    expect(aList[0].id).toBe(tA.id);
    expect(aList[0].title).toBe('first');

    const bList = await svc.list('user-b');
    expect(bList).toHaveLength(1);
    expect(bList[0].title).toBe('other');
  });

  it('rename updates title and bumps updatedAt', async () => {
    const { svc } = buildSvc(ds);
    const t = await svc.create('user-a', 'old');
    const before = t.updatedAt;
    await new Promise((r) => setTimeout(r, 5));
    const renamed = await svc.rename('user-a', t.id, 'new');
    expect(renamed.title).toBe('new');
    expect(renamed.updatedAt).toBeGreaterThanOrEqual(before);
  });

  it('user A cannot see, rename or delete user B threads', async () => {
    const { svc } = buildSvc(ds);
    const tB = await svc.create('user-b', 'private');
    await expect(svc.detail('user-a', tB.id)).rejects.toBeInstanceOf(NotFoundException);
    await expect(svc.rename('user-a', tB.id, 'x')).rejects.toBeInstanceOf(NotFoundException);
    await expect(svc.remove('user-a', tB.id)).rejects.toBeInstanceOf(NotFoundException);
  });

  it('delete cascades messages', async () => {
    const { svc } = buildSvc(ds);
    const t = await svc.create('user-a');
    await svc.persistMessage({ threadId: t.id, role: 'user', content: 'hi' });
    await svc.remove('user-a', t.id);
    const messages = await ds.getRepository(MessageEntity).find({ where: { threadId: t.id } });
    expect(messages).toHaveLength(0);
  });

  it('shows a thread to its owner without what a failing detail decorator would add (#299)', async () => {
    const warn = jest.spyOn(Logger.prototype, 'warn').mockImplementation(() => undefined);
    const { svc } = buildSvc(ds);
    const t = await svc.create('user-a');
    await svc.persistMessage({ threadId: t.id, role: 'assistant', content: 'a' });
    svc.onDetail(() => Promise.reject(new Error('SECRET')));
    const off = svc.onDetail(async (thread, rows, messages) => {
      expect([thread.id, rows.length]).toEqual([t.id, 1]);
      messages[0].feedback = { rating: 'up', shared: false };
    });
    expect((await svc.detail('user-a', t.id)).messages[0].feedback?.rating).toBe('up');
    expect(JSON.stringify(warn.mock.calls)).not.toContain('SECRET');
    off();
    expect((await svc.detail('user-a', t.id)).messages[0].feedback).toBeUndefined();
    warn.mockRestore();
  });

  it('returns the options of a question and the filters of its answer (#458, #479)', async () => {
    const { svc } = buildSvc(ds);
    const t = await svc.create('user-a');
    const ask = { mode: 'calculate' as const, projectId: 'p-1', picks: ['jira', 'conversation'] };
    const questionFilters: QuestionFilter[] = [
      { source: 'filesystem', applied: true, dateFrom: null, dateTo: null, fileTypes: ['pdf'] },
    ];
    await svc.persistMessage({ threadId: t.id, role: 'user', content: 'q', ask });
    await new Promise((r) => setTimeout(r, 2));
    await svc.persistMessage({
      threadId: t.id,
      role: 'assistant',
      content: 'a',
      questionFilters,
    });

    const { messages } = await svc.detail('user-a', t.id);
    expect(messages[0].ask).toEqual(ask);
    expect('questionFilters' in messages[0]).toBe(false);
    expect(messages[1].questionFilters).toEqual(questionFilters);
    expect('ask' in messages[1]).toBe(false);
  });

  it.each(['{broken', 'null', '[]', '"text"', '{}', '{"mode":"other","projectId":7,"picks":[1]}'])(
    'ignores the stored options and filters %s and still returns the message',
    async (raw) => {
      const { svc } = buildSvc(ds);
      const t = await svc.create('user-a');
      const row = await svc.persistMessage({ threadId: t.id, role: 'user', content: 'q' });
      await ds
        .getRepository(MessageEntity)
        .update({ id: row.id }, { ask: raw, questionFilters: raw });

      const [message] = (await svc.detail('user-a', t.id)).messages;
      expect(message.content).toBe('q');
      expect('ask' in message).toBe(false);
      expect('questionFilters' in message).toBe(false);
    },
  );

  it('storedAsk keeps only what differs from an ordinary question', () => {
    expect(storedAsk({})).toBeUndefined();
    expect(storedAsk({ mode: 'answer', picks: [] })).toBeUndefined();
    expect(storedAsk({ mode: 'calculate', projectId: 'p-1' })).toEqual({
      mode: 'calculate',
      projectId: 'p-1',
    });
    expect(storedAsk({ picks: ['jira'] })).toEqual({ picks: ['jira'] });
  });

  it('auto-prunes oldest threads beyond lastN', async () => {
    const { svc } = buildSvc(ds, 3);
    const created: string[] = [];
    for (let i = 0; i < 4; i++) {
      const t = await svc.create('user-a', `t${i}`);
      created.push(t.id);
      // Force monotonically increasing updatedAt so prune ordering is stable.
      await new Promise((r) => setTimeout(r, 2));
    }
    const list = await svc.list('user-a');
    expect(list).toHaveLength(3);
    // Oldest (created[0]) was pruned.
    expect(list.map((t) => t.id)).not.toContain(created[0]);
  });

  describe('removal listeners (#413)', () => {
    function listener(over: Partial<ThreadRemovalListener> = {}): {
      remove: jest.Mock;
      afterPrune: jest.Mock;
    } {
      return {
        remove: jest.fn(
          over.remove ?? (async (_u: string, _t: string, next: () => Promise<void>) => next()),
        ),
        afterPrune: jest.fn(over.afterPrune ?? (async () => undefined)),
      };
    }

    it('a delete runs the listener while the thread exists; the rows go when it calls next', async () => {
      const { svc } = buildSvc(ds);
      const t = await svc.create('user-a', 'chat');
      await svc.persistMessage({ threadId: t.id, role: 'user', content: 'hi' });
      const seen: number[] = [];
      const count = () => ds.getRepository(ThreadEntity).countBy({ id: t.id });
      const l = listener({
        remove: async (_u, _t, next) => {
          seen.push(await count());
          await next();
          // Still inside the listener (its critical section): the rows are gone.
          seen.push(await count());
        },
      });
      svc.onRemoval(l);
      await svc.remove('user-a', t.id);
      expect(l.remove).toHaveBeenCalledWith('user-a', t.id, expect.any(Function));
      expect(seen).toEqual([1, 0]);
      expect(await ds.getRepository(MessageEntity).countBy({ threadId: t.id })).toBe(0);
      expect(l.afterPrune).not.toHaveBeenCalled();
    });

    it('two listeners nest: the outer one’s next runs the inner one, then the delete', async () => {
      const { svc } = buildSvc(ds);
      const t = await svc.create('user-a', 'chat');
      const order: string[] = [];
      const tracing = (name: string) =>
        listener({
          remove: async (_u, _t, next) => {
            order.push(`${name} in`);
            await next();
            order.push(`${name} out`);
          },
        });
      svc.onRemoval(tracing('a'));
      svc.onRemoval(tracing('b'));
      await svc.remove('user-a', t.id);
      expect(order).toEqual(['a in', 'b in', 'b out', 'a out']);
      expect(await ds.getRepository(ThreadEntity).countBy({ id: t.id })).toBe(0);
    });

    it('a listener that fails stops the delete: thread and messages stay, its error is the answer', async () => {
      const { svc } = buildSvc(ds);
      const t = await svc.create('user-a', 'chat');
      await svc.persistMessage({ threadId: t.id, role: 'user', content: 'hi' });
      svc.onRemoval(
        listener({
          remove: async () => {
            throw new ServiceUnavailableException();
          },
        }),
      );
      await expect(svc.remove('user-a', t.id)).rejects.toBeInstanceOf(ServiceUnavailableException);
      expect(await ds.getRepository(ThreadEntity).countBy({ id: t.id })).toBe(1);
      expect(await ds.getRepository(MessageEntity).countBy({ threadId: t.id })).toBe(1);
    });

    it('another user’s thread is 404 before any listener runs; a removed listener is not called', async () => {
      const { svc } = buildSvc(ds);
      const tB = await svc.create('user-b', 'theirs');
      const l = listener();
      const off = svc.onRemoval(l);
      await expect(svc.remove('user-a', tB.id)).rejects.toBeInstanceOf(NotFoundException);
      off();
      await svc.remove('user-b', tB.id);
      expect(l.remove).not.toHaveBeenCalled();
    });

    it('a prune tells the listeners the pruned ids after the rows are gone; a failure is logged', async () => {
      const warn = jest.spyOn(Logger.prototype, 'warn').mockImplementation(() => undefined);
      try {
        const { svc } = buildSvc(ds, 2);
        const first = await svc.create('user-a', 'oldest');
        await new Promise((r) => setTimeout(r, 2));
        await svc.create('user-a', 'second');
        await new Promise((r) => setTimeout(r, 2));
        let remaining = -1;
        let settled!: () => void;
        const finished = new Promise<void>((resolve) => (settled = resolve));
        const failing = listener({
          afterPrune: async () => {
            remaining = await ds.getRepository(ThreadEntity).countBy({ id: first.id });
            settled();
            throw new Error('agent down');
          },
        });
        const ok = listener();
        svc.onRemoval(failing);
        svc.onRemoval(ok);
        const third = await svc.create('user-a', 'newest');
        expect(third.title).toBe('newest');
        await finished;
        for (let i = 0; i < 5; i += 1) await new Promise((r) => setImmediate(r));
        expect(failing.afterPrune).toHaveBeenCalledWith('user-a', [first.id]);
        expect(ok.afterPrune).toHaveBeenCalledWith('user-a', [first.id]);
        expect(remaining).toBe(0);
        expect(failing.remove).not.toHaveBeenCalled();
        expect(warn).toHaveBeenCalledWith(
          expect.objectContaining({
            msg: 'pruned threads: a removal listener failed',
            userId: 'user-a',
            threads: 1,
          }),
        );
        expect(JSON.stringify(warn.mock.calls)).not.toContain('oldest');
      } finally {
        jest.restoreAllMocks();
      }
    });

    it('a listener that never finishes does not delay the create that pruned', async () => {
      const { svc } = buildSvc(ds, 1);
      await svc.create('user-a', 'oldest');
      await new Promise((r) => setTimeout(r, 2));
      const hanging = listener({ afterPrune: () => new Promise<void>(() => undefined) });
      svc.onRemoval(hanging);
      const created = await svc.create('user-a', 'newest');
      expect(created.title).toBe('newest');
      expect(await ds.getRepository(ThreadEntity).countBy({ userId: 'user-a' })).toBe(1);
      await new Promise((r) => setImmediate(r));
      expect(hanging.afterPrune).toHaveBeenCalledTimes(1);
    });
  });

  it('deriveTitle truncates at config.autoTitleMaxChars on word boundary', () => {
    const { svc } = buildSvc(ds);
    const long =
      'What is the impact of the new European AI regulation on our internal data warehouse';
    const title = svc.deriveTitle(long);
    expect(title.length).toBeLessThanOrEqual(60);
    expect(long.startsWith(title)).toBe(true);
  });

  it('buildThreadSummary folds the previous user+assistant pair', async () => {
    const { svc } = buildSvc(ds);
    const t = await svc.create('user-a');
    await svc.persistMessage({ threadId: t.id, role: 'user', content: 'first question' });
    await svc.persistMessage({
      threadId: t.id,
      role: 'assistant',
      content: 'first answer',
    });
    const summary = await svc.buildThreadSummary(t.id);
    expect(summary).toContain('Previous question: first question');
    expect(summary).toContain('Previous answer: first answer');
  });

  it('buildThreadSummary leaves the history out for a repeated question (#420)', async () => {
    const { svc } = buildSvc(ds);
    const t = await svc.create('user-a');
    const question = 'What is the notice period of the cleaning contract?';
    await svc.persistMessage({ threadId: t.id, role: 'user', content: question });
    await svc.persistMessage({ threadId: t.id, role: 'assistant', content: 'Six months [c-1].' });
    expect(
      await svc.buildThreadSummary(t.id, 'what is the notice period of the cleaning contract'),
    ).toBeUndefined();
    const followUp = await svc.buildThreadSummary(t.id, 'And who has to sign the notice?');
    expect(followUp).toContain('Previous answer: Six months [c-1].');
    // Without the new question (older callers), the history is always there.
    expect(await svc.buildThreadSummary(t.id)).toBe(followUp);
  });

  it('buildThreadSummary leaves recorded failures out and counts turns without them (#389)', async () => {
    const { svc } = buildSvc(ds);
    const t = await svc.create('user-a');
    const tick = () => new Promise((r) => setTimeout(r, 2));
    await svc.persistMessage({ threadId: t.id, role: 'user', content: 'first question' });
    await tick();
    await svc.persistMessage({ threadId: t.id, role: 'assistant', content: 'first answer' });
    await tick();
    await svc.persistMessage({ threadId: t.id, role: 'user', content: 'second question' });
    await tick();
    await svc.persistMessage({ threadId: t.id, role: 'error', content: 'fusion_unavailable' });

    const summary = await svc.buildThreadSummary(t.id, 'And who signed it in the end?');
    // One turn (followupContextTurns 1) is two rows; the failure row takes neither place.
    expect(summary).toBe('Previous answer: first answer\nPrevious question: second question');
    expect(summary).not.toContain('fusion_unavailable');
  });

  describe('dropFailedTurn (#458)', () => {
    const tick = () => new Promise((r) => setTimeout(r, 2));

    async function failedThread(svc: ThreadsService, question = 'What is the notice period?') {
      const t = await svc.create('user-a');
      await svc.persistMessage({ threadId: t.id, role: 'user', content: 'first question' });
      await tick();
      await svc.persistMessage({ threadId: t.id, role: 'assistant', content: 'first answer' });
      await tick();
      await svc.persistMessage({ threadId: t.id, role: 'user', content: question });
      await tick();
      await svc.persistMessage({ threadId: t.id, role: 'error', content: 'fusion_unavailable' });
      await tick();
      return t;
    }

    it('removes the failed question and its error row, so a retry stores the question once', async () => {
      const { svc } = buildSvc(ds);
      const t = await failedThread(svc);

      expect(await svc.dropFailedTurn(t.id, 'What is the notice period?')).toBe(true);
      await svc.persistMessage({
        threadId: t.id,
        role: 'user',
        content: 'What is the notice period?',
      });
      await tick();
      await svc.persistMessage({ threadId: t.id, role: 'assistant', content: 'Six months.' });

      const { thread, messages } = await svc.detail('user-a', t.id);
      expect(messages.map((m) => [m.role, m.content])).toEqual([
        ['user', 'first question'],
        ['assistant', 'first answer'],
        ['user', 'What is the notice period?'],
        ['assistant', 'Six months.'],
      ]);
      expect(thread.messageCount).toBe(4);
    });

    it('keeps the counter right when the retry fails again', async () => {
      const { svc } = buildSvc(ds);
      const t = await failedThread(svc);
      await svc.dropFailedTurn(t.id, 'What is the notice period?');
      await svc.persistMessage({
        threadId: t.id,
        role: 'user',
        content: 'What is the notice period?',
      });
      await tick();
      await svc.persistMessage({ threadId: t.id, role: 'error', content: 'stream_failed' });
      const { thread, messages } = await svc.detail('user-a', t.id);
      expect(messages.map((m) => m.role)).toEqual(['user', 'assistant', 'user', 'error']);
      expect(messages.at(-1)?.content).toBe('stream_failed');
      expect(thread.messageCount).toBe(4);
    });

    it('leaves the thread alone for another question', async () => {
      const { svc } = buildSvc(ds);
      const t = await failedThread(svc);
      expect(await svc.dropFailedTurn(t.id, 'Something else entirely?')).toBe(false);
      expect((await svc.detail('user-a', t.id)).messages).toHaveLength(4);
    });

    it('leaves the thread alone when it does not end in a recorded failure', async () => {
      const { svc } = buildSvc(ds);
      const t = await svc.create('user-a');
      await svc.persistMessage({ threadId: t.id, role: 'user', content: 'Same question here?' });
      await tick();
      await svc.persistMessage({ threadId: t.id, role: 'assistant', content: 'An answer.' });
      expect(await svc.dropFailedTurn(t.id, 'Same question here?')).toBe(false);
      expect((await svc.detail('user-a', t.id)).messages).toHaveLength(2);
    });

    it('does nothing in an empty thread', async () => {
      const { svc } = buildSvc(ds);
      const t = await svc.create('user-a');
      expect(await svc.dropFailedTurn(t.id, 'Any question?')).toBe(false);
    });
  });

  describe('purgeProjectSnippets', () => {
    const PID = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa';
    const OTHER = 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb';

    const projectSnippet = (id: string, projectId: string): Snippet => ({
      id,
      source: 'project',
      title: 'Synthetic report.pdf',
      url: '',
      score: 0.9,
      text: 'synthetic project text',
      metadata: { projectId, documentId: 'cccccccc-cccc-4ccc-8ccc-cccccccccccc' },
    });
    const agentSnippet: Snippet = {
      id: 'fs-0-1',
      source: 'filesystem',
      title: 'Handbook',
      url: '',
      score: 0.5,
      // An agent snippet that merely mentions the id is not a project snippet.
      text: `see ${PID}`,
      metadata: {},
    };

    async function answer(userId: string, snippets: Snippet[]): Promise<string> {
      const { svc } = buildSvc(ds);
      const thread = await svc.create(userId, 'with snippets');
      const row = await svc.persistMessage({
        threadId: thread.id,
        role: 'assistant',
        content: 'Answer text [prj-0-1].',
        citations: [{ snippetId: 'prj-0-1', positions: [12] }],
        snippets,
      });
      return row.id;
    }

    async function stored(id: string): Promise<MessageEntity> {
      return ds.getRepository(MessageEntity).findOneByOrFail({ id });
    }

    it('drops only that project’s snippets from the caller’s messages; answers and citations stay', async () => {
      const { svc } = buildSvc(ds);
      const mixed = await answer('user-a', [
        projectSnippet('prj-0-1', PID),
        projectSnippet('prj-1-2', OTHER),
        agentSnippet,
      ]);
      const only = await answer('user-a', [projectSnippet('prj-0-1', PID)]);
      const untouched = await answer('user-a', [agentSnippet]);
      const foreign = await answer('user-b', [projectSnippet('prj-0-1', PID)]);

      expect(await svc.purgeProjectSnippets('user-a', PID)).toBe(2);

      const m = await stored(mixed);
      expect((JSON.parse(m.snippets) as Snippet[]).map((s) => s.id)).toEqual(['prj-1-2', 'fs-0-1']);
      expect(m.content).toBe('Answer text [prj-0-1].');
      expect(m.citations).toContain('prj-0-1');
      expect((await stored(only)).snippets).toBe('');
      expect(JSON.parse((await stored(untouched)).snippets) as Snippet[]).toHaveLength(1);
      // Another user's messages are never touched, even with the same project id in them.
      expect(JSON.parse((await stored(foreign)).snippets) as Snippet[]).toHaveLength(1);
    });

    it('with a document id drops only that document’s snippets', async () => {
      const { svc } = buildSvc(ds);
      const DOC = 'cccccccc-cccc-4ccc-8ccc-cccccccccccc';
      const OTHER_DOC = 'eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee';
      const otherDoc: Snippet = {
        ...projectSnippet('prj-1-2', PID),
        metadata: { projectId: PID, documentId: OTHER_DOC },
      };
      // Another project holding a document with the same id is not this document.
      const sameDocOtherProject = projectSnippet('prj-2-3', OTHER);
      const mixed = await answer('user-a', [
        projectSnippet('prj-0-1', PID),
        otherDoc,
        sameDocOtherProject,
        agentSnippet,
      ]);
      const untouched = await answer('user-a', [otherDoc]);

      expect(await svc.purgeProjectSnippets('user-a', PID, DOC)).toBe(1);

      expect((JSON.parse((await stored(mixed)).snippets) as Snippet[]).map((s) => s.id)).toEqual([
        'prj-1-2',
        'prj-2-3',
        'fs-0-1',
      ]);
      expect(JSON.parse((await stored(untouched)).snippets) as Snippet[]).toHaveLength(1);
    });

    it('drops the snippets of a chat’s files (source conversation) like project snippets (#413)', async () => {
      const { svc } = buildSvc(ds);
      const conversation: Snippet = { ...projectSnippet('cnv-0-1', PID), source: 'conversation' };
      const id = await answer('user-a', [conversation, agentSnippet]);
      expect(await svc.purgeProjectSnippets('user-a', PID)).toBe(1);
      expect((JSON.parse((await stored(id)).snippets) as Snippet[]).map((s) => s.id)).toEqual([
        'fs-0-1',
      ]);
    });

    it('changes nothing when no message holds the project, and skips unparsable rows', async () => {
      const { svc } = buildSvc(ds);
      const id = await answer('user-a', [agentSnippet]);
      await ds.getRepository(MessageEntity).update({ id }, { snippets: `{broken ${PID}` });
      expect(await svc.purgeProjectSnippets('user-a', PID)).toBe(0);
      expect((await stored(id)).snippets).toBe(`{broken ${PID}`);
    });
  });
});
