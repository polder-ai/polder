/**
 * /api/uploads over HTTP (ADR 0020, #251): the real controller, guards, FileInterceptor and
 * UploadsService (in-memory database, fake agent client). Pins who may upload (the single-user
 * admin cookie, the OIDC admin group; 403 `upload_target_forbidden` for everyone else, before
 * multer reads the body), the Host/Origin check, `projects_disabled`, the project upload checks
 * and codes, ownership (404 `upload_not_found`), the agent's refusals (503
 * `upload_target_unavailable`, 409 `upload_target_network_share`, 409 `upload_changed`), and
 * that no log line names the file.
 */

import { INestApplication, Logger } from '@nestjs/common';
import { ConfigModule, ConfigService } from '@nestjs/config';
import { Test } from '@nestjs/testing';
import cookieParser from 'cookie-parser';
import type { NextFunction, Request, Response } from 'express';
import request from 'supertest';
import type { DataSource } from 'typeorm';

import { ADMIN_COOKIE, ADMIN_TOKEN, AdminSessionService } from '../admin/admin-session.service';
import type { AdminToken } from '../admin/admin-token';
import { TrustedRequestGuard } from '../admin/trusted-request.guard';
import { RoleGuard } from '../auth/role.guard';
import type { PolderConfig, ProjectsConfig } from '../config/configuration';
import type { IndexStatusClient } from '../index-status/index-status.client';
import { UploadEntity } from '../persistence/entities/upload.entity';
import { PersistenceModule } from '../persistence/persistence.module';
import { createInMemoryDataSource } from '../persistence/test-utils';
import {
  ProjectsAgentHttpError,
  ProjectsAgentUnavailableError,
  type ProjectsAgentClient,
} from '../projects/projects.client';
import { projectsDisabled } from '../projects/projects.errors';
import { ProjectsEnabledGuard, ProjectUploadLimitInterceptor } from '../projects/projects.guards';
import { ProjectsService } from '../projects/projects.service';
import { UploadMemoryBudget, UploadMemoryInterceptor } from '../projects/upload-budget';
import { syntheticFile } from '../projects/projects.test-utils';
import { SettingsModule } from '../settings/settings.module';
import { testConfig } from '../settings/settings.test-utils';

import { UploadsController } from './uploads.controller';
import { UploadsAdminGuard } from './uploads.guards';
import { UploadsService } from './uploads.service';

const TOKEN: AdminToken = { value: 'k'.repeat(43), source: 'file', path: null };
const HOST = '127.0.0.1:3000';
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;
const OIDC = {
  identity: {
    keycloak: {
      enabled: true,
      issuer: 'https://sso.example.test/realms/polder',
      clientId: 'polder',
      requiredGroup: 'Polder_Users',
      adminGroup: 'Polder_Admins',
      redirectUri: 'http://127.0.0.1:3000/api/auth/callback',
      postLoginRedirect: 'http://127.0.0.1:4200/',
    },
  },
};
const PROJECTS: ProjectsConfig = {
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
};

/** Stands in for the IdentityMiddleware and, with x-test-groups, the AuthGuard of OIDC mode. */
function fakeSession(req: Request, _res: Response, next: NextFunction): void {
  (req as Request & { userId?: string }).userId = req.header('x-test-user') ?? 'user-a';
  const groups = req.header('x-test-groups');
  if (groups !== undefined) {
    (req as Request & { session?: unknown }).session = {
      sub: 'sub',
      authorized: true,
      groups: groups.split(','),
      iat: 0,
      exp: 0,
    };
  }
  next();
}

describe('/api/uploads over HTTP', () => {
  let app: INestApplication | undefined;
  let ds: DataSource | undefined;
  let enabled: boolean;
  let agent: {
    configured: boolean;
    putUpload: jest.Mock;
    getUpload: jest.Mock;
    deleteUpload: jest.Mock;
  };
  let logged: string[];

  beforeEach(() => {
    logged = [];
    for (const level of ['log', 'warn', 'error', 'debug'] as const) {
      jest
        .spyOn(Logger.prototype, level)
        .mockImplementation((message: unknown, ..._rest: unknown[]) => {
          logged.push(JSON.stringify(message));
        });
    }
    enabled = true;
    agent = {
      configured: true,
      putUpload: jest.fn(
        async (id: string, _ext: string, bytes: Buffer, _max: number, name: string) => ({
          id,
          storedName: name.replace(/\.pdf$/, ' (2).pdf'),
          sha256: 'ab'.repeat(32),
          sizeBytes: bytes.length,
        }),
      ),
      getUpload: jest.fn(async (id: string) => ({
        id,
        status: 'indexing',
        errorCode: null,
        storedName: 'x',
        index: { phase: 'parse', filesDone: 3, filesTotal: 10 },
      })),
      deleteUpload: jest.fn().mockResolvedValue(true),
    };
  });

  afterEach(async () => {
    jest.restoreAllMocks();
    await app?.close();
    if (ds?.isInitialized) await ds.destroy();
    app = undefined;
    ds = undefined;
  });

  async function start(raw: Record<string, unknown> = {}): Promise<void> {
    const config = testConfig(raw);
    ds = await createInMemoryDataSource();
    const projects = {
      assertEnabled: (): void => {
        if (!enabled) throw projectsDisabled();
      },
      maxFileSizeMb: (): number => 1,
      maxFileSizeBytes: (): number => 1024 * 1024,
    } as unknown as ProjectsService;
    const repo = ds.getRepository(UploadEntity);
    const moduleRef = await Test.createTestingModule({
      imports: [
        ConfigModule.forRoot({ isGlobal: true, ignoreEnvFile: true, load: [() => config] }),
        PersistenceModule.forTesting(ds),
        SettingsModule,
      ],
      controllers: [UploadsController],
      providers: [
        { provide: ProjectsService, useValue: projects },
        {
          provide: UploadsService,
          inject: [ConfigService, AdminSessionService],
          useFactory: (cfg: ConfigService<PolderConfig>, sessions: AdminSessionService) =>
            new UploadsService(
              PROJECTS,
              repo,
              projects,
              agent as unknown as ProjectsAgentClient,
              { status: jest.fn() } as unknown as IndexStatusClient,
              cfg,
              sessions,
            ),
        },
        ProjectsEnabledGuard,
        ProjectUploadLimitInterceptor,
        { provide: UploadMemoryBudget, useValue: new UploadMemoryBudget({}) },
        UploadMemoryInterceptor,
        TrustedRequestGuard,
        RoleGuard,
        UploadsAdminGuard,
      ],
    })
      .overrideProvider(ADMIN_TOKEN)
      .useValue(config.identity.keycloak?.enabled ? null : TOKEN)
      .compile();
    app = moduleRef.createNestApplication({ logger: false });
    app.use(cookieParser());
    app.use(fakeSession);
    await app.init();
  }

  const server = (): Parameters<typeof request>[0] =>
    (app as INestApplication).getHttpServer() as Parameters<typeof request>[0];

  const cookie = (): string =>
    `${ADMIN_COOKIE}=${(app as INestApplication).get(AdminSessionService).issue()}`;

  /** A request as the single-user admin's browser sends it. */
  function admin(method: 'post' | 'get' | 'delete', path: string): request.Test {
    return request(server())
      [method](path)
      .set('Host', HOST)
      .set('Origin', `http://${HOST}`)
      .set('Cookie', cookie());
  }

  describe('single-user mode', () => {
    it('upload 202, status, delete, then 404', async () => {
      await start();
      const up = await admin('post', '/api/uploads').attach(
        'file',
        syntheticFile('pdf'),
        'Kwartaal Überblick.pdf',
      );
      expect(up.status).toBe(202);
      expect(up.body).toEqual({
        upload: {
          id: expect.stringMatching(UUID),
          target: 'documents-folder',
          name: 'Kwartaal Überblick.pdf',
          extension: 'pdf',
          sizeBytes: syntheticFile('pdf').length,
          createdAt: expect.any(Number),
          status: 'waiting',
          errorCode: null,
          storedName: 'Kwartaal Überblick (2).pdf',
        },
      });
      const id = up.body.upload.id as string;
      // The cleaned display name goes to the agent as the suggestion, with the size cap.
      expect(agent.putUpload).toHaveBeenCalledWith(
        id,
        'pdf',
        expect.any(Buffer),
        1024 * 1024,
        'Kwartaal Überblick.pdf',
        expect.anything(),
      );

      const status = await admin('get', `/api/uploads/${id}`);
      expect(status.status).toBe(200);
      expect(status.body).toEqual({
        upload: expect.objectContaining({ id, status: 'indexing', errorCode: null }),
        index: { phase: 'parse', filesDone: 3, filesTotal: 10 },
      });

      const del = await admin('delete', `/api/uploads/${id}`);
      expect(del.status).toBe(200);
      expect(del.body).toEqual({ id });
      expect(agent.deleteUpload).toHaveBeenCalledWith(id, expect.anything());
      const gone = await admin('get', `/api/uploads/${id}`);
      expect(gone.status).toBe(404);
      expect(gone.body.code).toBe('upload_not_found');

      // No log line at any level names the file.
      expect(logged.join('\n')).not.toMatch(/Kwartaal|Überblick/);
    });

    it('refuses a browser without the admin cookie before the body is read', async () => {
      await start();
      for (const [method, path] of [
        ['post', '/api/uploads'],
        ['get', '/api/uploads/3f2b8c1e-4a5d-4e6f-8a7b-9c0d1e2f3a4b'],
        ['delete', '/api/uploads/3f2b8c1e-4a5d-4e6f-8a7b-9c0d1e2f3a4b'],
      ] as const) {
        const res = await request(server())[method](path).set('Host', HOST);
        expect(res.status).toBe(403);
        expect(res.body).toMatchObject({ statusCode: 403, code: 'upload_target_forbidden' });
      }
      const forged = await request(server())
        .post('/api/uploads')
        .set('Host', HOST)
        .set('Cookie', `${ADMIN_COOKIE}=v1.forged`)
        .attach('file', syntheticFile('pdf'), 'a.pdf');
      expect(forged.status).toBe(403);
      expect(forged.body.code).toBe('upload_target_forbidden');
      expect(agent.putUpload).not.toHaveBeenCalled();
    });

    it('refuses a foreign Origin, even with the admin cookie', async () => {
      await start();
      const res = await request(server())
        .post('/api/uploads')
        .set('Host', HOST)
        .set('Origin', 'http://evil.example.test')
        .set('Cookie', cookie())
        .attach('file', syntheticFile('pdf'), 'a.pdf');
      expect(res.status).toBe(403);
      expect(res.body.code).toBe('untrusted_request');
      expect(agent.putUpload).not.toHaveBeenCalled();
    });

    it('answers projects_disabled while projects are off', async () => {
      enabled = false;
      await start();
      const res = await admin('post', '/api/uploads').attach('file', syntheticFile('pdf'), 'a.pdf');
      expect(res.status).toBe(404);
      expect(res.body.code).toBe('projects_disabled');
    });

    it('checks the file like a project upload', async () => {
      await start();
      const missing = await admin('post', '/api/uploads');
      expect(missing.status).toBe(400);
      expect(missing.body.code).toBe('project_file_missing');

      const type = await admin('post', '/api/uploads').attach('file', Buffer.from('MZ'), 'a.exe');
      expect(type.status).toBe(415);
      expect(type.body.code).toBe('project_type_not_allowed');

      const mismatch = await admin('post', '/api/uploads').attach(
        'file',
        Buffer.from('not a pdf at all'),
        'a.pdf',
      );
      expect(mismatch.status).toBe(415);
      expect(mismatch.body.code).toBe('project_content_mismatch');

      const big = Buffer.concat([syntheticFile('pdf'), Buffer.alloc(1024 * 1024 + 1, 0x20)]);
      const tooLarge = await admin('post', '/api/uploads').attach('file', big, 'a.pdf');
      expect(tooLarge.status).toBe(413);
      expect(tooLarge.body.code).toBe('project_file_too_large');

      expect(agent.putUpload).not.toHaveBeenCalled();
    });

    it('answers upload_target_unavailable when the agent has no folder to write to', async () => {
      await start();
      agent.putUpload.mockRejectedValue(new ProjectsAgentHttpError(409, 'target_unavailable'));
      const res = await admin('post', '/api/uploads').attach('file', syntheticFile('pdf'), 'a.pdf');
      expect(res.status).toBe(503);
      expect(res.body.code).toBe('upload_target_unavailable');
      expect(await ds!.getRepository(UploadEntity).count()).toBe(0);

      agent.putUpload.mockRejectedValue(new ProjectsAgentUnavailableError('unreachable'));
      const down = await admin('post', '/api/uploads').attach(
        'file',
        syntheticFile('pdf'),
        'a.pdf',
      );
      expect(down.status).toBe(503);
      expect(down.body.code).toBe('project_agent_unavailable');
    });

    it('answers a permanent upload_target_network_share for a folder on a network share', async () => {
      await start();
      agent.putUpload.mockRejectedValue(new ProjectsAgentHttpError(409, 'remote_root'));
      const res = await admin('post', '/api/uploads').attach('file', syntheticFile('pdf'), 'a.pdf');
      expect(res.status).toBe(409);
      expect(res.body).toMatchObject({ statusCode: 409, code: 'upload_target_network_share' });
      expect(res.body.message).toContain('network share');
      expect(await ds!.getRepository(UploadEntity).count()).toBe(0);
    });

    it.each([
      [507, 'write_failed'],
      [409, 'write_failed'],
    ])(
      'answers upload_target_unavailable when the agent could not write the file (%i %s)',
      async (status, detail) => {
        await start();
        agent.putUpload.mockRejectedValue(new ProjectsAgentHttpError(status, detail));
        const res = await admin('post', '/api/uploads').attach(
          'file',
          syntheticFile('pdf'),
          'a.pdf',
        );
        expect(res.status).toBe(503);
        expect(res.body.code).toBe('upload_target_unavailable');
        expect(await ds!.getRepository(UploadEntity).count()).toBe(0);
      },
    );

    it('answers upload_file_too_small when the agent refuses a file below its minimum size', async () => {
      await start();
      agent.putUpload.mockRejectedValue(new ProjectsAgentHttpError(422, 'too_small'));
      const res = await admin('post', '/api/uploads').attach('file', syntheticFile('pdf'), 'a.pdf');
      expect(res.status).toBe(422);
      expect(res.body.code).toBe('upload_file_too_small');
      expect(await ds!.getRepository(UploadEntity).count()).toBe(0);
    });

    it('keeps a file someone changed: 409 upload_changed, the row stays', async () => {
      await start();
      const up = await admin('post', '/api/uploads').attach('file', syntheticFile('pdf'), 'a.pdf');
      const id = up.body.upload.id as string;
      agent.deleteUpload.mockRejectedValue(new ProjectsAgentHttpError(409, 'changed'));
      const res = await admin('delete', `/api/uploads/${id}`);
      expect(res.status).toBe(409);
      expect(res.body.code).toBe('upload_changed');
      expect(await ds!.getRepository(UploadEntity).count()).toBe(1);
    });

    it('reads waiting without progress while the agent does not answer, file_missing once it forgot', async () => {
      await start();
      const up = await admin('post', '/api/uploads').attach('file', syntheticFile('pdf'), 'a.pdf');
      const id = up.body.upload.id as string;
      agent.getUpload.mockRejectedValue(new ProjectsAgentUnavailableError('unreachable'));
      const down = await admin('get', `/api/uploads/${id}`);
      expect(down.status).toBe(200);
      expect(down.body).toMatchObject({ upload: { status: 'waiting' }, index: null });

      agent.getUpload.mockRejectedValue(new ProjectsAgentHttpError(404, 'not_found'));
      const forgot = await admin('get', `/api/uploads/${id}`);
      expect(forgot.body).toMatchObject({
        upload: { status: 'failed', errorCode: 'file_missing' },
        index: null,
      });
    });

    it("hides another user's upload and malformed ids behind upload_not_found", async () => {
      await start();
      const up = await admin('post', '/api/uploads').attach('file', syntheticFile('pdf'), 'a.pdf');
      const id = up.body.upload.id as string;
      const other = await admin('get', `/api/uploads/${id}`).set('x-test-user', 'user-b');
      expect(other.status).toBe(404);
      expect(other.body.code).toBe('upload_not_found');
      const otherDelete = await admin('delete', `/api/uploads/${id}`).set('x-test-user', 'user-b');
      expect(otherDelete.status).toBe(404);
      expect(agent.deleteUpload).not.toHaveBeenCalled();
      for (const bad of ['nope', id.toUpperCase(), '../etc']) {
        const res = await admin('get', `/api/uploads/${encodeURIComponent(bad)}`);
        expect(res.status).toBe(404);
      }
      expect(agent.getUpload).not.toHaveBeenCalled();
    });
  });

  describe('OIDC mode', () => {
    it('lets an admin-group member upload and refuses everyone else', async () => {
      await start(OIDC);
      const member = await request(server())
        .post('/api/uploads')
        .set('Host', HOST)
        .set('x-test-groups', 'polder_admins')
        .attach('file', syntheticFile('pdf'), 'a.pdf');
      expect(member.status).toBe(202);

      for (const groups of ['Polder_Users', '']) {
        const res = await request(server())
          .post('/api/uploads')
          .set('Host', HOST)
          .set('x-test-groups', groups)
          .attach('file', syntheticFile('pdf'), 'a.pdf');
        expect(res.status).toBe(403);
        expect(res.body.code).toBe('upload_target_forbidden');
      }
      // The single-user admin cookie means nothing with sign-in on.
      const res = await request(server())
        .post('/api/uploads')
        .set('Host', HOST)
        .set('Cookie', `${ADMIN_COOKIE}=v1.anything`)
        .attach('file', syntheticFile('pdf'), 'a.pdf');
      expect(res.status).toBe(403);
      expect(agent.putUpload).toHaveBeenCalledTimes(1);
    });
  });
});
