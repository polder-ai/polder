/**
 * Unit tests for ThreadsService against an in-memory SQLite DataSource.
 * Covers create/list/rename/delete, ownership filtering and auto-prune.
 */

import { ConfigService } from '@nestjs/config';
import { NotFoundException } from '@nestjs/common';
import type { Snippet } from '@polder-ai/shared-types';
import { DataSource } from 'typeorm';

import { ThreadsService } from './threads.service';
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

    it('changes nothing when no message holds the project, and skips unparsable rows', async () => {
      const { svc } = buildSvc(ds);
      const id = await answer('user-a', [agentSnippet]);
      await ds.getRepository(MessageEntity).update({ id }, { snippets: `{broken ${PID}` });
      expect(await svc.purgeProjectSnippets('user-a', PID)).toBe(0);
      expect((await stored(id)).snippets).toBe(`{broken ${PID}`);
    });
  });
});
