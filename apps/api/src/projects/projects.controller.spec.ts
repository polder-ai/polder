/**
 * /api/projects over HTTP: the real controller, guards, FileInterceptor and ProjectsService
 * (in-memory database, fake agent client). Pins the guard order (projects_disabled, then the
 * documents feature, then ownership, all before multer buffers an upload), the status codes,
 * the multipart limits, UTF-8 file names, multer's 413 carrying a code, and multer's size cap
 * following the runtime setting `projects.maxFileSizeMb` (#307), and the routes of a chat's
 * project (#413): found or created, hidden from the list, matched before the `:pid` routes,
 * and the memory budget of uploads in flight (#386): 503 `upload_busy`, 411, 413 before the
 * body, and the reservation released after every outcome, an abort included.
 */

import { type ClientRequest, request as httpRequest, type Server } from 'node:http';
import type { AddressInfo } from 'node:net';

import {
  type ArgumentsHost,
  INestApplication,
  Logger,
  PayloadTooLargeException,
} from '@nestjs/common';
import { ConfigService } from '@nestjs/config';
import { Test } from '@nestjs/testing';
import type { NextFunction, Request, Response } from 'express';
import request from 'supertest';

import { AccessPolicyService } from '../access/access-policy.service';
import {
  ACTOR,
  REQUIRED_GROUP,
  accessHarness,
  customRole,
  testSettings,
  type AccessHarness,
} from '../access/access.test-utils';
import type { ProjectsConfig } from '../config/configuration';
import { MessageEntity } from '../persistence/entities/message.entity';
import { ProjectDocumentEntity } from '../persistence/entities/project-document.entity';
import { ProjectEntity } from '../persistence/entities/project.entity';
import { ThreadEntity } from '../persistence/entities/thread.entity';
import { ThreadsService } from '../threads/threads.service';

import type { ProjectsAgentClient } from './projects.client';
import { ProjectsController } from './projects.controller';
import {
  PROJECT_UPLOAD_MULTIPART_LIMITS,
  ProjectOwnerGuard,
  ProjectsEnabledGuard,
  ProjectUploadLimitInterceptor,
  ProjectUploadTooLargeFilter,
  projectUploadLimits,
} from './projects.guards';
import { ProjectsService } from './projects.service';
import { syntheticFile } from './projects.test-utils';
import { UploadMemoryBudget, UploadMemoryInterceptor } from './upload-budget';

const FINANCE = 'Team_Finance';

/** Stands in for the AuthGuard and the IdentityMiddleware. */
function fakeSession(req: Request, _res: Response, next: NextFunction): void {
  const groups = req.header('x-test-groups');
  (req as Request & { session?: unknown }).session = {
    sub: 'sub',
    authorized: true,
    groups: groups ? groups.split(',') : [REQUIRED_GROUP],
    iat: 0,
    exp: 0,
  };
  (req as Request & { userId?: string }).userId = req.header('x-test-user') ?? 'user-a';
  next();
}

describe('/api/projects over HTTP', () => {
  let h: AccessHarness;
  let app: INestApplication;
  let agent: {
    configured: boolean;
    status: jest.Mock;
    listProjects: jest.Mock;
    putDocument: jest.Mock;
    listDocuments: jest.Mock;
    deleteDocument: jest.Mock;
    deleteProject: jest.Mock;
    search: jest.Mock;
  };
  let svc: ProjectsService;
  let threads: ThreadsService;
  /** The memory budget of uploads in flight (#386), shared by every upload of the app. */
  let budget: UploadMemoryBudget;
  /** The runtime setting `projects.maxFileSizeMb` as the service reads it, per upload. */
  let maxFileSizeMb: number;

  beforeAll(() => {
    for (const level of ['log', 'warn', 'error', 'debug'] as const) {
      jest.spyOn(Logger.prototype, level).mockImplementation(() => undefined);
    }
  });
  afterAll(() => jest.restoreAllMocks());

  async function boot(
    over: Partial<ProjectsConfig> = {},
    access: { enabled: boolean } = { enabled: false },
  ): Promise<void> {
    h = await accessHarness(testSettings({ access }));
    maxFileSizeMb = over.maxFileSizeMb ?? 1;
    if (access.enabled) await h.policy.createRole(customRole({ groupName: FINANCE }), ACTOR);
    agent = {
      configured: true,
      status: jest.fn().mockResolvedValue(true),
      listProjects: jest.fn().mockResolvedValue([]),
      putDocument: jest.fn(async (_pid: string, did: string, _ext: string, b: Buffer) => ({
        id: did,
        status: 'queued',
        sha256: '',
        sizeBytes: b.length,
      })),
      listDocuments: jest.fn().mockResolvedValue([]),
      deleteDocument: jest.fn().mockResolvedValue(true),
      deleteProject: jest.fn().mockResolvedValue(0),
      search: jest.fn().mockResolvedValue([]),
    };
    threads = new ThreadsService(
      { get: () => undefined } as unknown as ConfigService,
      h.ds.getRepository(ThreadEntity),
      h.ds.getRepository(MessageEntity),
    );
    svc = new ProjectsService(
      {
        enabled: true,
        maxFileSizeMb: 1,
        allowedExtensions: ['pdf', 'docx', 'xlsx', 'txt', 'md', 'html'],
        maxDocumentsPerProject: 10,
        maxProjectsPerUser: 10,
        maxBytesPerUser: 10_000_000,
        timeoutMs: 1000,
        topK: 8,
        maxSources: 16,
        scoreFloor: null,
        ...over,
      },
      h.ds.getRepository(ProjectEntity),
      h.ds.getRepository(ProjectDocumentEntity),
      agent as unknown as ProjectsAgentClient,
      threads,
      () => maxFileSizeMb,
    );
    budget = new UploadMemoryBudget({
      maxUploadMemoryMb: over.maxUploadMemoryMb,
      uploadTimeoutMs: over.uploadTimeoutMs,
    });
    const moduleRef = await Test.createTestingModule({
      controllers: [ProjectsController],
      providers: [
        { provide: ProjectsService, useValue: svc },
        ProjectsEnabledGuard,
        ProjectOwnerGuard,
        ProjectUploadLimitInterceptor,
        { provide: UploadMemoryBudget, useValue: budget },
        UploadMemoryInterceptor,
        { provide: AccessPolicyService, useValue: h.policy },
      ],
    }).compile();
    app = moduleRef.createNestApplication({ logger: false });
    app.use(fakeSession);
    await app.init();
  }

  afterEach(async () => {
    await app?.close();
    if (h?.ds.isInitialized) await h.ds.destroy();
  });

  const http = () => request(app.getHttpServer());

  async function createProject(name = 'Synthetic project', user = 'user-a'): Promise<string> {
    const res = await http().post('/api/projects').set('x-test-user', user).send({ name });
    expect(res.status).toBe(201);
    return res.body.project.id as string;
  }

  it('has exactly one file part and nothing else', () => {
    expect(PROJECT_UPLOAD_MULTIPART_LIMITS).toEqual({
      files: 1,
      fields: 0,
      parts: 1,
      headerPairs: 20,
    });
  });

  describe('enabled, access off', () => {
    beforeEach(() => boot());

    it('POST /inbox: 201 then 200 with the same project, one per owner, rename 409', async () => {
      const [first, second] = await Promise.all([
        http().post('/api/projects/inbox'),
        http().post('/api/projects/inbox'),
      ]);
      expect([first.status, second.status].sort()).toEqual([200, 201]);
      expect(first.body.project.id).toBe(second.body.project.id);
      expect(first.body.project).toMatchObject({ inbox: true, documentCount: 0 });
      const pid = first.body.project.id as string;

      const other = await http().post('/api/projects/inbox').set('x-test-user', 'user-b');
      expect(other.status).toBe(201);
      expect(other.body.project.id).not.toBe(pid);
      expect((await http().get(`/api/projects/${pid}`).set('x-test-user', 'user-b')).status).toBe(
        404,
      );

      const renamed = await http().patch(`/api/projects/${pid}`).send({ name: 'Other' });
      expect(renamed.status).toBe(409);
      expect(renamed.body.code).toBe('project_inbox_rename_refused');

      const up = await http()
        .post(`/api/projects/${pid}/documents`)
        .attach('file', syntheticFile('pdf'), 'Synthetic.pdf');
      expect(up.status).toBe(202);
      expect(up.body.project).toMatchObject({ id: pid, inbox: true, documentCount: 1 });

      expect((await http().delete(`/api/projects/${pid}`)).status).toBe(200);
      const again = await http().post('/api/projects/inbox');
      expect(again.status).toBe(201);
      expect(again.body.project.id).not.toBe(pid);
    });

    it('POST /conversations/:threadId: 201 then 200, hidden from the list, files via :pid (#413)', async () => {
      const thread = await threads.create('user-a', 'Synthetic chat');
      const path = `/api/projects/conversations/${thread.id}`;
      const none = await http().get(path);
      expect(none.status).toBe(404);
      expect(none.body.code).toBe('project_not_found');

      const [first, second] = await Promise.all([http().post(path), http().post(path)]);
      expect([first.status, second.status].sort()).toEqual([200, 201]);
      expect(first.body.project.id).toBe(second.body.project.id);
      expect(first.body.project).toMatchObject({ documentCount: 0, totalBytes: 0 });
      expect(first.body.project.inbox).toBeUndefined();
      const pid = first.body.project.id as string;
      expect((await http().get('/api/projects')).body.projects).toEqual([]);

      const up = await http()
        .post(`/api/projects/${pid}/documents`)
        .attach('file', syntheticFile('pdf'), 'Synthetic.pdf');
      expect(up.status).toBe(202);
      const detail = await http().get(path);
      expect(detail.status).toBe(200);
      expect(detail.body.project).toMatchObject({ id: pid, documentCount: 1 });
      expect(detail.body.documents).toEqual([
        expect.objectContaining({ id: up.body.document.id, projectId: pid }),
      ]);

      // No regular project: no rename, no delete through :pid; removing a file (a chip) works.
      for (const res of [
        await http().patch(`/api/projects/${pid}`).send({ name: 'Mine now' }),
        await http().delete(`/api/projects/${pid}`),
      ]) {
        expect(res.status).toBe(404);
        expect(res.body.code).toBe('project_not_found');
      }
      expect(agent.deleteProject).not.toHaveBeenCalled();
      const removed = await http().delete(`/api/projects/${pid}/documents/${up.body.document.id}`);
      expect(removed.status).toBe(200);
      expect(removed.body.project).toMatchObject({ id: pid, documentCount: 0 });
    });

    it('POST and GET /conversations/:threadId: 404 thread_not_found for another user’s or an unknown thread', async () => {
      const thread = await threads.create('user-b', 'Their chat');
      for (const id of [thread.id, 'documents', 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa']) {
        for (const res of [
          await http().post(`/api/projects/conversations/${id}`),
          await http().get(`/api/projects/conversations/${id}`),
        ]) {
          expect(res.status).toBe(404);
          expect(res.body.code).toBe('thread_not_found');
        }
      }
      expect(await h.ds.getRepository(ProjectEntity).count()).toBe(0);
    });

    it('create 201, list, detail, rename, upload 202, delete document, delete project', async () => {
      const pid = await createProject();
      expect((await http().get('/api/projects')).body.projects).toHaveLength(1);

      const up = await http()
        .post(`/api/projects/${pid}/documents`)
        .attach('file', syntheticFile('pdf'), 'Überblick 2026.pdf');
      expect(up.status).toBe(202);
      // Busboy reads the raw UTF-8 file name as UTF-8, not latin1.
      expect(up.body.document).toMatchObject({ name: 'Überblick 2026.pdf', status: 'queued' });
      expect(up.body.project).toMatchObject({ id: pid, documentCount: 1 });
      const did = up.body.document.id as string;

      agent.listDocuments.mockResolvedValue([{ id: did, status: 'ready', errorCode: null }]);
      const detail = await http().get(`/api/projects/${pid}`);
      expect(detail.status).toBe(200);
      expect(detail.body.documents).toEqual([
        expect.objectContaining({ id: did, status: 'ready', errorCode: null }),
      ]);

      const renamed = await http().patch(`/api/projects/${pid}`).send({ name: ' New name ' });
      expect(renamed.status).toBe(200);
      expect(renamed.body.project.name).toBe('New name');

      const delDoc = await http().delete(`/api/projects/${pid}/documents/${did}`);
      expect(delDoc.status).toBe(200);
      expect(delDoc.body).toMatchObject({ id: did, project: { documentCount: 0 } });

      const del = await http().delete(`/api/projects/${pid}`);
      expect(del.status).toBe(200);
      expect(del.body).toEqual({ id: pid, deletedDocuments: 0 });
      expect((await http().get(`/api/projects/${pid}`)).body.code).toBe('project_not_found');
    });

    it('duplicates (#314): 200 for content already there, 409 for a name conflict, then the choice', async () => {
      const pid = await createProject();
      const url = `/api/projects/${pid}/documents`;
      const first = await http().post(url).attach('file', syntheticFile('pdf', 1), 'a.pdf');
      expect(first.status).toBe(202);
      expect(first.body.outcome).toBe('added');
      const did = first.body.document.id as string;
      agent.listDocuments.mockResolvedValue([{ id: did, status: 'ready', errorCode: null }]);

      const same = await http().post(url).attach('file', syntheticFile('pdf', 1), 'copy.pdf');
      expect(same.status).toBe(200);
      expect(same.body).toMatchObject({
        outcome: 'duplicate',
        document: { id: did, name: 'a.pdf', createdAt: first.body.document.createdAt },
      });

      const conflict = await http().post(url).attach('file', syntheticFile('pdf', 2), 'a.pdf');
      expect(conflict.status).toBe(409);
      expect(conflict.body).toMatchObject({
        statusCode: 409,
        code: 'project_document_name_conflict',
        field: 'onNameConflict',
        conflictingDocumentIds: [did],
      });

      const badIds = await http()
        .post(`${url}?onNameConflict=replace&replaceIds=nope`)
        .attach('file', syntheticFile('pdf', 2), 'a.pdf');
      expect(badIds.status).toBe(400);
      expect(badIds.body).toMatchObject({ code: 'invalid_request', field: 'replaceIds' });

      const bad = await http()
        .post(`${url}?onNameConflict=overwrite`)
        .attach('file', syntheticFile('pdf', 2), 'a.pdf');
      expect(bad.status).toBe(400);
      expect(bad.body).toMatchObject({ code: 'invalid_request', field: 'onNameConflict' });

      const replaced = await http()
        .post(`${url}?onNameConflict=replace&replaceIds=${did}`)
        .attach('file', syntheticFile('pdf', 2), 'a.pdf');
      expect(replaced.status).toBe(202);
      expect(replaced.body).toMatchObject({ outcome: 'replaced', replacedDocumentIds: [did] });
      expect(agent.deleteDocument).toHaveBeenCalledWith(pid, did, expect.anything());

      const kept = await http()
        .post(`${url}?onNameConflict=keep`)
        .attach('file', syntheticFile('pdf', 3), 'a.pdf');
      expect(kept.status).toBe(202);
      expect(kept.body).toMatchObject({ outcome: 'added', project: { documentCount: 2 } });
    });

    it('400 project_name_invalid for a missing or bad name', async () => {
      for (const body of [{}, { name: 42 }, { name: '' }, 'text']) {
        const res = await http().post('/api/projects').send(body);
        expect(res.status).toBe(400);
        expect(res.body).toMatchObject({ code: 'project_name_invalid', field: 'name' });
      }
    });

    it('404 for another user’s project on every route', async () => {
      const pid = await createProject('Theirs', 'user-b');
      const as = (r: request.Test) => r.set('x-test-user', 'user-a');
      for (const res of [
        await as(http().get(`/api/projects/${pid}`)),
        await as(http().patch(`/api/projects/${pid}`).send({ name: 'x' })),
        await as(http().delete(`/api/projects/${pid}`)),
        await as(http().delete(`/api/projects/${pid}/documents/${pid}`)),
        await as(
          http()
            .post(`/api/projects/${pid}/documents`)
            .attach('file', syntheticFile('pdf'), 'a.pdf'),
        ),
      ]) {
        expect(res.status).toBe(404);
        expect(res.body).toEqual({
          statusCode: 404,
          code: 'project_not_found',
          message: 'Project not found.',
        });
      }
      expect(agent.deleteProject).not.toHaveBeenCalled();
      expect(agent.putDocument).not.toHaveBeenCalled();
    });

    it('404 for a duplicate or a same-name upload to another user’s project, with no ids (#314)', async () => {
      const pid = await createProject('Theirs', 'user-b');
      const theirs = await http()
        .post(`/api/projects/${pid}/documents`)
        .set('x-test-user', 'user-b')
        .attach('file', syntheticFile('pdf', 1), 'a.pdf');
      expect(theirs.status).toBe(202);
      const did = theirs.body.document.id as string;
      agent.listDocuments.mockResolvedValue([{ id: did, status: 'ready', errorCode: null }]);
      agent.putDocument.mockClear();
      const url = `/api/projects/${pid}/documents`;
      const as = (r: request.Test) => r.set('x-test-user', 'user-a');
      for (const res of [
        // The same content: would be a duplicate.
        await as(http().post(url).attach('file', syntheticFile('pdf', 1), 'copy.pdf')),
        // The same name, other content: would be a name conflict.
        await as(http().post(url).attach('file', syntheticFile('pdf', 2), 'a.pdf')),
        await as(
          http()
            .post(`${url}?onNameConflict=replace&replaceIds=${did}`)
            .attach('file', syntheticFile('pdf', 2), 'a.pdf'),
        ),
      ]) {
        expect(res.status).toBe(404);
        expect(res.body).toEqual({
          statusCode: 404,
          code: 'project_not_found',
          message: 'Project not found.',
        });
      }
      expect(agent.putDocument).not.toHaveBeenCalled();
      expect(agent.deleteDocument).not.toHaveBeenCalled();
    });

    it('refuses the upload to another user’s project in the guard, before the handler runs', async () => {
      const pid = await createProject('Theirs', 'user-b');
      const upload = jest.spyOn(svc, 'upload');
      const res = await http()
        .post(`/api/projects/${pid}/documents`)
        .attach('file', syntheticFile('pdf'), 'a.pdf');
      expect(res.status).toBe(404);
      expect(res.body.code).toBe('project_not_found');
      // Guards run before the FileInterceptor: the handler (and with it multer's result) is
      // never reached.
      expect(upload).not.toHaveBeenCalled();
    });

    it('400 project_file_missing without a file; extra fields and files are refused', async () => {
      const pid = await createProject();
      const none = await http().post(`/api/projects/${pid}/documents`).send({});
      expect(none.status).toBe(400);
      expect(none.body.code).toBe('project_file_missing');

      const field = await http()
        .post(`/api/projects/${pid}/documents`)
        .field('name', 'x')
        .attach('file', syntheticFile('pdf'), 'a.pdf');
      expect([400, 413]).toContain(field.status);

      const two = await http()
        .post(`/api/projects/${pid}/documents`)
        .attach('file', syntheticFile('pdf'), 'a.pdf')
        .attach('file', syntheticFile('pdf'), 'b.pdf');
      expect([400, 413]).toContain(two.status);
      expect(agent.putDocument).not.toHaveBeenCalled();
    });

    it('413, 415 type and 415 content with their codes', async () => {
      const pid = await createProject();
      const post = (buf: Buffer, name: string) =>
        http().post(`/api/projects/${pid}/documents`).attach('file', buf, name);
      const big = await post(Buffer.alloc(1024 * 1024 + 1, 0x41), 'a.txt');
      expect(big.status).toBe(413);
      expect(big.body.code).toBe('project_file_too_large');
      const type = await post(syntheticFile('pdf'), 'a.exe');
      expect(type.status).toBe(415);
      expect(type.body.code).toBe('project_type_not_allowed');
      const content = await post(syntheticFile('docx'), 'a.pdf');
      expect(content.status).toBe(415);
      expect(content.body.code).toBe('project_content_mismatch');
    });

    it('multer stops at the size setting that applies now, and the agent gets it (#307)', async () => {
      const pid = await createProject();
      const upload = jest.spyOn(svc, 'upload');
      const post = (bytes: number) =>
        http()
          .post(`/api/projects/${pid}/documents`)
          .attach('file', Buffer.alloc(bytes, 0x41), 'a.txt');
      const mib = 1024 * 1024;

      const refused = await post(mib + 1);
      expect(refused.status).toBe(413);
      expect(refused.body.code).toBe('project_file_too_large');
      // multer refused it: the handler never ran (a cap fixed at module load would be 25 MB).
      expect(upload).not.toHaveBeenCalled();

      maxFileSizeMb = 2;
      const accepted = await post(mib + 1);
      expect(accepted.status).toBe(202);
      expect(agent.putDocument).toHaveBeenCalledWith(
        pid,
        expect.any(String),
        'txt',
        expect.any(Buffer),
        2 * mib,
        expect.anything(),
      );

      maxFileSizeMb = 1;
      upload.mockClear();
      expect((await post(mib + 2)).status).toBe(413);
      expect(upload).not.toHaveBeenCalled();
    });

    it('503 project_agent_unavailable while the gateway has no token', async () => {
      agent.configured = false;
      const pid = await createProject();
      const res = await http()
        .post(`/api/projects/${pid}/documents`)
        .attach('file', syntheticFile('pdf'), 'a.pdf');
      expect(res.status).toBe(503);
      expect(res.body.code).toBe('project_agent_unavailable');
    });
  });

  describe('the memory budget of uploads in flight (#386)', () => {
    /** About 10 KiB: room for small synthetic files, not for a 20 KiB one next to them. */
    beforeEach(() => boot({ maxUploadMemoryMb: 0.01 }));

    /** Waits until `check` holds, polling the event loop. */
    async function until(check: () => boolean): Promise<void> {
      for (let i = 0; i < 500 && !check(); i += 1) {
        await new Promise((resolve) => setTimeout(resolve, 2));
      }
      expect(check()).toBe(true);
    }

    /** The app's server, listening on an ephemeral loopback port for raw requests. */
    async function listening(): Promise<AddressInfo> {
      const server = app.getHttpServer() as Server;
      if (!server.listening) {
        await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve));
      }
      return server.address() as AddressInfo;
    }

    /** A raw POST to `path` with `headers`; the caller writes the body (or not). */
    async function raw(
      path: string,
      headers: Record<string, string | number>,
    ): Promise<{ req: ClientRequest; response: Promise<{ status: number; body: string }> }> {
      const { port } = await listening();
      const req = httpRequest({ host: '127.0.0.1', port, method: 'POST', path, headers });
      const response = new Promise<{ status: number; body: string }>((resolve, reject) => {
        req.on('response', (res) => {
          let body = '';
          res.setEncoding('utf8');
          res.on('data', (chunk: string) => (body += chunk));
          res.on('end', () => resolve({ status: res.statusCode ?? 0, body }));
        });
        req.on('error', reject);
      });
      return { req, response };
    }

    it('an upload that does not fit waits for none: 503 upload_busy before multer reads it', async () => {
      const pid = await createProject();
      const url = `/api/projects/${pid}/documents`;
      const upload = jest.spyOn(svc, 'upload');
      let unblock: () => void = () => undefined;
      const blocked = new Promise<void>((resolve) => (unblock = resolve));
      const store = agent.putDocument.getMockImplementation();
      agent.putDocument.mockImplementationOnce(async (...args: unknown[]) => {
        await blocked;
        return store?.(...args);
      });

      const first = http().post(url).attach('file', syntheticFile('pdf', 1), 'a.pdf');
      const firstDone = first.then((res) => res);
      await until(() => agent.putDocument.mock.calls.length === 1);
      expect(budget.uploadsInFlight).toBe(1);

      const big = Buffer.alloc(20 * 1024, 0x41);
      try {
        const busy = await http().post(url).attach('file', big, 'b.txt');
        expect(busy.status).toBe(503);
        expect(busy.body).toMatchObject({ statusCode: 503, code: 'upload_busy' });
        expect(upload).toHaveBeenCalledTimes(1);
      } finally {
        unblock();
      }
      expect((await firstDone).status).toBe(202);
      expect(budget.bytesInFlight).toBe(0);
      expect(budget.uploadsInFlight).toBe(0);
      // On its own, an upload larger than the whole budget is admitted.
      expect((await http().post(url).attach('file', big, 'b.txt')).status).toBe(202);
      expect(budget.uploadsInFlight).toBe(0);
    });

    it('every refusal releases its reservation: multer 413, 415, a failing agent', async () => {
      const pid = await createProject();
      const url = `/api/projects/${pid}/documents`;
      const reserve = jest.spyOn(budget, 'tryReserve');
      const tooBig = await http()
        .post(url)
        .attach('file', Buffer.alloc(1024 * 1024 + 1, 0x41), 'a.txt');
      expect(tooBig.status).toBe(413);
      expect(budget.uploadsInFlight).toBe(0);
      const type = await http().post(url).attach('file', syntheticFile('pdf'), 'a.exe');
      expect(type.status).toBe(415);
      expect(budget.uploadsInFlight).toBe(0);
      agent.putDocument.mockRejectedValueOnce(new Error('synthetic agent failure'));
      const failed = await http().post(url).attach('file', syntheticFile('pdf'), 'a.pdf');
      expect(failed.status).toBe(500);
      expect(reserve).toHaveBeenCalledTimes(3);
      expect(budget.bytesInFlight).toBe(0);
      expect(budget.uploadsInFlight).toBe(0);
    });

    it('a client that aborts mid-body releases its reservation', async () => {
      const pid = await createProject();
      const { req, response } = await raw(`/api/projects/${pid}/documents`, {
        'content-type': 'multipart/form-data; boundary=synthetic',
        'content-length': 8000,
      });
      response.catch(() => undefined);
      try {
        req.write(
          '--synthetic\r\nContent-Disposition: form-data; name="file"; filename="a.txt"\r\n' +
            'Content-Type: text/plain\r\n\r\npartial',
        );
        await until(() => budget.uploadsInFlight === 1);
        expect(budget.bytesInFlight).toBe(8000);
      } finally {
        req.destroy();
      }
      await until(() => budget.uploadsInFlight === 0);
      expect(budget.bytesInFlight).toBe(0);
    });

    /** A complete multipart body with one file part, as a browser sends it. */
    function multipartBody(name: string, bytes: Buffer): Buffer {
      return Buffer.concat([
        Buffer.from(
          `--synthetic\r\nContent-Disposition: form-data; name="file"; filename="${name}"\r\n` +
            'Content-Type: application/octet-stream\r\n\r\n',
        ),
        bytes,
        Buffer.from('\r\n--synthetic--\r\n'),
      ]);
    }

    it('a client gone after its whole body keeps the reservation until the handler ends', async () => {
      const pid = await createProject();
      let unblock: () => void = () => undefined;
      const blocked = new Promise<void>((resolve) => (unblock = resolve));
      const store = agent.putDocument.getMockImplementation();
      agent.putDocument.mockImplementationOnce(async (...args: unknown[]) => {
        await blocked;
        return store?.(...args);
      });
      const server = app.getHttpServer() as Server;
      await listening();
      const socketClosed = new Promise<void>((resolve) =>
        server.once('connection', (socket) => socket.once('close', () => resolve())),
      );
      const body = multipartBody('a.pdf', syntheticFile('pdf', 'gone'));
      const { req, response } = await raw(`/api/projects/${pid}/documents`, {
        'content-type': 'multipart/form-data; boundary=synthetic',
        'content-length': body.length,
      });
      response.catch(() => undefined);
      try {
        req.end(body);
        // The body is in and the handler holds it, waiting for the agent.
        await until(() => agent.putDocument.mock.calls.length === 1);
        req.destroy();
        await socketClosed;
        expect(budget.uploadsInFlight).toBe(1);
        expect(budget.bytesInFlight).toBe(body.length);
      } finally {
        unblock();
      }
      await until(() => budget.uploadsInFlight === 0);
      expect(budget.bytesInFlight).toBe(0);
    });

    it('411 without a Content-Length, 413 for one far above the cap, before the body', async () => {
      const pid = await createProject();
      const upload = jest.spyOn(svc, 'upload');
      const chunked = await raw(`/api/projects/${pid}/documents`, {
        'content-type': 'multipart/form-data; boundary=synthetic',
        'transfer-encoding': 'chunked',
      });
      chunked.req.end('--synthetic--\r\n');
      const missing = await chunked.response;
      expect(missing.status).toBe(411);
      expect(JSON.parse(missing.body)).toMatchObject({ code: 'invalid_request' });

      const huge = await raw(`/api/projects/${pid}/documents`, {
        'content-type': 'multipart/form-data; boundary=synthetic',
        'content-length': 50 * 1024 * 1024,
      });
      huge.req.flushHeaders();
      let claimed: { status: number; body: string };
      try {
        claimed = await huge.response;
      } finally {
        huge.req.destroy();
      }
      expect(claimed.status).toBe(413);
      expect(JSON.parse(claimed.body)).toMatchObject({ code: 'project_file_too_large' });
      expect(upload).not.toHaveBeenCalled();
      expect(budget.uploadsInFlight).toBe(0);
    });
  });

  describe('the body timeout of uploads (#386, projects.uploadTimeoutMs)', () => {
    beforeEach(() => boot({ uploadTimeoutMs: 100 }));

    it('cuts off a client whose body does not arrive in time and releases its reservation', async () => {
      const pid = await createProject();
      const upload = jest.spyOn(svc, 'upload');
      const server = app.getHttpServer() as Server;
      if (!server.listening) {
        await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve));
      }
      const { port } = server.address() as AddressInfo;
      const req = httpRequest({
        host: '127.0.0.1',
        port,
        method: 'POST',
        path: `/api/projects/${pid}/documents`,
        headers: {
          'content-type': 'multipart/form-data; boundary=synthetic',
          'content-length': 8000,
        },
      });
      const outcome = new Promise<string>((resolve) => {
        req.on('response', (res) => resolve(`HTTP ${res.statusCode}`));
        req.on('error', (err: NodeJS.ErrnoException) => resolve(err.code ?? err.message));
      });
      req.write(
        '--synthetic\r\nContent-Disposition: form-data; name="file"; filename="a.txt"\r\n' +
          'Content-Type: text/plain\r\n\r\nslow',
      );
      // The rest of the body never comes: the gateway closes the connection.
      expect(await outcome).toBe('ECONNRESET');
      expect(budget.uploadsInFlight).toBe(0);
      expect(budget.bytesInFlight).toBe(0);
      expect(upload).not.toHaveBeenCalled();
      req.destroy();
    });
  });

  describe('turned off', () => {
    beforeEach(() => boot({ enabled: false }, { enabled: true }));

    it('404 projects_disabled on every route, even for a user without the feature', async () => {
      const pid = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa';
      for (const groups of [REQUIRED_GROUP, FINANCE]) {
        for (const res of [
          await http().get('/api/projects').set('x-test-groups', groups),
          await http().post('/api/projects').set('x-test-groups', groups).send({ name: 'x' }),
          await http().get(`/api/projects/${pid}`).set('x-test-groups', groups),
          await http().delete(`/api/projects/${pid}`).set('x-test-groups', groups),
          await http()
            .post(`/api/projects/${pid}/documents`)
            .set('x-test-groups', groups)
            .attach('file', syntheticFile('pdf'), 'a.pdf'),
          await http().post(`/api/projects/conversations/${pid}`).set('x-test-groups', groups),
          await http().get(`/api/projects/conversations/${pid}`).set('x-test-groups', groups),
        ]) {
          expect(res.status).toBe(404);
          expect(res.body.code).toBe('projects_disabled');
        }
      }
    });
  });

  describe('roles and permissions on', () => {
    beforeEach(() => boot({}, { enabled: true }));

    it('403 feature_not_granted without documents, before the upload is read', async () => {
      const res = await http()
        .post('/api/projects/aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa/documents')
        .set('x-test-groups', FINANCE)
        .attach('file', syntheticFile('pdf'), 'a.pdf');
      expect(res.status).toBe(403);
      expect(res.body).toMatchObject({ code: 'feature_not_granted', feature: 'documents' });
      expect((await http().get('/api/projects').set('x-test-groups', FINANCE)).status).toBe(403);
    });

    it('403 feature_not_granted on the routes of a chat’s project without documents (#413)', async () => {
      const thread = await threads.create('user-a', 'Synthetic chat');
      for (const res of [
        await http().post(`/api/projects/conversations/${thread.id}`).set('x-test-groups', FINANCE),
        await http().get(`/api/projects/conversations/${thread.id}`).set('x-test-groups', FINANCE),
      ]) {
        expect(res.status).toBe(403);
        expect(res.body).toMatchObject({ code: 'feature_not_granted', feature: 'documents' });
      }
      expect(await h.ds.getRepository(ProjectEntity).count()).toBe(0);
    });

    it('the Standard role has documents', async () => {
      expect((await http().get('/api/projects').set('x-test-groups', REQUIRED_GROUP)).status).toBe(
        200,
      );
    });
  });
});

describe('projectUploadLimits', () => {
  it('takes the cap the interceptor left on the request, else the default, never none', () => {
    const svc = { maxFileSizeBytes: () => 7 * 1024 * 1024 } as unknown as ProjectsService;
    const req = {} as Request;
    const ctx = { switchToHttp: () => ({ getRequest: () => req }) } as never;
    new ProjectUploadLimitInterceptor(svc).intercept(ctx, { handle: () => ({}) as never });
    expect(projectUploadLimits(req)).toEqual({
      ...PROJECT_UPLOAD_MULTIPART_LIMITS,
      fileSize: 7 * 1024 * 1024,
    });
    expect(projectUploadLimits({} as Request).fileSize).toBe(25 * 1024 * 1024);
  });
});

describe('ProjectUploadTooLargeFilter', () => {
  function host(): { host: ArgumentsHost; status: jest.Mock; json: jest.Mock } {
    const json = jest.fn();
    const status = jest.fn(() => ({ json }));
    const host = {
      switchToHttp: () => ({ getResponse: () => ({ status }) }),
    } as unknown as ArgumentsHost;
    return { host, status, json };
  }

  it('gives multer’s 413 the project_file_too_large code', () => {
    const { host: h, status, json } = host();
    new ProjectUploadTooLargeFilter().catch(new PayloadTooLargeException('File too large'), h);
    expect(status).toHaveBeenCalledWith(413);
    expect(json).toHaveBeenCalledWith(
      expect.objectContaining({ statusCode: 413, code: 'project_file_too_large' }),
    );
  });

  it('keeps a body that already has a code', () => {
    const { host: h, json } = host();
    const body = { statusCode: 413, code: 'project_file_too_large', message: 'custom' };
    new ProjectUploadTooLargeFilter().catch(new PayloadTooLargeException(body), h);
    expect(json).toHaveBeenCalledWith(body);
  });
});
