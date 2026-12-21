/**
 * ProjectsService against an in-memory database, the real ThreadsService, and a fake agent
 * client: ownership (404 for another user's project), names and limits, the upload checks in
 * order, the store and its rollback, the live status merge, the delete order (agent first,
 * nothing deleted while it is down) with the snippet purge, searchProject's snippets, storing
 * an answer without the snippets of deleted documents (also while a delete runs), the
 * capability, the startup orphan cleanup with its two refusals, and that names never reach the
 * log.
 */

import { createHash, randomUUID } from 'node:crypto';

import { HttpException, Logger } from '@nestjs/common';
import { ConfigService } from '@nestjs/config';
import type {
  ApiErrorBody,
  ProjectDocumentNameConflictBody,
  Snippet,
} from '@polder-ai/shared-types';
import { DataSource } from 'typeorm';

import type { ProjectsConfig } from '../config/configuration';
import { MessageEntity } from '../persistence/entities/message.entity';
import { ProjectDocumentEntity } from '../persistence/entities/project-document.entity';
import { ProjectEntity } from '../persistence/entities/project.entity';
import { ThreadEntity } from '../persistence/entities/thread.entity';
import { UserEntity } from '../persistence/entities/user.entity';
import { createInMemoryDataSource } from '../persistence/test-utils';
import { ThreadsService } from '../threads/threads.service';

import {
  type ProjectsAgentClient,
  ProjectsAgentHttpError,
  ProjectsAgentUnavailableError,
} from './projects.client';
import { CONVERSATION_SWEEP_INTERVAL_MS, ProjectsService } from './projects.service';
import { syntheticFile } from './projects.test-utils';

const UNKNOWN = 'dddddddd-dddd-4ddd-8ddd-dddddddddddd';
const SECRET_NAME = 'Confidential merger plan.pdf';

function baseConfig(over: Partial<ProjectsConfig> = {}): ProjectsConfig {
  return {
    enabled: true,
    maxFileSizeMb: 1,
    allowedExtensions: ['pdf', 'docx', 'xlsx', 'txt', 'md', 'html'],
    maxDocumentsPerProject: 3,
    maxProjectsPerUser: 2,
    maxBytesPerUser: 10_000,
    timeoutMs: 1000,
    topK: 8,
    maxSources: 16,
    scoreFloor: null,
    ...over,
  };
}

type FakeAgent = {
  configured: boolean;
  status: jest.Mock;
  features: jest.Mock;
  listProjects: jest.Mock;
  putDocument: jest.Mock;
  listDocuments: jest.Mock;
  deleteDocument: jest.Mock;
  deleteProject: jest.Mock;
  search: jest.Mock;
};

function fakeAgent(): FakeAgent {
  return {
    configured: true,
    status: jest.fn().mockResolvedValue(true),
    features: jest.fn().mockResolvedValue({ available: true, calculate: false }),
    listProjects: jest.fn().mockResolvedValue([]),
    putDocument: jest.fn(
      async (_pid: string, did: string, _ext: string, bytes: Buffer) =>
        ({
          id: did,
          status: 'queued',
          sha256: createHash('sha256').update(bytes).digest('hex'),
          sizeBytes: bytes.length,
        }) as const,
    ),
    listDocuments: jest.fn().mockResolvedValue([]),
    deleteDocument: jest.fn().mockResolvedValue(true),
    deleteProject: jest.fn().mockResolvedValue(0),
    search: jest.fn().mockResolvedValue([]),
  };
}

/** The ApiErrorBody of a thrown HttpException. */
async function errorOf(promise: Promise<unknown>): Promise<ApiErrorBody & { status: number }> {
  const err = await promise.then(
    () => {
      throw new Error('expected a rejection');
    },
    (e: unknown) => e,
  );
  expect(err).toBeInstanceOf(HttpException);
  const http = err as HttpException;
  return { ...(http.getResponse() as ApiErrorBody), status: http.getStatus() };
}

describe('ProjectsService', () => {
  let ds: DataSource;
  let agent: FakeAgent;
  let threads: ThreadsService;
  let logs: jest.SpyInstance[];

  /**
   * The service with `over` as polder.yaml's section. The size setting is polder.yaml's value
   * unless `maxFileSizeMb` reads another one (the runtime setting, per upload).
   */
  function service(
    over: Partial<ProjectsConfig> = {},
    maxFileSizeMb?: () => number,
  ): ProjectsService {
    const cfg = baseConfig(over);
    return new ProjectsService(
      cfg,
      ds.getRepository(ProjectEntity),
      ds.getRepository(ProjectDocumentEntity),
      agent as unknown as ProjectsAgentClient,
      threads,
      maxFileSizeMb ?? cfg.maxFileSizeMb,
    );
  }

  const upload = (name: string, buffer: Buffer) => ({ originalName: name, buffer });

  beforeEach(async () => {
    ds = await createInMemoryDataSource();
    for (const id of ['user-a', 'user-b']) {
      await ds.getRepository(UserEntity).insert({ id, createdAt: 1, lastSeenAt: 1 });
    }
    const cfg = {
      get: (key: string) =>
        key === 'threads'
          ? { lastN: 20, followupContextTurns: 1, autoTitleMaxChars: 60 }
          : undefined,
    } as unknown as ConfigService;
    threads = new ThreadsService(
      cfg,
      ds.getRepository(ThreadEntity),
      ds.getRepository(MessageEntity),
    );
    agent = fakeAgent();
    logs = (['log', 'warn', 'error', 'debug'] as const).map((level) =>
      jest.spyOn(Logger.prototype, level).mockImplementation(() => undefined),
    );
  });

  afterEach(async () => {
    jest.restoreAllMocks();
    await ds.destroy();
  });

  /** Everything logged so far, as one string. */
  function logged(): string {
    return JSON.stringify(logs.flatMap((spy) => spy.mock.calls));
  }

  describe('projects', () => {
    it('creates, lists (most recently updated first) and renames; names are trimmed', async () => {
      const svc = service();
      const first = await svc.create('user-a', '  First  ');
      await new Promise((r) => setTimeout(r, 3));
      const second = await svc.create('user-a', 'Second');
      expect(first).toMatchObject({ name: 'First', documentCount: 0, totalBytes: 0 });
      expect(first.id).toMatch(/^[0-9a-f]{8}-[0-9a-f]{4}-4/);
      expect((await svc.list('user-a')).map((p) => p.id)).toEqual([second.id, first.id]);
      await new Promise((r) => setTimeout(r, 3));
      const renamed = await svc.rename('user-a', first.id, 'Renamed');
      expect(renamed.name).toBe('Renamed');
      expect(renamed.updatedAt).toBeGreaterThan(first.updatedAt);
      expect((await svc.list('user-a'))[0].id).toBe(first.id);
      expect(await svc.list('user-b')).toEqual([]);
    });

    it('400 project_name_invalid for a bad name, on create and rename', async () => {
      const svc = service();
      expect(await errorOf(svc.create('user-a', ''))).toMatchObject({
        status: 400,
        code: 'project_name_invalid',
        field: 'name',
      });
      expect(await errorOf(svc.create('user-a', 'x'.repeat(81)))).toMatchObject({
        code: 'project_name_invalid',
      });
      const p = await svc.create('user-a', 'ok');
      expect(await errorOf(svc.rename('user-a', p.id, 'a\u202Eb'))).toMatchObject({
        code: 'project_name_invalid',
      });
    });

    it('409 project_limit_reached at maxProjectsPerUser, also for parallel creates', async () => {
      const svc = service({ maxProjectsPerUser: 2 });
      const results = await Promise.allSettled([
        svc.create('user-a', 'one'),
        svc.create('user-a', 'two'),
        svc.create('user-a', 'three'),
      ]);
      expect(results.filter((r) => r.status === 'fulfilled')).toHaveLength(2);
      const rejected = results.find((r) => r.status === 'rejected') as PromiseRejectedResult;
      expect((rejected.reason as HttpException).getResponse()).toMatchObject({
        code: 'project_limit_reached',
      });
      // Another user has a limit of their own.
      await expect(svc.create('user-b', 'one')).resolves.toBeDefined();
    });

    it('inbox: found or created once per owner, also for parallel calls (ADR 0020)', async () => {
      const svc = service();
      const results = await Promise.all([svc.inbox('user-a'), svc.inbox('user-a')]);
      expect(results.map((r) => r.created).sort()).toEqual([false, true]);
      expect(results[0].project.id).toBe(results[1].project.id);
      expect(results[0].project.inbox).toBe(true);
      const theirs = await svc.inbox('user-b');
      expect(theirs.created).toBe(true);
      expect(theirs.project.id).not.toBe(results[0].project.id);
      expect(await svc.list('user-a')).toEqual([expect.objectContaining({ inbox: true })]);
      // An ordinary project carries no inbox flag.
      expect(await svc.create('user-a', 'Plain')).not.toHaveProperty('inbox');
    });

    it('inbox: the database refuses a second inbox of one owner', async () => {
      const repo = ds.getRepository(ProjectEntity);
      const row = (id: string, userId: string) =>
        Object.assign(new ProjectEntity(), {
          id,
          userId,
          name: 'Inbox',
          createdAt: 1,
          updatedAt: 1,
          inbox: true,
        });
      await repo.insert(row('11111111-1111-4111-8111-111111111111', 'user-a'));
      await expect(
        repo.insert(row('22222222-2222-4222-8222-222222222222', 'user-a')),
      ).rejects.toThrow();
      await repo.insert(row('33333333-3333-4333-8333-333333333333', 'user-b'));
      // Ordinary projects are not limited by the index.
      for (const id of [
        '44444444-4444-4444-8444-444444444444',
        '55555555-5555-4555-8555-555555555555',
      ]) {
        await repo.insert({ id, userId: 'user-a', name: 'P', createdAt: 1, updatedAt: 1 });
      }
    });

    it('inbox: a racing insert elsewhere still answers the one inbox', async () => {
      const svc = service();
      const repo = ds.getRepository(ProjectEntity);
      const insert = repo.insert.bind(repo);
      jest.spyOn(repo, 'insert').mockImplementationOnce(async (entity) => {
        // Another gateway process wins between the lookup and this insert.
        await insert({ ...(entity as ProjectEntity), id: '66666666-6666-4666-8666-666666666666' });
        return insert(entity);
      });
      const result = await svc.inbox('user-a');
      expect(result).toMatchObject({
        created: false,
        project: { id: '66666666-6666-4666-8666-666666666666', inbox: true },
      });
      expect(await ds.getRepository(ProjectEntity).count()).toBe(1);
    });

    it('inbox: not counted toward maxProjectsPerUser, rename refused with 409', async () => {
      const svc = service({ maxProjectsPerUser: 1 });
      await svc.create('user-a', 'one');
      const { project } = await svc.inbox('user-a');
      expect(await errorOf(svc.create('user-a', 'two'))).toMatchObject({
        status: 409,
        code: 'project_limit_reached',
      });
      expect(await errorOf(svc.rename('user-a', project.id, 'Renamed'))).toMatchObject({
        status: 409,
        code: 'project_inbox_rename_refused',
      });
      expect(await errorOf(svc.rename('user-b', project.id, 'Renamed'))).toMatchObject({
        status: 404,
        code: 'project_not_found',
      });
      // A user at the limit gets the inbox all the same.
      const fresh = service({ maxProjectsPerUser: 1 });
      await fresh.create('user-b', 'one');
      await expect(fresh.inbox('user-b')).resolves.toMatchObject({ created: true });
    });

    it('404 project_not_found for another user’s project on every route, and for bad ids', async () => {
      const svc = service();
      const p = await svc.create('user-a', 'Mine');
      const notFound = { status: 404, code: 'project_not_found' };
      expect(await errorOf(svc.requireProject('user-b', p.id))).toMatchObject(notFound);
      expect(await errorOf(svc.detail('user-b', p.id))).toMatchObject(notFound);
      expect(await errorOf(svc.rename('user-b', p.id, 'Theirs'))).toMatchObject(notFound);
      expect(await errorOf(svc.remove('user-b', p.id))).toMatchObject(notFound);
      expect(
        await errorOf(svc.upload('user-b', p.id, upload('a.pdf', syntheticFile('pdf')))),
      ).toMatchObject(notFound);
      expect(await errorOf(svc.removeDocument('user-b', p.id, UNKNOWN))).toMatchObject(notFound);
      expect(await errorOf(svc.searchProject('user-b', p.id, 'q'))).toMatchObject(notFound);
      expect(await errorOf(svc.requireProject('user-a', UNKNOWN))).toMatchObject(notFound);
      expect(await errorOf(svc.requireProject('user-a', '../etc'))).toMatchObject(notFound);
      expect(await errorOf(svc.requireProject('user-a', p.id.toUpperCase()))).toMatchObject(
        notFound,
      );
      // Nothing reached the agent, and the project is unchanged.
      expect(agent.deleteProject).not.toHaveBeenCalled();
      expect(agent.putDocument).not.toHaveBeenCalled();
      expect(agent.search).not.toHaveBeenCalled();
      expect((await svc.requireProject('user-a', p.id)).name).toBe('Mine');
    });

    it('404 projects_disabled everywhere while projects are turned off', async () => {
      const svc = service({ enabled: false });
      const disabled = { status: 404, code: 'projects_disabled' };
      expect(await errorOf(svc.list('user-a'))).toMatchObject(disabled);
      expect(await errorOf(svc.create('user-a', 'x'))).toMatchObject(disabled);
      expect(await errorOf(svc.requireProject('user-a', UNKNOWN))).toMatchObject(disabled);
      expect(await errorOf(svc.searchProject('user-a', UNKNOWN, 'q'))).toMatchObject(disabled);
      expect(await svc.capability(true)).toBeUndefined();
    });
  });

  describe('upload', () => {
    it('stores the row, forwards the raw bytes with the extension, and answers queued', async () => {
      const svc = service();
      const p = await svc.create('user-a', 'Docs');
      const bytes = syntheticFile('docx');
      const res = await svc.upload(
        'user-a',
        p.id,
        upload('fake\\Confidential merger plan.docx', bytes),
        {
          requestId: 'req-1',
        },
      );
      // The display name is the base name; the extension of the actual name counts.
      expect(res.document).toMatchObject({
        projectId: p.id,
        name: 'Confidential merger plan.docx',
        extension: 'docx',
        sizeBytes: bytes.length,
        status: 'queued',
        errorCode: null,
      });
      expect(res.project).toMatchObject({ documentCount: 1, totalBytes: bytes.length });
      expect(agent.putDocument).toHaveBeenCalledWith(
        p.id,
        res.document.id,
        'docx',
        bytes,
        1048576,
        {
          requestId: 'req-1',
        },
      );
      const row = await ds.getRepository(ProjectDocumentEntity).findOneByOrFail({
        id: res.document.id,
      });
      expect(row.sha256).toMatch(/^[0-9a-f]{64}$/);
      // The agent never sees a name; the log never carries one.
      expect(JSON.stringify(agent.putDocument.mock.calls)).not.toContain('Confidential');
      expect(logged()).not.toContain('Confidential');
      expect(logged()).toContain(row.sha256);
    });

    it('checks in order: file, size, extension allow-list, content — before the agent', async () => {
      const svc = service({ maxFileSizeMb: 1, allowedExtensions: ['pdf', 'txt'] });
      const p = await svc.create('user-a', 'Docs');
      const code = async (name: string, buffer: Buffer) =>
        (await errorOf(svc.upload('user-a', p.id, upload(name, buffer)))).code;

      expect((await errorOf(svc.upload('user-a', p.id, undefined))).code).toBe(
        'project_file_missing',
      );
      expect(await code('a.pdf', Buffer.alloc(0))).toBe('project_file_missing');
      // Too large wins over a wrong type.
      expect(await code('a.exe', Buffer.alloc(1024 * 1024 + 1, 0x41))).toBe(
        'project_file_too_large',
      );
      expect(await code('a.exe', syntheticFile('pdf'))).toBe('project_type_not_allowed');
      // Allowed by shared-types but not by this config.
      expect(await code('a.docx', syntheticFile('docx'))).toBe('project_type_not_allowed');
      expect(await code('noextension', syntheticFile('txt'))).toBe('project_type_not_allowed');
      expect(await code('a.pdf', syntheticFile('docx'))).toBe('project_content_mismatch');
      expect(await code('a.txt', syntheticFile('docx'))).toBe('project_content_mismatch');
      expect(agent.putDocument).not.toHaveBeenCalled();
      expect(await ds.getRepository(ProjectDocumentEntity).count()).toBe(0);
    });

    it('takes a legacy .doc and .xls by their streams, and refuses them swapped', async () => {
      const svc = service({ allowedExtensions: ['doc', 'xls'] });
      const p = await svc.create('user-a', 'Docs');
      const code = async (name: string, buffer: Buffer) =>
        (await errorOf(svc.upload('user-a', p.id, upload(name, buffer)))).code;

      expect(await code('a.doc', syntheticFile('xls'))).toBe('project_content_mismatch');
      expect(await code('a.xls', syntheticFile('doc'))).toBe('project_content_mismatch');
      expect(await code('a.doc', syntheticFile('docx'))).toBe('project_content_mismatch');
      expect(agent.putDocument).not.toHaveBeenCalled();

      const word = await svc.upload('user-a', p.id, upload('Old Plan.DOC', syntheticFile('doc')));
      const sheet = await svc.upload('user-a', p.id, upload('old.xls', syntheticFile('xls')));
      expect(word.document).toMatchObject({ name: 'Old Plan.DOC', extension: 'doc' });
      expect(sheet.document).toMatchObject({ name: 'old.xls', extension: 'xls' });
      expect(agent.putDocument).toHaveBeenCalledWith(
        p.id,
        sheet.document.id,
        'xls',
        syntheticFile('xls'),
        expect.any(Number),
        expect.anything(),
      );
    });

    it('checks the size setting that applies now and sends that cap to the agent (#307)', async () => {
      let setting = 1;
      const svc = service({ maxFileSizeMb: 50, maxBytesPerUser: 10_000_000 }, () => setting);
      const p = await svc.create('user-a', 'Docs');
      const big = Buffer.alloc(1024 * 1024 + 1, 0x41);

      const refused = await errorOf(svc.upload('user-a', p.id, upload('a.txt', big)));
      expect(refused).toMatchObject({ status: 413, code: 'project_file_too_large' });
      expect(refused.message).toContain('1 MB');
      expect(agent.putDocument).not.toHaveBeenCalled();

      setting = 3;
      expect(svc.maxFileSizeMb()).toBe(3);
      expect(svc.maxFileSizeBytes()).toBe(3 * 1024 * 1024);
      const res = await svc.upload('user-a', p.id, upload('a.txt', big));
      expect(res.document.status).toBe('queued');
      expect(agent.putDocument).toHaveBeenCalledWith(
        p.id,
        res.document.id,
        'txt',
        big,
        3 * 1024 * 1024,
        expect.anything(),
      );
      expect((await svc.capability(true))?.maxFileSizeMb).toBe(3);
    });

    it('409 at maxDocumentsPerProject, also for parallel uploads', async () => {
      const svc = service({ maxDocumentsPerProject: 2 });
      const p = await svc.create('user-a', 'Docs');
      const results = await Promise.allSettled(
        [1, 2, 3].map((i) =>
          svc.upload('user-a', p.id, upload(`${i}.txt`, syntheticFile('txt', i))),
        ),
      );
      expect(results.filter((r) => r.status === 'fulfilled')).toHaveLength(2);
      const rejected = results.find((r) => r.status === 'rejected') as PromiseRejectedResult;
      expect((rejected.reason as HttpException).getResponse()).toMatchObject({
        statusCode: 409,
        code: 'project_document_limit_reached',
      });
    });

    it('409 project_storage_limit_reached across all of the user’s projects', async () => {
      const file = syntheticFile('txt');
      const svc = service({ maxBytesPerUser: file.length * 2 });
      const one = await svc.create('user-a', 'One');
      const two = await svc.create('user-a', 'Two');
      await svc.upload('user-a', one.id, upload('a.txt', file));
      await svc.upload('user-a', two.id, upload('b.txt', file));
      expect(
        await errorOf(svc.upload('user-a', two.id, upload('c.txt', syntheticFile('txt', 'c')))),
      ).toMatchObject({
        status: 409,
        code: 'project_storage_limit_reached',
      });
      // Another user's bytes do not count.
      const theirs = await svc.create('user-b', 'Theirs');
      await expect(svc.upload('user-b', theirs.id, upload('a.txt', file))).resolves.toBeDefined();
    });

    it('agent down: 503, the row is gone again, and the agent is asked to forget the id', async () => {
      const svc = service();
      const p = await svc.create('user-a', 'Docs');
      agent.putDocument.mockRejectedValueOnce(new ProjectsAgentUnavailableError('unreachable'));
      expect(
        await errorOf(svc.upload('user-a', p.id, upload('a.pdf', syntheticFile('pdf')))),
      ).toMatchObject({ status: 503, code: 'project_agent_unavailable' });
      expect(await ds.getRepository(ProjectDocumentEntity).count()).toBe(0);
      const did = agent.putDocument.mock.calls[0][1];
      expect(agent.deleteDocument).toHaveBeenCalledWith(p.id, did);
    });

    it.each([
      [413, 'too_large', 413, 'project_file_too_large'],
      [415, 'content_mismatch', 415, 'project_content_mismatch'],
      [415, 'type_not_allowed', 415, 'project_type_not_allowed'],
      [500, '', 502, 'project_agent_error'],
    ])('agent HTTP %i %s → %i %s, row removed', async (agentStatus, detail, status, apiCode) => {
      const svc = service();
      const p = await svc.create('user-a', 'Docs');
      agent.putDocument.mockRejectedValueOnce(new ProjectsAgentHttpError(agentStatus, detail));
      expect(
        await errorOf(svc.upload('user-a', p.id, upload('a.pdf', syntheticFile('pdf')))),
      ).toMatchObject({ status, code: apiCode });
      expect(await ds.getRepository(ProjectDocumentEntity).count()).toBe(0);
    });

    it('no token: 503 before a row is stored', async () => {
      agent.configured = false;
      const svc = service();
      const p = await svc.create('user-a', 'Docs');
      expect(
        await errorOf(svc.upload('user-a', p.id, upload('a.pdf', syntheticFile('pdf')))),
      ).toMatchObject({ status: 503, code: 'project_agent_unavailable' });
      expect(agent.putDocument).not.toHaveBeenCalled();
    });
  });

  describe('duplicates (#314)', () => {
    /** What the fake agent holds, by document id: stored documents are `ready`. */
    let held: Map<string, { id: string; status: string; errorCode: string | null }>;

    beforeEach(() => {
      held = new Map();
      agent.putDocument.mockImplementation(
        async (_pid: string, did: string, _ext: string, bytes: Buffer) => {
          held.set(did, { id: did, status: 'ready', errorCode: null });
          return {
            id: did,
            status: 'queued',
            sha256: createHash('sha256').update(bytes).digest('hex'),
            sizeBytes: bytes.length,
          };
        },
      );
      agent.listDocuments.mockImplementation(async () => [...held.values()]);
      agent.deleteDocument.mockImplementation(async (_pid: string, did: string) =>
        held.delete(did),
      );
    });

    const rowIds = async (projectId: string): Promise<string[]> =>
      (await ds.getRepository(ProjectDocumentEntity).find({ where: { projectId } }))
        .map((r) => r.id)
        .sort();

    it('the same content under another name is not stored again; answers the earlier document', async () => {
      const svc = service();
      const p = await svc.create('user-a', 'Docs');
      const bytes = syntheticFile('pdf');
      const first = await svc.upload('user-a', p.id, upload(SECRET_NAME, bytes));
      expect(first.outcome).toBe('added');
      agent.listDocuments.mockResolvedValueOnce([
        { id: first.document.id, status: 'ready', errorCode: null },
      ]);

      const again = await svc.upload('user-a', p.id, upload('copy of the plan.pdf', bytes));

      expect(again.outcome).toBe('duplicate');
      expect(again.document).toEqual({ ...first.document, status: 'ready' });
      expect(again.project).toMatchObject({ documentCount: 1, totalBytes: bytes.length });
      expect(agent.putDocument).toHaveBeenCalledTimes(1);
      expect(await ds.getRepository(ProjectDocumentEntity).count()).toBe(1);
      expect(logged()).not.toContain('Confidential');
      expect(logged()).not.toContain('copy of the plan');
    });

    it('compares within one project only: another project or another user adds it', async () => {
      const svc = service();
      const mine = await svc.create('user-a', 'Mine');
      const other = await svc.create('user-a', 'Other');
      const theirs = await svc.create('user-b', 'Theirs');
      const bytes = syntheticFile('txt');
      await svc.upload('user-a', mine.id, upload('a.txt', bytes));
      expect((await svc.upload('user-a', other.id, upload('a.txt', bytes))).outcome).toBe('added');
      expect((await svc.upload('user-b', theirs.id, upload('a.txt', bytes))).outcome).toBe('added');
      expect(agent.putDocument).toHaveBeenCalledTimes(3);
    });

    it('two parallel uploads of one file store it once', async () => {
      const svc = service();
      const p = await svc.create('user-a', 'Docs');
      const bytes = syntheticFile('md');
      const results = await Promise.all(
        ['a.md', 'b.md', 'a.md'].map((name) => svc.upload('user-a', p.id, upload(name, bytes))),
      );
      expect(results.map((r) => r.outcome).sort()).toEqual(['added', 'duplicate', 'duplicate']);
      expect(new Set(results.map((r) => r.document.id)).size).toBe(1);
      expect(agent.putDocument).toHaveBeenCalledTimes(1);
      expect(await ds.getRepository(ProjectDocumentEntity).count()).toBe(1);
    });

    it('a failed upload leaves nothing behind, so the same file can be added again', async () => {
      const svc = service();
      const p = await svc.create('user-a', 'Docs');
      agent.putDocument.mockRejectedValueOnce(new ProjectsAgentUnavailableError('unreachable'));
      await errorOf(svc.upload('user-a', p.id, upload('a.pdf', syntheticFile('pdf'))));
      const retry = await svc.upload('user-a', p.id, upload('a.pdf', syntheticFile('pdf')));
      expect(retry.outcome).toBe('added');
    });

    it('a duplicate wins over a full project, and needs the agent for its status', async () => {
      const svc = service({ maxDocumentsPerProject: 1 });
      const p = await svc.create('user-a', 'Docs');
      const bytes = syntheticFile('pdf');
      await svc.upload('user-a', p.id, upload('a.pdf', bytes));
      expect((await svc.upload('user-a', p.id, upload('b.pdf', bytes))).outcome).toBe('duplicate');
      agent.listDocuments.mockRejectedValueOnce(new ProjectsAgentUnavailableError('unreachable'));
      expect(await errorOf(svc.upload('user-a', p.id, upload('b.pdf', bytes)))).toMatchObject({
        status: 503,
        code: 'project_agent_unavailable',
      });
    });

    it('the same name with other content: 409 by default (case-insensitive), nothing stored', async () => {
      const svc = service();
      const p = await svc.create('user-a', 'Docs');
      await svc.upload('user-a', p.id, upload('Report.pdf', syntheticFile('pdf', 1)));
      for (const choice of [undefined, 'ask']) {
        expect(
          await errorOf(
            svc.upload('user-a', p.id, upload('REPORT.pdf', syntheticFile('pdf', 2)), {}, choice),
          ),
        ).toMatchObject({ status: 409, code: 'project_document_name_conflict' });
      }
      expect(agent.putDocument).toHaveBeenCalledTimes(1);
      expect(await ds.getRepository(ProjectDocumentEntity).count()).toBe(1);
      // Another name with other content is simply added.
      const other = await svc.upload(
        'user-a',
        p.id,
        upload('Report 2.pdf', syntheticFile('pdf', 2)),
      );
      expect(other.outcome).toBe('added');
    });

    it('keep: stored next to the older one', async () => {
      const svc = service();
      const p = await svc.create('user-a', 'Docs');
      const old = await svc.upload('user-a', p.id, upload('a.pdf', syntheticFile('pdf', 1)));
      const res = await svc.upload(
        'user-a',
        p.id,
        upload('a.pdf', syntheticFile('pdf', 2)),
        {},
        'keep',
      );
      expect(res.outcome).toBe('added');
      expect(res.replacedDocumentIds).toBeUndefined();
      expect(res.project.documentCount).toBe(2);
      expect(agent.deleteDocument).not.toHaveBeenCalledWith(
        p.id,
        old.document.id,
        expect.anything(),
      );
    });

    it('replace: stores the new version, then deletes every document of that name with its snippets', async () => {
      const svc = service({ maxDocumentsPerProject: 3 });
      const p = await svc.create('user-a', 'Docs');
      const one = await svc.upload('user-a', p.id, upload('a.pdf', syntheticFile('pdf', 1)));
      const two = await svc.upload(
        'user-a',
        p.id,
        upload('A.PDF', syntheticFile('pdf', 2)),
        {},
        'keep',
      );
      const keep = await svc.upload('user-a', p.id, upload('b.pdf', syntheticFile('pdf', 3)));
      const order: string[] = [];
      agent.putDocument.mockImplementationOnce(async (_pid: string, did: string, _e, b: Buffer) => {
        order.push('put');
        return {
          id: did,
          status: 'queued',
          sha256: createHash('sha256').update(b).digest('hex'),
          sizeBytes: b.length,
        };
      });
      agent.deleteDocument.mockImplementation(async (_pid: string, did: string) => {
        order.push(`delete ${did}`);
        return true;
      });
      const purge = jest.spyOn(threads, 'purgeProjectSnippets');

      // The project is full: the replaced documents do not count.
      const res = await svc.upload(
        'user-a',
        p.id,
        upload('a.pdf', syntheticFile('pdf', 4)),
        { requestId: 'req-r' },
        'replace',
      );

      expect(res.outcome).toBe('replaced');
      expect(res.replacedDocumentIds).toEqual([one.document.id, two.document.id]);
      expect(order).toEqual(['put', `delete ${one.document.id}`, `delete ${two.document.id}`]);
      expect(agent.deleteDocument).toHaveBeenCalledWith(p.id, one.document.id, {
        requestId: 'req-r',
      });
      expect(purge).toHaveBeenCalledWith('user-a', p.id, one.document.id);
      expect(purge).toHaveBeenCalledWith('user-a', p.id, two.document.id);
      const rows = await ds
        .getRepository(ProjectDocumentEntity)
        .find({ where: { projectId: p.id } });
      expect(rows.map((r) => r.id).sort()).toEqual([keep.document.id, res.document.id].sort());
      expect(res.project.documentCount).toBe(2);
    });

    it('replace: a document the agent cannot delete stays and is not listed as replaced', async () => {
      const svc = service();
      const p = await svc.create('user-a', 'Docs');
      const old = await svc.upload('user-a', p.id, upload('a.pdf', syntheticFile('pdf', 1)));
      agent.deleteDocument.mockRejectedValueOnce(new ProjectsAgentUnavailableError('HTTP 503'));
      const res = await svc.upload(
        'user-a',
        p.id,
        upload('a.pdf', syntheticFile('pdf', 2)),
        {},
        'replace',
      );
      // Not a plain `replaced`: nothing was replaced, and the client learns which one stayed.
      expect(res.outcome).toBe('added');
      expect(res.replacedDocumentIds).toBeUndefined();
      expect(res.notReplacedDocumentIds).toEqual([old.document.id]);
      expect(await ds.getRepository(ProjectDocumentEntity).countBy({ id: old.document.id })).toBe(
        1,
      );
      expect(res.project.documentCount).toBe(2);
    });

    it('replace: of two documents, the one that cannot be deleted is listed apart', async () => {
      const svc = service();
      const p = await svc.create('user-a', 'Docs');
      const one = await svc.upload('user-a', p.id, upload('a.pdf', syntheticFile('pdf', 1)));
      const two = await svc.upload(
        'user-a',
        p.id,
        upload('a.pdf', syntheticFile('pdf', 2)),
        {},
        'keep',
      );
      agent.deleteDocument.mockImplementation(async (_pid: string, did: string) => {
        if (did === two.document.id) throw new ProjectsAgentUnavailableError('unreachable');
        return held.delete(did);
      });
      const res = await svc.upload(
        'user-a',
        p.id,
        upload('a.pdf', syntheticFile('pdf', 3)),
        {},
        'replace',
      );
      expect(res).toMatchObject({
        outcome: 'replaced',
        replacedDocumentIds: [one.document.id],
        notReplacedDocumentIds: [two.document.id],
      });
      expect(await rowIds(p.id)).toEqual([two.document.id, res.document.id].sort());
    });

    it('replace without a same-named document is a plain add', async () => {
      const svc = service();
      const p = await svc.create('user-a', 'Docs');
      const res = await svc.upload(
        'user-a',
        p.id,
        upload('a.pdf', syntheticFile('pdf')),
        {},
        'replace',
      );
      expect(res.outcome).toBe('added');
      expect(agent.deleteDocument).not.toHaveBeenCalled();
    });

    it('400 invalid_request for an unknown choice, before the agent', async () => {
      const svc = service();
      const p = await svc.create('user-a', 'Docs');
      for (const choice of ['overwrite', ['replace', 'keep'], 1]) {
        expect(
          await errorOf(
            svc.upload('user-a', p.id, upload('a.pdf', syntheticFile('pdf')), {}, choice),
          ),
        ).toMatchObject({ status: 400, code: 'invalid_request', field: 'onNameConflict' });
      }
      expect(agent.putDocument).not.toHaveBeenCalled();
    });

    describe('the same content as a document that failed', () => {
      for (const [label, failOnAgent] of [
        [
          'the agent reports it failed',
          (did: string) => held.set(did, { id: did, status: 'failed', errorCode: 'parse_failed' }),
        ],
        ['the agent lost it (file_missing)', (did: string) => held.delete(did)],
      ] as const) {
        it(`${label}: stored again, replacing the failed one`, async () => {
          const svc = service({ maxDocumentsPerProject: 1 });
          const p = await svc.create('user-a', 'Docs');
          const bytes = syntheticFile('pdf');
          const failed = await svc.upload('user-a', p.id, upload('a.pdf', bytes));
          failOnAgent(failed.document.id);

          // Same name too, and a full project: neither a conflict nor the limit stops it.
          const res = await svc.upload('user-a', p.id, upload('a.pdf', bytes));

          expect(res.outcome).toBe('replaced');
          expect(res.replacedDocumentIds).toEqual([failed.document.id]);
          expect(res.document.id).not.toBe(failed.document.id);
          expect(agent.putDocument).toHaveBeenCalledTimes(2);
          expect(agent.deleteDocument).toHaveBeenCalledWith(p.id, failed.document.id, {});
          expect(await rowIds(p.id)).toEqual([res.document.id]);
          expect(res.project.documentCount).toBe(1);
        });
      }

      it('a copy that did not fail still makes it a duplicate', async () => {
        const svc = service();
        const p = await svc.create('user-a', 'Docs');
        const bytes = syntheticFile('pdf');
        const first = await svc.upload('user-a', p.id, upload('a.pdf', bytes));
        held.set(first.document.id, { id: first.document.id, status: 'indexing', errorCode: null });
        const again = await svc.upload('user-a', p.id, upload('b.pdf', bytes));
        expect(again).toMatchObject({
          outcome: 'duplicate',
          document: { id: first.document.id, status: 'indexing' },
        });
        expect(agent.putDocument).toHaveBeenCalledTimes(1);
      });

      it('a failed copy that cannot be deleted stays and is reported', async () => {
        const svc = service();
        const p = await svc.create('user-a', 'Docs');
        const bytes = syntheticFile('pdf');
        const failed = await svc.upload('user-a', p.id, upload('a.pdf', bytes));
        held.set(failed.document.id, {
          id: failed.document.id,
          status: 'failed',
          errorCode: 'index_failed',
        });
        agent.deleteDocument.mockRejectedValueOnce(new ProjectsAgentUnavailableError('HTTP 503'));
        const res = await svc.upload('user-a', p.id, upload('a.pdf', bytes));
        expect(res).toMatchObject({
          outcome: 'added',
          notReplacedDocumentIds: [failed.document.id],
        });
        expect(await rowIds(p.id)).toEqual([failed.document.id, res.document.id].sort());
      });
    });

    describe('the documents to replace (replaceIds)', () => {
      async function twoNamed(svc: ProjectsService) {
        const p = await svc.create('user-a', 'Docs');
        const one = await svc.upload('user-a', p.id, upload('a.pdf', syntheticFile('pdf', 1)));
        const two = await svc.upload(
          'user-a',
          p.id,
          upload('A.pdf', syntheticFile('pdf', 2)),
          {},
          'keep',
        );
        const other = await svc.upload('user-a', p.id, upload('b.pdf', syntheticFile('pdf', 3)));
        return { p, one: one.document.id, two: two.document.id, other: other.document.id };
      }

      it('the 409 lists the ids of the documents of that name, oldest first', async () => {
        const svc = service({ maxDocumentsPerProject: 5 });
        const { p, one, two } = await twoNamed(svc);
        const body = (await errorOf(
          svc.upload('user-a', p.id, upload('a.pdf', syntheticFile('pdf', 4))),
        )) as ProjectDocumentNameConflictBody & { status: number };
        expect(body).toMatchObject({ status: 409, code: 'project_document_name_conflict' });
        expect(body.conflictingDocumentIds).toEqual([one, two]);
      });

      it('replace deletes only the ids it names', async () => {
        const svc = service({ maxDocumentsPerProject: 5 });
        const { p, one, two, other } = await twoNamed(svc);
        const res = await svc.upload(
          'user-a',
          p.id,
          upload('a.pdf', syntheticFile('pdf', 4)),
          {},
          'replace',
          two,
        );
        expect(res).toMatchObject({ outcome: 'replaced', replacedDocumentIds: [two] });
        expect(agent.deleteDocument).not.toHaveBeenCalledWith(p.id, one, expect.anything());
        expect(await rowIds(p.id)).toEqual([one, other, res.document.id].sort());
      });

      it('names all of them, comma-separated', async () => {
        const svc = service({ maxDocumentsPerProject: 5 });
        const { p, one, two } = await twoNamed(svc);
        const res = await svc.upload(
          'user-a',
          p.id,
          upload('a.pdf', syntheticFile('pdf', 4)),
          {},
          'replace',
          `${two},${one}`,
        );
        expect([...(res.replacedDocumentIds ?? [])].sort()).toEqual([one, two].sort());
      });

      it('an id that is not a document of that name: 409 again with the current ids, nothing stored', async () => {
        const svc = service({ maxDocumentsPerProject: 5 });
        const { p, one, two, other } = await twoNamed(svc);
        const theirs = await svc.create('user-b', 'Theirs');
        const theirDoc = await svc.upload(
          'user-b',
          theirs.id,
          upload('a.pdf', syntheticFile('pdf', 9)),
        );
        agent.putDocument.mockClear();
        for (const ids of [other, theirDoc.document.id, randomUUID(), `${one},${randomUUID()}`]) {
          const body = (await errorOf(
            svc.upload(
              'user-a',
              p.id,
              upload('a.pdf', syntheticFile('pdf', 4)),
              {},
              'replace',
              ids,
            ),
          )) as ProjectDocumentNameConflictBody & { status: number };
          expect(body).toMatchObject({ status: 409, code: 'project_document_name_conflict' });
          expect(body.conflictingDocumentIds).toEqual([one, two]);
        }
        expect(agent.putDocument).not.toHaveBeenCalled();
        expect(agent.deleteDocument).not.toHaveBeenCalled();
        expect(await rowIds(p.id)).toEqual([one, two, other].sort());
        expect(await rowIds(theirs.id)).toEqual([theirDoc.document.id]);
      });

      it('ids of documents that are gone, and no document of that name left: a plain add', async () => {
        const svc = service();
        const p = await svc.create('user-a', 'Docs');
        const res = await svc.upload(
          'user-a',
          p.id,
          upload('a.pdf', syntheticFile('pdf')),
          {},
          'replace',
          randomUUID(),
        );
        expect(res.outcome).toBe('added');
        expect(agent.deleteDocument).not.toHaveBeenCalled();
      });

      it('400 invalid_request for a malformed list, or one without replace, before the agent', async () => {
        const svc = service({ maxDocumentsPerProject: 2 });
        const p = await svc.create('user-a', 'Docs');
        const id = randomUUID();
        for (const [choice, ids] of [
          ['replace', ''],
          ['replace', 'not-an-id'],
          ['replace', `${id},`],
          ['replace', [id]],
          ['replace', `${id},${randomUUID()},${randomUUID()}`],
          ['keep', id],
          [undefined, id],
        ] as const) {
          expect(
            await errorOf(
              svc.upload('user-a', p.id, upload('a.pdf', syntheticFile('pdf')), {}, choice, ids),
            ),
          ).toMatchObject({ status: 400, code: 'invalid_request', field: 'replaceIds' });
        }
        expect(agent.putDocument).not.toHaveBeenCalled();
      });
    });

    describe('limits with replace', () => {
      it('a document limit broken because a replaced document stayed: the new one goes again', async () => {
        const svc = service({ maxDocumentsPerProject: 2 });
        const p = await svc.create('user-a', 'Docs');
        const a = await svc.upload('user-a', p.id, upload('a.pdf', syntheticFile('pdf', 1)));
        const b = await svc.upload('user-a', p.id, upload('b.pdf', syntheticFile('pdf', 2)));
        agent.deleteDocument.mockRejectedValueOnce(new ProjectsAgentUnavailableError('HTTP 503'));

        expect(
          await errorOf(
            svc.upload('user-a', p.id, upload('a.pdf', syntheticFile('pdf', 3)), {}, 'replace'),
          ),
        ).toMatchObject({ status: 409, code: 'project_document_limit_reached' });

        const newId = agent.putDocument.mock.calls[2][1] as string;
        expect(agent.deleteDocument).toHaveBeenLastCalledWith(p.id, newId, {});
        expect(held.has(newId)).toBe(false);
        expect(await rowIds(p.id)).toEqual([a.document.id, b.document.id].sort());
      });

      it('bytes: the replaced document frees its size', async () => {
        const old = syntheticFile('pdf', 'x'.repeat(4000));
        const next = syntheticFile('pdf', 'y'.repeat(4000));
        const svc = service({ maxBytesPerUser: old.length + next.length - 1 });
        const p = await svc.create('user-a', 'Docs');
        const first = await svc.upload('user-a', p.id, upload('a.pdf', old));
        // keep would need both sizes: refused.
        expect(
          await errorOf(svc.upload('user-a', p.id, upload('a.pdf', next), {}, 'keep')),
        ).toMatchObject({ status: 409, code: 'project_storage_limit_reached' });
        const res = await svc.upload('user-a', p.id, upload('a.pdf', next), {}, 'replace');
        expect(res).toMatchObject({
          outcome: 'replaced',
          replacedDocumentIds: [first.document.id],
          project: { totalBytes: next.length },
        });
      });

      it('bytes: when the replaced document stays, the new one goes again with the storage 409', async () => {
        const old = syntheticFile('pdf', 'x'.repeat(4000));
        const next = syntheticFile('pdf', 'y'.repeat(4000));
        const svc = service({ maxBytesPerUser: old.length + next.length - 1 });
        const p = await svc.create('user-a', 'Docs');
        const first = await svc.upload('user-a', p.id, upload('a.pdf', old));
        agent.deleteDocument.mockRejectedValueOnce(new ProjectsAgentUnavailableError('HTTP 503'));
        expect(
          await errorOf(svc.upload('user-a', p.id, upload('a.pdf', next), {}, 'replace')),
        ).toMatchObject({ status: 409, code: 'project_storage_limit_reached' });
        expect(await rowIds(p.id)).toEqual([first.document.id]);
        expect(held.size).toBe(1);
        expect(logged()).toContain('a replaced document stayed and a limit is broken');
      });

      it('#384: one old version deleted and one stayed above the limit: the new one stays', async () => {
        const first = syntheticFile('pdf', 'a'.repeat(2000));
        const second = syntheticFile('pdf', 'b'.repeat(2000));
        const next = syntheticFile('pdf', 'n'.repeat(4000));
        // Room for both old versions, and for the new one without them; not for the new one
        // next to the second.
        const svc = service({ maxBytesPerUser: first.length + second.length + 100 });
        const p = await svc.create('user-a', 'Docs');
        const one = await svc.upload('user-a', p.id, upload('a.pdf', first));
        const two = await svc.upload('user-a', p.id, upload('a.pdf', second), {}, 'keep');
        agent.deleteDocument.mockImplementation(async (_pid: string, did: string) => {
          if (did === two.document.id) throw new ProjectsAgentUnavailableError('unreachable');
          return held.delete(did);
        });

        const res = await svc.upload('user-a', p.id, upload('a.pdf', next), {}, 'replace');

        // The first old version is gone: removing the new one would leave less than before.
        expect(res).toMatchObject({
          outcome: 'replaced',
          replacedDocumentIds: [one.document.id],
          notReplacedDocumentIds: [two.document.id],
          project: { documentCount: 2, totalBytes: second.length + next.length },
        });
        expect(await rowIds(p.id)).toEqual([two.document.id, res.document.id].sort());
        expect(held.has(res.document.id)).toBe(true);
        expect(agent.deleteDocument).not.toHaveBeenCalledWith(
          p.id,
          res.document.id,
          expect.anything(),
        );
        expect(logged()).toContain('project upload kept above a limit');
        // Above the limit now: the next upload that does not replace anything is refused.
        expect(
          await errorOf(svc.upload('user-a', p.id, upload('c.pdf', syntheticFile('pdf', 9)))),
        ).toMatchObject({ status: 409, code: 'project_storage_limit_reached' });
      });

      describe('#384: what counts as replaced', () => {
        /** One old version, room for it or the new one, not both: a stayed old one breaks it. */
        async function setUp(): Promise<{
          svc: ProjectsService;
          pid: string;
          oldId: string;
          next: Buffer;
        }> {
          const old = syntheticFile('pdf', 'x'.repeat(4000));
          const next = syntheticFile('pdf', 'y'.repeat(4000));
          const svc = service({ maxBytesPerUser: old.length + next.length - 1 });
          const p = await svc.create('user-a', 'Docs');
          const first = await svc.upload('user-a', p.id, upload('a.pdf', old));
          agent.listDocuments.mockClear();
          return { svc, pid: p.id, oldId: first.document.id, next };
        }

        it('a timeout after the agent deleted the old version: it counts as replaced', async () => {
          const { svc, pid, oldId, next } = await setUp();
          agent.deleteDocument
            .mockImplementationOnce(async (_pid: string, did: string) => {
              held.delete(did);
              throw new ProjectsAgentUnavailableError('unreachable');
            })
            .mockRejectedValueOnce(new ProjectsAgentUnavailableError('unreachable'));

          const res = await svc.upload('user-a', pid, upload('a.pdf', next), {}, 'replace');

          expect(agent.listDocuments).toHaveBeenCalledTimes(1);
          expect(res).toMatchObject({
            outcome: 'replaced',
            replacedDocumentIds: [oldId],
            project: { documentCount: 1, totalBytes: next.length },
          });
          expect(res.notReplacedDocumentIds).toBeUndefined();
          expect(await rowIds(pid)).toEqual([res.document.id]);
          expect(held.has(res.document.id)).toBe(true);
        });

        it('an old version the agent lists as file_missing after a timeout is gone', async () => {
          const { svc, pid, oldId, next } = await setUp();
          agent.deleteDocument
            .mockImplementationOnce(async (_pid: string, did: string) => {
              held.set(did, { id: did, status: 'failed', errorCode: 'file_missing' });
              throw new ProjectsAgentHttpError(500, '');
            })
            .mockRejectedValueOnce(new ProjectsAgentHttpError(500, ''));

          const res = await svc.upload('user-a', pid, upload('a.pdf', next), {}, 'replace');

          expect(res).toMatchObject({ outcome: 'replaced', replacedDocumentIds: [oldId] });
          expect(await rowIds(pid)).toEqual([res.document.id]);
        });

        it('a timeout and the list cannot be read: the new version stays', async () => {
          const { svc, pid, oldId, next } = await setUp();
          agent.deleteDocument
            .mockRejectedValueOnce(new ProjectsAgentUnavailableError('unreachable'))
            .mockRejectedValueOnce(new ProjectsAgentUnavailableError('unreachable'));
          agent.listDocuments.mockRejectedValueOnce(
            new ProjectsAgentUnavailableError('unreachable'),
          );

          const res = await svc.upload('user-a', pid, upload('a.pdf', next), {}, 'replace');

          expect(res).toMatchObject({ outcome: 'added', notReplacedDocumentIds: [oldId] });
          expect(await rowIds(pid)).toEqual([oldId, res.document.id].sort());
          expect(held.has(res.document.id)).toBe(true);
          expect(logged()).toContain('whether a replaced document is gone is unknown');
        });

        it('a refusal of the agent: the old version stayed, no list, the new one goes', async () => {
          const { svc, pid, oldId, next } = await setUp();
          agent.deleteDocument.mockRejectedValueOnce(new ProjectsAgentHttpError(409, 'busy'));

          expect(
            await errorOf(svc.upload('user-a', pid, upload('a.pdf', next), {}, 'replace')),
          ).toMatchObject({ status: 409, code: 'project_storage_limit_reached' });
          expect(agent.listDocuments).not.toHaveBeenCalled();
          expect(await rowIds(pid)).toEqual([oldId]);
          expect([...held.keys()]).toEqual([oldId]);
        });

        it('#456: a delete that outlives the timeout: the second one waits for it, replaced', async () => {
          const { svc, pid, oldId, next } = await setUp();
          // The agent runs a project's deletes one at a time (its project lock). The first
          // delete times out at the gateway but keeps running until `finish`; every later
          // delete queues behind it, and the list (no lock) still shows the old version.
          let finish: () => void = () => undefined;
          const slow = new Promise<void>((resolve) => (finish = resolve));
          let queue: Promise<unknown> = slow;
          let calls = 0;
          agent.deleteDocument.mockImplementation(async (_pid: string, did: string) => {
            calls += 1;
            const first = calls === 1;
            const done = queue.then(() => held.delete(did));
            queue = done;
            if (first) throw new ProjectsAgentUnavailableError('unreachable');
            finish();
            return done;
          });

          const res = await svc.upload('user-a', pid, upload('a.pdf', next), {}, 'replace');
          await queue;

          expect(agent.deleteDocument).toHaveBeenCalledTimes(2);
          expect(agent.deleteDocument).not.toHaveBeenCalledWith(
            pid,
            res.document.id,
            expect.anything(),
          );
          expect(res).toMatchObject({ outcome: 'replaced', replacedDocumentIds: [oldId] });
          expect([...held.keys()]).toEqual([res.document.id]);
          expect(await rowIds(pid)).toEqual([res.document.id]);
        });

        it('#456: an old version still listed after two open deletes: the new one stays', async () => {
          const { svc, pid, oldId, next } = await setUp();
          // Both deletes of the old version time out at the gateway; the agent carries them
          // out only after the upload answered. A delete of any other document is immediate.
          const late: (() => void)[] = [];
          agent.deleteDocument.mockImplementation(async (_pid: string, did: string) => {
            if (did !== oldId) return held.delete(did);
            late.push(() => held.delete(did));
            throw new ProjectsAgentUnavailableError('unreachable');
          });

          const res = await svc.upload('user-a', pid, upload('a.pdf', next), {}, 'replace');
          for (const run of late) run();

          // Above the limit for now, but never with both versions gone.
          expect(res).toMatchObject({ outcome: 'added', notReplacedDocumentIds: [oldId] });
          expect(agent.listDocuments).toHaveBeenCalledTimes(1);
          expect([...held.keys()]).toEqual([res.document.id]);
          expect(await rowIds(pid)).toEqual([oldId, res.document.id].sort());
          expect(logged()).toContain('whether a replaced document is gone is unknown');
        });

        it('a database error after the agent deleted the old version: replaced, row logged', async () => {
          const { svc, pid, oldId, next } = await setUp();
          const purge = jest
            .spyOn(threads, 'purgeProjectSnippets')
            .mockRejectedValueOnce(new Error('synthetic database failure'))
            .mockRejectedValueOnce(new Error('synthetic database failure'));

          const res = await svc.upload('user-a', pid, upload('a.pdf', next), {}, 'replace');

          // Retried once, then left: the old version is gone on the agent either way.
          expect(purge).toHaveBeenCalledTimes(2);
          expect(res).toMatchObject({ outcome: 'replaced', replacedDocumentIds: [oldId] });
          expect(held.has(oldId)).toBe(false);
          expect(held.has(res.document.id)).toBe(true);
          expect(await rowIds(pid)).toEqual([oldId, res.document.id].sort());
          expect(logged()).toContain(
            'a replaced document is gone from the agent but its row stayed',
          );
        });
      });

      it('the new document goes from the gateway even when the agent cannot delete it', async () => {
        const svc = service({ maxDocumentsPerProject: 1 });
        const p = await svc.create('user-a', 'Docs');
        const a = await svc.upload('user-a', p.id, upload('a.pdf', syntheticFile('pdf', 1)));
        agent.deleteDocument.mockRejectedValue(new ProjectsAgentUnavailableError('HTTP 503'));
        expect(
          await errorOf(
            svc.upload('user-a', p.id, upload('a.pdf', syntheticFile('pdf', 2)), {}, 'replace'),
          ),
        ).toMatchObject({ status: 409, code: 'project_document_limit_reached' });
        expect(await rowIds(p.id)).toEqual([a.document.id]);
      });
    });

    describe('names (nameKey)', () => {
      for (const [stored, uploaded] of [
        ['Cafe\u0301 notes.pdf', 'Caf\u00e9 NOTES.pdf'],
        ['Stra\u00dfe.pdf', 'STRASSE.pdf'],
        ['\ufb01nal report.pdf', 'final report.pdf'],
        ['\uff32eport.pdf', 'report.pdf'],
      ]) {
        it(`${JSON.stringify(stored)} and ${JSON.stringify(uploaded)} are one name`, async () => {
          const svc = service();
          const p = await svc.create('user-a', 'Docs');
          await svc.upload('user-a', p.id, upload(stored, syntheticFile('pdf', 1)));
          expect(
            await errorOf(svc.upload('user-a', p.id, upload(uploaded, syntheticFile('pdf', 2)))),
          ).toMatchObject({ status: 409, code: 'project_document_name_conflict' });
        });
      }
    });

    it('the conflict, replace and limit logs carry no file name', async () => {
      const svc = service({ maxDocumentsPerProject: 1 });
      const p = await svc.create('user-a', 'Docs');
      await svc.upload('user-a', p.id, upload(SECRET_NAME, syntheticFile('pdf', 1)));
      await errorOf(svc.upload('user-a', p.id, upload(SECRET_NAME, syntheticFile('pdf', 2))));
      agent.deleteDocument.mockRejectedValueOnce(new ProjectsAgentUnavailableError('HTTP 503'));
      await errorOf(
        svc.upload('user-a', p.id, upload(SECRET_NAME, syntheticFile('pdf', 3)), {}, 'replace'),
      );
      const res = await svc.upload(
        'user-a',
        p.id,
        upload(SECRET_NAME, syntheticFile('pdf', 4)),
        {},
        'replace',
      );
      expect(res.outcome).toBe('replaced');
      expect(logged()).toContain('name conflict, client to choose');
      expect(logged()).toContain('project upload accepted');
      expect(logged()).not.toContain('Confidential');
      expect(logged()).not.toContain('merger');
    });
  });

  describe('detail', () => {
    it('merges the live status; unknown to the agent is failed/file_missing, in flight is queued', async () => {
      const svc = service();
      const p = await svc.create('user-a', 'Docs');
      const a = await svc.upload('user-a', p.id, upload('a.pdf', syntheticFile('pdf')));
      const b = await svc.upload('user-a', p.id, upload('b.md', syntheticFile('md')));
      agent.listDocuments.mockResolvedValueOnce([
        { id: a.document.id, status: 'failed', errorCode: 'no_text' },
      ]);
      const detail = await svc.detail('user-a', p.id);
      expect(detail.project).toMatchObject({ id: p.id, documentCount: 2 });
      expect(detail.documents.map((d) => [d.name, d.status, d.errorCode])).toEqual([
        ['a.pdf', 'failed', 'no_text'],
        ['b.md', 'failed', 'file_missing'],
      ]);
      expect(b.document.status).toBe('queued');

      // While the bytes are still on their way, the document reads as queued.
      let release!: () => void;
      agent.putDocument.mockImplementationOnce(
        (_pid: string, did: string) =>
          new Promise((resolve) => {
            release = () => resolve({ id: did, status: 'queued', sha256: '', sizeBytes: 0 });
          }),
      );
      const pending = svc.upload('user-a', p.id, upload('c.txt', syntheticFile('txt')));
      await new Promise((r) => setTimeout(r, 20));
      agent.listDocuments.mockResolvedValueOnce([]);
      const during = await svc.detail('user-a', p.id);
      expect(during.documents.find((d) => d.name === 'c.txt')?.status).toBe('queued');
      release();
      await pending;
    });

    it('agent down: 503 project_agent_unavailable', async () => {
      const svc = service();
      const p = await svc.create('user-a', 'Docs');
      agent.listDocuments.mockRejectedValueOnce(new ProjectsAgentUnavailableError('unreachable'));
      expect(await errorOf(svc.detail('user-a', p.id))).toMatchObject({
        status: 503,
        code: 'project_agent_unavailable',
      });
    });
  });

  describe('delete', () => {
    async function threadWithProjectSnippet(
      userId: string,
      projectId: string,
      documentIds: string[] = [UNKNOWN],
    ): Promise<string> {
      const t = await threads.create(userId, 'Asked the project');
      const snippets: Snippet[] = documentIds.map((documentId, i) => ({
        id: `prj-${i}-1`,
        source: 'project',
        title: 'a.pdf',
        url: '',
        score: 1,
        text: 'synthetic project text',
        metadata: { projectId, documentId },
      }));
      const m = await threads.persistMessage({
        threadId: t.id,
        role: 'assistant',
        content: 'The answer [prj-0-1].',
        snippets,
      });
      return m.id;
    }

    async function storedSnippets(messageId: string): Promise<Snippet[]> {
      const row = await ds.getRepository(MessageEntity).findOneByOrFail({ id: messageId });
      return row.snippets ? (JSON.parse(row.snippets) as Snippet[]) : [];
    }

    it('agent first, then the snippets of the caller’s messages, then the rows', async () => {
      const svc = service();
      const p = await svc.create('user-a', 'Docs');
      await svc.upload('user-a', p.id, upload('a.pdf', syntheticFile('pdf')));
      const message = await threadWithProjectSnippet('user-a', p.id);
      const order: string[] = [];
      agent.deleteProject.mockImplementationOnce(async () => {
        order.push('agent');
        // The rows are still there while the agent deletes.
        expect(await ds.getRepository(ProjectEntity).count()).toBe(1);
        return 1;
      });
      const purge = jest.spyOn(threads, 'purgeProjectSnippets');
      purge.mockImplementationOnce(async (...args) => {
        order.push('snippets');
        return ThreadsService.prototype.purgeProjectSnippets.apply(threads, args);
      });

      expect(await svc.remove('user-a', p.id, { requestId: 'req-9' })).toEqual({
        id: p.id,
        deletedDocuments: 1,
      });
      expect(order).toEqual(['agent', 'snippets']);
      expect(agent.deleteProject).toHaveBeenCalledWith(p.id, { requestId: 'req-9' });
      expect(purge).toHaveBeenCalledWith('user-a', p.id);
      expect(await ds.getRepository(ProjectEntity).count()).toBe(0);
      expect(await ds.getRepository(ProjectDocumentEntity).count()).toBe(0);
      const row = await ds.getRepository(MessageEntity).findOneByOrFail({ id: message });
      expect(row.snippets).toBe('');
      expect(row.content).toBe('The answer [prj-0-1].');
    });

    it.each([
      ['unreachable', new ProjectsAgentUnavailableError('unreachable'), 503],
      ['failing', new ProjectsAgentHttpError(500, ''), 502],
    ])('agent %s: %i and nothing is deleted', async (_why, failure, status) => {
      const svc = service();
      const p = await svc.create('user-a', 'Docs');
      await svc.upload('user-a', p.id, upload('a.pdf', syntheticFile('pdf')));
      const message = await threadWithProjectSnippet('user-a', p.id);
      agent.deleteProject.mockRejectedValueOnce(failure);
      expect((await errorOf(svc.remove('user-a', p.id))).status).toBe(status);
      expect(await ds.getRepository(ProjectEntity).count()).toBe(1);
      expect(await ds.getRepository(ProjectDocumentEntity).count()).toBe(1);
      const row = await ds.getRepository(MessageEntity).findOneByOrFail({ id: message });
      expect(row.snippets).not.toBe('');
    });

    it('a document: agent first, then the row; unknown to the agent is fine; counts drop', async () => {
      const svc = service();
      const p = await svc.create('user-a', 'Docs');
      const a = await svc.upload('user-a', p.id, upload('a.pdf', syntheticFile('pdf')));
      await svc.upload('user-a', p.id, upload('b.pdf', syntheticFile('pdf', 'b')));
      agent.deleteDocument.mockResolvedValueOnce(false);
      const res = await svc.removeDocument('user-a', p.id, a.document.id);
      expect(res).toMatchObject({ id: a.document.id, project: { documentCount: 1 } });
      expect(agent.deleteDocument).toHaveBeenCalledWith(p.id, a.document.id, {});
      expect(await errorOf(svc.removeDocument('user-a', p.id, a.document.id))).toMatchObject({
        status: 404,
        code: 'project_document_not_found',
      });
      expect(await errorOf(svc.removeDocument('user-a', p.id, 'not-a-uuid'))).toMatchObject({
        code: 'project_document_not_found',
      });
    });

    it('a document of another project of the same user is not found here', async () => {
      const svc = service();
      const one = await svc.create('user-a', 'One');
      const two = await svc.create('user-a', 'Two');
      const doc = await svc.upload('user-a', one.id, upload('a.pdf', syntheticFile('pdf')));
      expect(await errorOf(svc.removeDocument('user-a', two.id, doc.document.id))).toMatchObject({
        code: 'project_document_not_found',
      });
      expect(agent.deleteDocument).not.toHaveBeenCalled();
    });

    it('a document while the agent is down: 503, the row and its snippets stay', async () => {
      const svc = service();
      const p = await svc.create('user-a', 'Docs');
      const a = await svc.upload('user-a', p.id, upload('a.pdf', syntheticFile('pdf')));
      const message = await threadWithProjectSnippet('user-a', p.id, [a.document.id]);
      agent.deleteDocument.mockRejectedValueOnce(new ProjectsAgentUnavailableError('down'));
      expect(await errorOf(svc.removeDocument('user-a', p.id, a.document.id))).toMatchObject({
        status: 503,
      });
      expect(await ds.getRepository(ProjectDocumentEntity).count()).toBe(1);
      expect(await storedSnippets(message)).toHaveLength(1);
    });

    it('a document: agent first, then only that document’s snippets, then the row', async () => {
      const svc = service();
      const p = await svc.create('user-a', 'Docs');
      const a = await svc.upload('user-a', p.id, upload('a.pdf', syntheticFile('pdf')));
      const b = await svc.upload('user-a', p.id, upload('b.pdf', syntheticFile('pdf', 'b')));
      const message = await threadWithProjectSnippet('user-a', p.id, [
        a.document.id,
        b.document.id,
      ]);
      const order: string[] = [];
      agent.deleteDocument.mockImplementationOnce(async () => {
        order.push('agent');
        return true;
      });
      const purge = jest.spyOn(threads, 'purgeProjectSnippets');
      purge.mockImplementationOnce(async (...args) => {
        order.push('snippets');
        // The row is still there while the snippets go: a failure here can be retried.
        expect(await ds.getRepository(ProjectDocumentEntity).countBy({ id: a.document.id })).toBe(
          1,
        );
        return ThreadsService.prototype.purgeProjectSnippets.apply(threads, args);
      });

      await svc.removeDocument('user-a', p.id, a.document.id);

      expect(order).toEqual(['agent', 'snippets']);
      expect(purge).toHaveBeenCalledWith('user-a', p.id, a.document.id);
      expect((await storedSnippets(message)).map((s) => s.metadata?.['documentId'])).toEqual([
        b.document.id,
      ]);
      expect(await ds.getRepository(ProjectDocumentEntity).countBy({ id: a.document.id })).toBe(0);
    });
  });

  describe('searchProject', () => {
    it('maps hits to project snippets with the display name, and drops unknown documents', async () => {
      const svc = service();
      const p = await svc.create('user-a', 'Docs');
      const a = await svc.upload('user-a', p.id, upload(SECRET_NAME, syntheticFile('pdf')));
      agent.search.mockResolvedValueOnce([
        { documentId: a.document.id, chunkId: 4, text: 'first chunk', score: 0.9 },
        { documentId: UNKNOWN, chunkId: 1, text: 'gone', score: 0.8 },
        { documentId: a.document.id, chunkId: 'c-7', text: 'second chunk', score: 0.5 },
      ]);
      const snippets = await svc.searchProject('user-a', p.id, 'a question', 99, {
        requestId: 'req-2',
      });
      expect(agent.search).toHaveBeenCalledWith(p.id, 'a question', 50, { requestId: 'req-2' });
      expect(snippets).toEqual<Snippet[]>([
        {
          id: 'prj-0-4',
          source: 'project',
          title: SECRET_NAME,
          url: '',
          score: 0.9,
          text: 'first chunk',
          metadata: { projectId: p.id, documentId: a.document.id },
        },
        {
          id: 'prj-1-0',
          source: 'project',
          title: SECRET_NAME,
          url: '',
          score: 0.5,
          text: 'second chunk',
          metadata: { projectId: p.id, documentId: a.document.id },
        },
      ]);
      expect(logged()).not.toContain('Confidential');
      expect(logged()).not.toContain('a question');
    });

    it('uses projects.topK by default and applies projects.scoreFloor', async () => {
      const svc = service({ topK: 6, scoreFloor: 0.6 });
      const p = await svc.create('user-a', 'Docs');
      const a = await svc.upload('user-a', p.id, upload('a.pdf', syntheticFile('pdf')));
      agent.search.mockResolvedValueOnce([
        { documentId: a.document.id, chunkId: 1, text: 'high', score: 0.9 },
        { documentId: a.document.id, chunkId: 2, text: 'low', score: 0.1 },
      ]);
      const snippets = await svc.searchProject('user-a', p.id, 'q');
      expect(agent.search.mock.calls[0][2]).toBe(6);
      expect(snippets.map((s) => s.text)).toEqual(['high']);
    });

    it('raises the default to the number of documents, up to projects.maxSources', async () => {
      const svc = service({ topK: 2, maxSources: 3, maxDocumentsPerProject: 5 });
      const p = await svc.create('user-a', 'Docs');
      for (const name of ['a.pdf', 'b.pdf']) {
        await svc.upload('user-a', p.id, upload(name, syntheticFile('pdf', name)));
      }
      agent.search.mockResolvedValue([]);
      await svc.searchProject('user-a', p.id, 'q');
      expect(agent.search.mock.calls[0][2]).toBe(2);
      for (const name of ['c.pdf', 'd.pdf']) {
        await svc.upload('user-a', p.id, upload(name, syntheticFile('pdf', name)));
      }
      await svc.searchProject('user-a', p.id, 'q');
      expect(agent.search.mock.calls[1][2]).toBe(3);
      expect(await svc.documentCount(p.id)).toBe(4);
      await svc.searchProject('user-a', p.id, 'q', 1);
      expect(agent.search.mock.calls[2][2]).toBe(1);
    });

    it('passes the agent’s errors through for the caller to map', async () => {
      const svc = service();
      const p = await svc.create('user-a', 'Docs');
      agent.search.mockRejectedValueOnce(new ProjectsAgentUnavailableError('down'));
      await expect(svc.searchProject('user-a', p.id, 'q')).rejects.toBeInstanceOf(
        ProjectsAgentUnavailableError,
      );
    });
  });

  describe('storing an answer', () => {
    const OTHER_DOCUMENT = 'cccccccc-cccc-4ccc-8ccc-cccccccccccc';

    function projectSnippet(id: string, projectId: unknown, documentId: unknown): Snippet {
      return {
        id,
        source: 'project',
        title: 'a.pdf',
        url: '',
        score: 1,
        text: 'synthetic project text',
        metadata: { projectId, documentId } as Snippet['metadata'],
      };
    }

    const agentSnippet: Snippet = {
      id: 'conf-0',
      source: 'confluence',
      title: 'A page',
      url: 'https://wiki.example.test/page',
      score: 1,
      text: 'synthetic page text',
      metadata: {},
    };

    it('liveSnippets keeps other sources and only project snippets whose rows still exist', async () => {
      const svc = service();
      const p = await svc.create('user-a', 'Docs');
      const a = await svc.upload('user-a', p.id, upload('a.pdf', syntheticFile('pdf')));
      const b = await svc.upload('user-a', p.id, upload('b.pdf', syntheticFile('pdf', 'b')));
      const other = await svc.create('user-b', 'Not yours');
      const theirs = await svc.upload('user-b', other.id, upload('c.pdf', syntheticFile('pdf')));
      await svc.removeDocument('user-a', p.id, b.document.id);

      const kept = await svc.liveSnippets('user-a', [
        agentSnippet,
        projectSnippet('prj-0-1', p.id, a.document.id),
        projectSnippet('prj-1-1', p.id, b.document.id), // deleted document
        projectSnippet('prj-2-1', p.id, OTHER_DOCUMENT), // never existed
        projectSnippet('prj-3-1', other.id, theirs.document.id), // another user's project
        projectSnippet('prj-4-1', p.id, theirs.document.id), // a document of another project
        projectSnippet('prj-5-1', undefined, a.document.id), // no project id
        projectSnippet('prj-6-1', p.id, 7), // not a string
      ]);

      expect(kept.map((s) => s.id)).toEqual(['conf-0', 'prj-0-1']);
      await svc.remove('user-a', p.id);
      expect(
        await svc.liveSnippets('user-a', [
          agentSnippet,
          projectSnippet('prj-0-1', p.id, a.document.id),
        ]),
      ).toEqual([agentSnippet]);
    });

    it('persistLiveSnippets stores what is live; without project snippets it reads nothing', async () => {
      const svc = service();
      const p = await svc.create('user-a', 'Docs');
      const a = await svc.upload('user-a', p.id, upload('a.pdf', syntheticFile('pdf')));
      const persist = jest.fn(async (snippets: Snippet[]) => snippets.length);
      const live = projectSnippet('prj-0-1', p.id, a.document.id);
      const gone = projectSnippet('prj-1-1', p.id, OTHER_DOCUMENT);

      expect(await svc.persistLiveSnippets('user-a', [agentSnippet, live, gone], persist)).toBe(2);
      expect(persist).toHaveBeenLastCalledWith([agentSnippet, live]);

      const find = jest.spyOn(ds.getRepository(ProjectEntity), 'find');
      await svc.persistLiveSnippets('user-a', [agentSnippet], persist);
      expect(persist).toHaveBeenLastCalledWith([agentSnippet]);
      expect(find).not.toHaveBeenCalled();
    });

    it('an answer stored while a document delete purges never brings its snippet back', async () => {
      const svc = service();
      const p = await svc.create('user-a', 'Docs');
      const a = await svc.upload('user-a', p.id, upload('a.pdf', syntheticFile('pdf')));
      const t = await threads.create('user-a', 'Asked the project');
      const snippet = projectSnippet('prj-0-1', p.id, a.document.id);
      const answer: { stored?: Promise<string> } = {};
      const purge = jest.spyOn(threads, 'purgeProjectSnippets');
      purge.mockImplementationOnce(async (...args) => {
        const purged = await ThreadsService.prototype.purgeProjectSnippets.apply(threads, args);
        // The answer finishes now: after the purge, while the document row still exists.
        answer.stored = svc.persistLiveSnippets('user-a', [snippet], async (snippets) => {
          const m = await threads.persistMessage({
            threadId: t.id,
            role: 'assistant',
            content: 'The answer [prj-0-1].',
            citations: [{ snippetId: 'prj-0-1', positions: [11] }],
            snippets,
          });
          return m.id;
        });
        await Promise.race([answer.stored, new Promise((r) => setTimeout(r, 50))]);
        return purged;
      });

      await svc.removeDocument('user-a', p.id, a.document.id);
      if (!answer.stored) throw new Error('the answer was never stored');
      const row = await ds
        .getRepository(MessageEntity)
        .findOneByOrFail({ id: await answer.stored });
      expect(row.snippets).toBe('');
      expect(JSON.parse(row.citations)).toEqual([{ snippetId: 'prj-0-1', positions: [11] }]);
      expect(row.content).toBe('The answer [prj-0-1].');
    });
  });

  describe('capability', () => {
    it('available only with the feature, the token and a ready agent; status is cached', async () => {
      const svc = service({ maxFileSizeMb: 7, allowedExtensions: ['pdf'] });
      expect(await svc.capability(true)).toEqual({
        available: true,
        maxFileSizeMb: 7,
        allowedExtensions: ['pdf'],
      });
      await svc.capability(true);
      expect(agent.features).toHaveBeenCalledTimes(1);
      expect((await svc.capability(false))?.available).toBe(false);

      const down = service();
      agent.features.mockResolvedValueOnce({ available: false, calculate: false });
      expect((await down.capability(true))?.available).toBe(false);

      agent.configured = false;
      expect((await service().capability(true))?.available).toBe(false);
    });

    it('offers calculate only while available and the agent calculates (#319)', async () => {
      agent.features.mockResolvedValue({ available: true, calculate: true });
      expect(await service({ allowedExtensions: ['xlsx'] }).capability(true)).toEqual({
        available: true,
        maxFileSizeMb: 1,
        allowedExtensions: ['xlsx'],
        calculate: true,
      });
      // Without the documents feature the agent is not even asked.
      agent.features.mockClear();
      expect(await service().capability(false)).not.toHaveProperty('calculate');
      expect(agent.features).not.toHaveBeenCalled();

      agent.features.mockResolvedValue({ available: false, calculate: true });
      expect(await service().capability(true)).not.toHaveProperty('calculate');
      agent.features.mockResolvedValue({ available: true, calculate: false });
      expect(await service().capability(true)).not.toHaveProperty('calculate');
    });

    it('calculationAvailable: only while projects are on and the agent calculates (#319)', async () => {
      agent.features.mockResolvedValue({ available: true, calculate: true });
      expect(await service().calculationAvailable()).toBe(true);
      expect(await service({ enabled: false }).calculationAvailable()).toBe(false);
      agent.features.mockResolvedValue({ available: true, calculate: false });
      expect(await service().calculationAvailable()).toBe(false);
      agent.features.mockResolvedValue({ available: false, calculate: true });
      expect(await service().calculationAvailable()).toBe(false);
      agent.features.mockResolvedValue({ available: true, calculate: true });
      agent.configured = false;
      expect(await service().calculationAvailable()).toBe(false);
    });
  });

  describe('calculationTargets (#319)', () => {
    it('lists every document of the project by display name, in natural order', async () => {
      const svc = service({ maxDocumentsPerProject: 10, allowedExtensions: ['xlsx', 'txt'] });
      const p = await svc.create('user-a', 'Prices');
      const names = ['period-10.xlsx', 'Period-2.xlsx', 'period-1.xlsx', 'notes.txt'];
      const ids = new Map<string, string>();
      for (const [i, name] of names.entries()) {
        const ext = name.endsWith('.txt') ? 'txt' : 'xlsx';
        const added = await svc.upload('user-a', p.id, upload(name, syntheticFile(ext, i)));
        ids.set(name, added.document.id);
      }
      agent.listDocuments.mockClear();

      const targets = await svc.calculationTargets('user-a', p.id);

      expect(targets).toEqual([
        { id: ids.get('notes.txt'), name: 'notes.txt' },
        { id: ids.get('period-1.xlsx'), name: 'period-1.xlsx' },
        { id: ids.get('Period-2.xlsx'), name: 'Period-2.xlsx' },
        { id: ids.get('period-10.xlsx'), name: 'period-10.xlsx' },
      ]);
      // The agent is not asked: a document that is not ready yet is still a target.
      expect(agent.listDocuments).not.toHaveBeenCalled();
    });

    it('answers 404 for a project of another user and an empty list for an empty project', async () => {
      const svc = service();
      const p = await svc.create('user-a', 'Empty');
      expect(await svc.calculationTargets('user-a', p.id)).toEqual([]);
      expect((await errorOf(svc.calculationTargets('user-b', p.id))).code).toBe(
        'project_not_found',
      );
    });
  });

  describe('startup orphan cleanup', () => {
    it('deletes the agent’s projects without a row, keeps the others, goes on after a failure', async () => {
      const svc = service();
      const kept = await svc.create('user-a', 'Kept');
      const keptToo = await svc.create('user-b', 'Kept too');
      const orphanA = 'eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee';
      const orphanB = 'ffffffff-ffff-4fff-bfff-ffffffffffff';
      // Two orphans of four listed projects: exactly half still counts as orphans.
      agent.listProjects.mockResolvedValueOnce([
        kept.id,
        orphanA,
        'not-a-uuid',
        keptToo.id,
        orphanB,
      ]);
      agent.deleteProject
        .mockRejectedValueOnce(new ProjectsAgentHttpError(500, ''))
        .mockResolvedValueOnce(0);
      expect(await svc.cleanupOrphans()).toBe(1);
      expect(agent.deleteProject.mock.calls.map((c) => c[0])).toEqual([orphanA, orphanB]);
      expect(await svc.requireProject('user-a', kept.id)).toBeDefined();
      expect(await svc.requireProject('user-b', keptToo.id)).toBeDefined();
    });

    it('removes nothing when more than half of the agent’s projects have no row (older database)', async () => {
      const svc = service();
      const kept = await svc.create('user-a', 'Kept');
      const newerA = 'eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee';
      const newerB = 'ffffffff-ffff-4fff-bfff-ffffffffffff';
      agent.listProjects.mockResolvedValueOnce([kept.id, newerA, newerB]);
      const warn = jest.spyOn(Logger.prototype, 'warn');
      expect(await svc.cleanupOrphans()).toBe(0);
      expect(agent.deleteProject).not.toHaveBeenCalled();
      expect(warn).toHaveBeenCalledWith({
        msg: 'project orphan cleanup skipped: most of the agent projects are unknown here',
        agentProjects: 3,
        gatewayProjects: 1,
        orphans: 2,
      });
      expect(logged()).not.toContain('Kept');
    });

    it('removes nothing when the gateway has no projects but the agent has (wrong database)', async () => {
      const svc = service();
      agent.listProjects.mockResolvedValueOnce([
        'eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee',
        'ffffffff-ffff-4fff-bfff-ffffffffffff',
      ]);
      const warn = jest.spyOn(Logger.prototype, 'warn');
      expect(await svc.cleanupOrphans()).toBe(0);
      expect(agent.deleteProject).not.toHaveBeenCalled();
      expect(warn).toHaveBeenCalledWith(
        expect.objectContaining({ agentProjects: 2, gatewayProjects: 0 }),
      );
    });

    it('always logs how many orphans it removed', async () => {
      const svc = service();
      const kept = await svc.create('user-a', 'Kept');
      const log = jest.spyOn(Logger.prototype, 'log');
      agent.listProjects.mockResolvedValueOnce([kept.id, 'eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee']);
      expect(await svc.cleanupOrphans()).toBe(1);
      expect(log).toHaveBeenCalledWith(
        expect.objectContaining({ msg: 'project orphan cleanup done', orphans: 1, removed: 1 }),
      );
      log.mockClear();
      agent.listProjects.mockResolvedValueOnce([kept.id]);
      expect(await svc.cleanupOrphans()).toBe(0);
      expect(log).toHaveBeenCalledWith(
        expect.objectContaining({ msg: 'project orphan cleanup done', orphans: 0, removed: 0 }),
      );
    });

    it('never blocks or fails the boot, and does nothing without a token', async () => {
      agent.listProjects.mockRejectedValue(new ProjectsAgentHttpError(500, ''));
      expect(() => service().onApplicationBootstrap()).not.toThrow();
      await new Promise((r) => setImmediate(r));
      expect(agent.listProjects).toHaveBeenCalledTimes(1);

      agent.configured = false;
      service().onApplicationBootstrap();
      service({ enabled: false }).onApplicationBootstrap();
      expect(agent.listProjects).toHaveBeenCalledTimes(1);
    });
  });

  describe('the files of a chat (#413)', () => {
    const SECRET_QUESTION = 'Synthetic question about the merger';

    async function chat(userId = 'user-a', title = 'Synthetic chat'): Promise<string> {
      return (await threads.create(userId, title)).id;
    }

    /** A service whose thread removal listener is registered, as Nest does at boot. */
    function wired(over: Partial<ProjectsConfig> = {}): ProjectsService {
      const svc = service(over);
      svc.onModuleInit();
      return svc;
    }

    it('finds or creates one hidden project per thread, also for parallel calls', async () => {
      const svc = service();
      const threadId = await chat();
      const results = await Promise.all([
        svc.conversation('user-a', threadId),
        svc.conversation('user-a', threadId),
      ]);
      expect(results.map((r) => r.created).sort()).toEqual([false, true]);
      expect(results[0].project.id).toBe(results[1].project.id);
      expect(results[0].project).toMatchObject({ documentCount: 0, totalBytes: 0 });
      expect(results[0].project.inbox).toBeUndefined();
      const again = await svc.conversation('user-a', threadId);
      expect(again).toEqual({
        project: expect.objectContaining({ id: results[0].project.id }),
        created: false,
      });
      const rows = await ds.getRepository(ProjectEntity).find();
      expect(rows.map((r) => [r.userId, r.threadId, r.name])).toEqual([
        ['user-a', threadId, 'Chat files'],
      ]);
      // Another thread gets its own project.
      const other = await svc.conversation('user-a', await chat());
      expect(other.created).toBe(true);
      expect(other.project.id).not.toBe(results[0].project.id);
    });

    it('two gateway processes racing end with one project (the unique index)', async () => {
      const threadId = await chat();
      const [a, b] = await Promise.all([
        service().conversation('user-a', threadId),
        service().conversation('user-a', threadId),
      ]);
      expect(a.project.id).toBe(b.project.id);
      expect([a.created, b.created].sort()).toEqual([false, true]);
      expect(await ds.getRepository(ProjectEntity).countBy({ threadId })).toBe(1);
    });

    it('404 thread_not_found for another user’s or an unknown thread; 404 projects_disabled when off', async () => {
      const svc = service();
      const theirs = await chat('user-b');
      for (const threadId of [theirs, UNKNOWN]) {
        expect(await errorOf(svc.conversation('user-a', threadId))).toMatchObject({
          status: 404,
          code: 'thread_not_found',
        });
        expect(await errorOf(svc.conversationDetail('user-a', threadId))).toMatchObject({
          status: 404,
          code: 'thread_not_found',
        });
      }
      const off = service({ enabled: false });
      const mine = await chat();
      expect(await errorOf(off.conversation('user-a', mine))).toMatchObject({
        status: 404,
        code: 'projects_disabled',
      });
      expect(await errorOf(off.conversationDetail('user-a', mine))).toMatchObject({
        code: 'projects_disabled',
      });
      expect(await off.conversationProjectId('user-a', mine)).toBeNull();
      expect(await ds.getRepository(ProjectEntity).count()).toBe(0);
    });

    it('detail: 404 project_not_found while the chat has no files, then its documents', async () => {
      const svc = service();
      const threadId = await chat();
      expect(await errorOf(svc.conversationDetail('user-a', threadId))).toMatchObject({
        status: 404,
        code: 'project_not_found',
      });
      const { project } = await svc.conversation('user-a', threadId);
      const up = await svc.upload('user-a', project.id, upload(SECRET_NAME, syntheticFile('pdf')));
      agent.listDocuments.mockResolvedValue([
        { id: up.document.id, status: 'ready', errorCode: null },
      ]);
      const detail = await svc.conversationDetail('user-a', threadId, { requestId: 'req-9' });
      expect(detail.project).toMatchObject({ id: project.id, documentCount: 1 });
      expect(detail.documents).toEqual([
        expect.objectContaining({ id: up.document.id, name: SECRET_NAME, status: 'ready' }),
      ]);
      expect(agent.listDocuments).toHaveBeenCalledWith(project.id, { requestId: 'req-9' });
    });

    it('is hidden from the list and does not count toward maxProjectsPerUser', async () => {
      const svc = service({ maxProjectsPerUser: 1 });
      const own = await svc.create('user-a', 'Own');
      const { project } = await svc.conversation('user-a', await chat());
      await svc.conversation('user-a', await chat());
      expect((await svc.list('user-a')).map((p) => p.id)).toEqual([own.id]);
      expect(await errorOf(svc.create('user-a', 'Second'))).toMatchObject({
        status: 409,
        code: 'project_limit_reached',
      });
      // Still the caller's own project for the upload guard, nobody else's.
      await expect(svc.requireOwnedProject('user-a', project.id)).resolves.toBeUndefined();
      expect(await errorOf(svc.requireOwnedProject('user-b', project.id))).toMatchObject({
        code: 'project_not_found',
      });
    });

    it('is no regular project: requireProject, rename, remove, calculations and a project search are 404', async () => {
      const svc = service();
      const threadId = await chat();
      const { project } = await svc.conversation('user-a', threadId);
      const up = await svc.upload('user-a', project.id, upload('a.pdf', syntheticFile('pdf')));
      for (const call of [
        svc.requireProject('user-a', project.id),
        svc.rename('user-a', project.id, 'Mine now'),
        svc.remove('user-a', project.id),
        svc.calculationTargets('user-a', project.id),
        svc.searchProject('user-a', project.id, 'q'),
      ]) {
        expect(await errorOf(call)).toMatchObject({ status: 404, code: 'project_not_found' });
      }
      expect(agent.deleteProject).not.toHaveBeenCalled();
      expect(agent.search).not.toHaveBeenCalled();
      expect(
        await ds.getRepository(ProjectEntity).findOneByOrFail({ id: project.id }),
      ).toMatchObject({ name: 'Chat files', threadId });
      // A regular project is no chat project either.
      const own = await svc.create('user-a', 'Own');
      expect(
        await errorOf(svc.searchProject('user-a', own.id, 'q', undefined, {}, 'conversation')),
      ).toMatchObject({ status: 404, code: 'project_not_found' });
      // What the chat needs still works: status, and removing one file (a chip).
      expect((await svc.detail('user-a', project.id)).documents).toHaveLength(1);
      await svc.removeDocument('user-a', project.id, up.document.id);
      expect(await svc.documentCount(project.id)).toBe(0);
    });

    it('once the chat is gone, an upload or a search of its project is 404 thread_not_found', async () => {
      const svc = service();
      const threadId = await chat();
      const { project } = await svc.conversation('user-a', threadId);
      await svc.upload('user-a', project.id, upload('a.pdf', syntheticFile('pdf')));
      agent.putDocument.mockClear();
      // Gone as after a prune whose delete has not run yet.
      await ds.getRepository(ThreadEntity).delete({ id: threadId });
      expect(
        await errorOf(svc.upload('user-a', project.id, upload('b.pdf', syntheticFile('pdf', 2)))),
      ).toMatchObject({ status: 404, code: 'thread_not_found' });
      expect(agent.putDocument).not.toHaveBeenCalled();
      expect(
        await errorOf(svc.searchProject('user-a', project.id, 'q', undefined, {}, 'conversation')),
      ).toMatchObject({ status: 404, code: 'thread_not_found' });
      expect(agent.search).not.toHaveBeenCalled();
      expect(await svc.documentCount(project.id)).toBe(1);
    });

    /** Makes the next `projects.insert` wait until the returned release is called. */
    function holdNextProjectInsert(): () => void {
      const repo = ds.getRepository(ProjectEntity);
      const original = repo.insert.bind(repo);
      let release!: () => void;
      const gate = new Promise<void>((r) => (release = r));
      jest.spyOn(repo, 'insert').mockImplementationOnce(async (entity) => {
        await gate;
        return original(entity);
      });
      return release;
    }

    it('a chat delete while its project is being created leaves neither behind', async () => {
      const svc = wired();
      const threadId = await chat();
      const release = holdNextProjectInsert();
      // Past its thread check, waiting in the insert.
      const creating = svc.conversation('user-a', threadId);
      for (let i = 0; i < 5; i += 1) await new Promise((r) => setImmediate(r));
      const removing = threads.remove('user-a', threadId);
      for (let i = 0; i < 5; i += 1) await new Promise((r) => setImmediate(r));
      // The delete waits for the creation (same user, one at a time).
      expect(await ds.getRepository(ThreadEntity).countBy({ id: threadId })).toBe(1);
      release();
      const created = await creating;
      await removing;
      expect(created.created).toBe(true);
      expect(agent.deleteProject).toHaveBeenCalledWith(created.project.id, {});
      expect(await ds.getRepository(ThreadEntity).countBy({ id: threadId })).toBe(0);
      expect(await ds.getRepository(ProjectEntity).count()).toBe(0);
    });

    it('a creation that comes after the chat delete is 404 thread_not_found', async () => {
      const svc = wired();
      const threadId = await chat();
      await threads.remove('user-a', threadId);
      expect(await errorOf(svc.conversation('user-a', threadId))).toMatchObject({
        code: 'thread_not_found',
      });
      expect(await ds.getRepository(ProjectEntity).count()).toBe(0);
    });

    it('its files count toward maxBytesPerUser and obey maxDocumentsPerProject', async () => {
      const svc = service({ maxBytesPerUser: 100, maxDocumentsPerProject: 1 });
      const { project } = await svc.conversation('user-a', await chat());
      const big = Buffer.concat([syntheticFile('txt'), Buffer.alloc(40, 0x20)]);
      await svc.upload('user-a', project.id, upload('a.txt', big));
      expect(
        await errorOf(svc.upload('user-a', project.id, upload('b.txt', syntheticFile('txt', 2)))),
      ).toMatchObject({ code: 'project_document_limit_reached' });
      const own = await svc.create('user-a', 'Own');
      expect(
        await errorOf(
          svc.upload('user-a', own.id, upload('c.txt', Buffer.concat([big, Buffer.from('x')]))),
        ),
      ).toMatchObject({ code: 'project_storage_limit_reached' });
    });

    it('conversationProjectId: the project only while it holds a document, only the owner’s', async () => {
      const svc = service();
      const threadId = await chat();
      expect(await svc.conversationProjectId('user-a', threadId)).toBeNull();
      const { project } = await svc.conversation('user-a', threadId);
      expect(await svc.conversationProjectId('user-a', threadId)).toBeNull();
      await svc.upload('user-a', project.id, upload('a.pdf', syntheticFile('pdf')));
      expect(await svc.conversationProjectId('user-a', threadId)).toBe(project.id);
      expect(await svc.conversationProjectId('user-b', threadId)).toBeNull();
    });

    it('searchProject with source conversation: cnv- ids, the document name, url empty', async () => {
      const svc = service();
      const { project } = await svc.conversation('user-a', await chat());
      const a = await svc.upload('user-a', project.id, upload(SECRET_NAME, syntheticFile('pdf')));
      agent.search.mockResolvedValueOnce([
        { documentId: a.document.id, chunkId: 3, text: 'synthetic chunk', score: 0.7 },
      ]);
      const snippets = await svc.searchProject(
        'user-a',
        project.id,
        SECRET_QUESTION,
        undefined,
        {},
        'conversation',
      );
      expect(snippets).toEqual<Snippet[]>([
        {
          id: 'cnv-0-3',
          source: 'conversation',
          title: SECRET_NAME,
          url: '',
          score: 0.7,
          text: 'synthetic chunk',
          metadata: { projectId: project.id, documentId: a.document.id },
        },
      ]);
      expect(logged()).not.toContain('Confidential');
      expect(logged()).not.toContain('merger');
    });

    it('removing a file purges its conversation snippets from stored messages and from new answers', async () => {
      const svc = service();
      const threadId = await chat();
      const { project } = await svc.conversation('user-a', threadId);
      const a = await svc.upload('user-a', project.id, upload('a.pdf', syntheticFile('pdf')));
      const snippet: Snippet = {
        id: 'cnv-0-1',
        source: 'conversation',
        title: 'a.pdf',
        url: '',
        score: 1,
        text: 'synthetic chat file text',
        metadata: { projectId: project.id, documentId: a.document.id },
      };
      const message = await threads.persistMessage({
        threadId,
        role: 'assistant',
        content: 'Answer [cnv-0-1].',
        snippets: [snippet],
      });
      expect(await svc.liveSnippets('user-a', [snippet])).toEqual([snippet]);
      await svc.removeDocument('user-a', project.id, a.document.id);
      expect(
        (await ds.getRepository(MessageEntity).findOneByOrFail({ id: message.id })).snippets,
      ).toBe('');
      expect(await svc.liveSnippets('user-a', [snippet])).toEqual([]);
      const persist = jest.fn(async (kept: Snippet[]) => kept);
      expect(await svc.persistLiveSnippets('user-a', [snippet], persist)).toEqual([]);
    });

    it('deleting the chat deletes its project at the agent first, then the thread', async () => {
      const svc = wired();
      const threadId = await chat();
      const { project } = await svc.conversation('user-a', threadId);
      await svc.upload('user-a', project.id, upload(SECRET_NAME, syntheticFile('pdf')));
      let threadDuringAgentCall = -1;
      agent.deleteProject.mockImplementationOnce(async () => {
        threadDuringAgentCall = await ds.getRepository(ThreadEntity).countBy({ id: threadId });
        return 1;
      });
      await threads.remove('user-a', threadId);
      expect(agent.deleteProject).toHaveBeenCalledWith(project.id, {});
      expect(threadDuringAgentCall).toBe(1);
      expect(await ds.getRepository(ThreadEntity).countBy({ id: threadId })).toBe(0);
      expect(await ds.getRepository(ProjectEntity).count()).toBe(0);
      expect(await ds.getRepository(ProjectDocumentEntity).count()).toBe(0);
      expect(logged()).not.toContain('Confidential');
      // A chat without files is deleted without asking the agent.
      agent.deleteProject.mockClear();
      await threads.remove('user-a', await chat());
      expect(agent.deleteProject).not.toHaveBeenCalled();
    });

    it('503 and nothing deleted while the agent cannot be reached', async () => {
      const svc = wired();
      const threadId = await chat();
      const { project } = await svc.conversation('user-a', threadId);
      await svc.upload('user-a', project.id, upload('a.pdf', syntheticFile('pdf')));
      await threads.persistMessage({ threadId, role: 'user', content: 'hello' });
      agent.deleteProject.mockRejectedValueOnce(new ProjectsAgentUnavailableError('unreachable'));
      expect(await errorOf(threads.remove('user-a', threadId))).toMatchObject({
        status: 503,
        code: 'project_agent_unavailable',
      });
      expect(await ds.getRepository(ThreadEntity).countBy({ id: threadId })).toBe(1);
      expect(await ds.getRepository(MessageEntity).countBy({ threadId })).toBe(1);
      expect(await ds.getRepository(ProjectEntity).countBy({ id: project.id })).toBe(1);
      expect(await ds.getRepository(ProjectDocumentEntity).countBy({ projectId: project.id })).toBe(
        1,
      );
    });

    it('while projects are turned off, a chat is deleted even when its files cannot be', async () => {
      const threadId = await chat();
      const { project } = await service().conversation('user-a', threadId);
      wired({ enabled: false });
      agent.deleteProject.mockRejectedValueOnce(new ProjectsAgentUnavailableError('unreachable'));
      await threads.remove('user-a', threadId);
      expect(await ds.getRepository(ThreadEntity).countBy({ id: threadId })).toBe(0);
      // Left for the startup sweep.
      expect(await ds.getRepository(ProjectEntity).countBy({ id: project.id })).toBe(1);
    });

    /** A ThreadsService with `lastN` 1 and a wired ProjectsService on it: the next create prunes. */
    function pruningPair(): ThreadsService & { projectsOfIt: ProjectsService } {
      const pruning = new ThreadsService(
        {
          get: (key: string) =>
            key === 'threads'
              ? { lastN: 1, followupContextTurns: 1, autoTitleMaxChars: 60 }
              : undefined,
        } as unknown as ConfigService,
        ds.getRepository(ThreadEntity),
        ds.getRepository(MessageEntity),
      );
      const projectsOfIt = new ProjectsService(
        baseConfig(),
        ds.getRepository(ProjectEntity),
        ds.getRepository(ProjectDocumentEntity),
        agent as unknown as ProjectsAgentClient,
        pruning,
        1,
      );
      projectsOfIt.onModuleInit();
      return Object.assign(pruning, { projectsOfIt });
    }

    /** Waits (a bounded number of turns) until `done` holds, for work started in the background. */
    async function until(done: () => Promise<boolean> | boolean): Promise<void> {
      for (let i = 0; i < 200; i += 1) {
        if (await done()) return;
        await new Promise((r) => setTimeout(r, 1));
      }
      throw new Error('the background work did not finish');
    }

    it('pruning deletes the files of pruned chats in the background, best effort, ids only in the log', async () => {
      const svc = service();
      const first = await chat('user-a', SECRET_NAME);
      await new Promise((r) => setTimeout(r, 3));
      const second = await chat('user-a', 'second');
      const firstProject = (await svc.conversation('user-a', first)).project;
      const secondProject = (await svc.conversation('user-a', second)).project;
      const pruning = pruningPair();
      agent.deleteProject.mockRejectedValueOnce(new ProjectsAgentUnavailableError('unreachable'));
      await new Promise((r) => setTimeout(r, 3));
      const newest = await pruning.create('user-a', 'newest');
      expect(newest.title).toBe('newest');
      expect(await ds.getRepository(ThreadEntity).countBy({ userId: 'user-a' })).toBe(1);
      const warned = (): Record<string, unknown>[] =>
        logs[1].mock.calls.map((c) => c[0] as Record<string, unknown>);
      await until(() =>
        warned().some((w) => w['msg'] === 'project of a pruned chat left for the sweep'),
      );
      await until(async () => (await ds.getRepository(ProjectEntity).count()) === 1);
      expect(agent.deleteProject.mock.calls.map((c) => c[0]).sort()).toEqual(
        [firstProject.id, secondProject.id].sort(),
      );
      // One delete failed: that project is left for the sweep, the other is gone.
      expect(warned()).toContainEqual(
        expect.objectContaining({
          msg: 'project of a pruned chat left for the sweep',
          userId: 'user-a',
          outcome: expect.any(String),
        }),
      );
      expect(logged()).not.toContain('Confidential');
    });

    it('an agent delete that never answers does not delay the new chat that pruned', async () => {
      const svc = service();
      const old = await chat('user-a', 'old');
      const { project } = await svc.conversation('user-a', old);
      const pruning = pruningPair();
      agent.deleteProject.mockImplementation(() => new Promise<number>(() => undefined));
      await new Promise((r) => setTimeout(r, 3));
      const newest = await pruning.create('user-a', 'newest');
      expect(newest.title).toBe('newest');
      expect(await ds.getRepository(ThreadEntity).countBy({ id: old })).toBe(0);
      await until(() => agent.deleteProject.mock.calls.length === 1);
      expect(agent.deleteProject).toHaveBeenCalledWith(project.id, {});
      // Still waiting for the agent: the row stays until it answers (or the sweep runs).
      expect(await ds.getRepository(ProjectEntity).countBy({ id: project.id })).toBe(1);
    });

    it('a chat pruned while its project is being created loses that project too', async () => {
      const old = await chat('user-a', 'old');
      const pruning = pruningPair();
      // The same service (and so the same per-user queue) as the prune's listener.
      const svc = pruning.projectsOfIt;
      const release = holdNextProjectInsert();
      const creating = svc.conversation('user-a', old);
      for (let i = 0; i < 5; i += 1) await new Promise((r) => setImmediate(r));
      await new Promise((r) => setTimeout(r, 3));
      // Prunes `old` (rows gone at once); its project's delete waits in the queue.
      await pruning.create('user-a', 'newest');
      expect(await ds.getRepository(ThreadEntity).countBy({ id: old })).toBe(0);
      release();
      const created = await creating;
      await until(async () => (await ds.getRepository(ProjectEntity).count()) === 0);
      expect(agent.deleteProject).toHaveBeenCalledWith(created.project.id, {});
    });

    it('the startup sweep removes the projects whose chat is gone and keeps the others', async () => {
      const svc = service();
      const live = await chat();
      const gone = await chat();
      const kept = (await svc.conversation('user-a', live)).project;
      const orphan = (await svc.conversation('user-a', gone)).project;
      const ordinary = await svc.create('user-a', 'Own');
      await ds.getRepository(ThreadEntity).delete({ id: gone });
      expect(await svc.sweepConversations()).toBe(1);
      expect(agent.deleteProject.mock.calls.map((c) => c[0])).toEqual([orphan.id]);
      const left = (await ds.getRepository(ProjectEntity).find()).map((r) => r.id).sort();
      expect(left).toEqual([kept.id, ordinary.id].sort());
    });

    it('the sweep stops while the agent cannot be reached, and runs at boot before the orphan cleanup', async () => {
      const svc = service();
      const gone = await chat();
      const orphan = (await svc.conversation('user-a', gone)).project;
      await ds.getRepository(ThreadEntity).delete({ id: gone });
      agent.deleteProject.mockRejectedValueOnce(new ProjectsAgentUnavailableError('unreachable'));
      await expect(svc.sweepConversations()).rejects.toMatchObject({ status: 503 });
      expect(await ds.getRepository(ProjectEntity).countBy({ id: orphan.id })).toBe(1);

      const order: string[] = [];
      agent.deleteProject.mockImplementation(async (pid: string) => {
        order.push(`delete ${pid}`);
        return 0;
      });
      agent.listProjects.mockImplementation(async () => {
        order.push('list');
        return [];
      });
      svc.onApplicationBootstrap();
      for (let i = 0; i < 20 && !order.includes('list'); i += 1) {
        await new Promise((r) => setImmediate(r));
      }
      expect(order).toEqual([`delete ${orphan.id}`, 'list']);
      expect(await ds.getRepository(ProjectEntity).countBy({ id: orphan.id })).toBe(0);
    });

    it('the files of gone chats no longer count toward maxBytesPerUser', async () => {
      const svc = service({ maxBytesPerUser: 100 });
      const gone = await chat();
      const { project } = await svc.conversation('user-a', gone);
      const big = Buffer.concat([syntheticFile('txt'), Buffer.alloc(40, 0x20)]);
      await svc.upload('user-a', project.id, upload('a.txt', big));
      const own = await svc.create('user-a', 'Own');
      const next = Buffer.concat([big, Buffer.from('x')]);
      expect(await errorOf(svc.upload('user-a', own.id, upload('b.txt', next)))).toMatchObject({
        code: 'project_storage_limit_reached',
      });
      await ds.getRepository(ThreadEntity).delete({ id: gone });
      const stored = await svc.upload('user-a', own.id, upload('b.txt', next));
      expect(stored.outcome).toBe('added');
    });

    it('sweeps at boot while projects are off too (with the agent token), without the orphan cleanup', async () => {
      const on = service();
      const gone = await chat();
      const orphan = (await on.conversation('user-a', gone)).project;
      await ds.getRepository(ThreadEntity).delete({ id: gone });
      const off = service({ enabled: false });
      off.onApplicationBootstrap();
      try {
        await until(async () => (await ds.getRepository(ProjectEntity).count()) === 0);
        expect(agent.deleteProject).toHaveBeenCalledWith(orphan.id, {});
        expect(agent.listProjects).not.toHaveBeenCalled();
      } finally {
        off.onModuleDestroy();
      }
    });

    it('sweeps again every CONVERSATION_SWEEP_INTERVAL_MS (an unref’d timer, cleared on shutdown)', async () => {
      const unref = jest.fn();
      const handle = { unref } as unknown as ReturnType<typeof setInterval>;
      let tick: (() => void) | undefined;
      const setIntervalSpy = jest.spyOn(global, 'setInterval').mockImplementation(((
        fn: () => void,
        ms?: number,
      ) => {
        expect(ms).toBe(CONVERSATION_SWEEP_INTERVAL_MS);
        tick = fn;
        return handle;
      }) as unknown as typeof setInterval);
      const clearIntervalSpy = jest
        .spyOn(global, 'clearInterval')
        .mockImplementation(() => undefined);
      const svc = service();
      svc.onApplicationBootstrap();
      expect(setIntervalSpy).toHaveBeenCalledTimes(1);
      expect(unref).toHaveBeenCalled();
      expect(CONVERSATION_SWEEP_INTERVAL_MS).toBe(60 * 60_000);
      await until(() => agent.listProjects.mock.calls.length === 1);

      // A chat that goes later, while the gateway runs, is swept at the next tick.
      const gone = await chat();
      const orphan = (await svc.conversation('user-a', gone)).project;
      await ds.getRepository(ThreadEntity).delete({ id: gone });
      tick?.();
      await until(async () => (await ds.getRepository(ProjectEntity).count()) === 0);
      expect(agent.deleteProject).toHaveBeenCalledWith(orphan.id, {});

      svc.onModuleDestroy();
      expect(clearIntervalSpy).toHaveBeenCalledWith(handle);
      // No timer without the agent's token.
      setIntervalSpy.mockClear();
      agent.configured = false;
      service().onApplicationBootstrap();
      expect(setIntervalSpy).not.toHaveBeenCalled();
    });
  });
});
