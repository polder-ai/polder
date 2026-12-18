/**
 * /api/documents/** under roles and permissions: `@RequireFeature('documents')`
 * on the real DocumentsController in a Nest application, flag on and off.
 *
 * The web app keeps the raw body text of a failed document call and
 * JSON-parses it, so the 403 body must be exactly the AccessDeniedBody.
 */

import { INestApplication, Logger } from '@nestjs/common';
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
} from '../access/access.test-utils';
import type { AccessHarness } from '../access/access.test-utils';
import { UploadMemoryBudget } from '../projects/upload-budget';

import { DocumentsController } from './documents.controller';
import { DocumentsService } from './documents.service';
import { DOCUMENT_TOOLS_CONFIG } from './documents.tokens';

const FINANCE = 'Team_Finance';

function fakeSession(req: Request, _res: Response, next: NextFunction): void {
  const header = req.header('x-test-groups');
  (req as Request & { session?: unknown }).session = {
    sub: 'u1',
    authorized: true,
    groups: header ? header.split(',') : [],
    iat: 0,
    exp: 0,
  };
  (req as Request & { userId?: string }).userId = 'user-a';
  next();
}

describe('/api/documents — roles and permissions', () => {
  let h: AccessHarness;
  let app: INestApplication;
  let service: { listTools: jest.Mock; extract: jest.Mock; getJob: jest.Mock };

  beforeAll(() => {
    jest.spyOn(Logger.prototype, 'log').mockImplementation(() => undefined);
    jest.spyOn(Logger.prototype, 'warn').mockImplementation(() => undefined);
  });
  afterAll(() => jest.restoreAllMocks());

  async function boot(enabled: boolean): Promise<void> {
    h = await accessHarness(testSettings({ access: { enabled } }));
    if (enabled) await h.policy.createRole(customRole({ groupName: FINANCE }), ACTOR);
    service = {
      listTools: jest.fn().mockResolvedValue({ tools: [] }),
      extract: jest.fn(),
      getJob: jest.fn(),
    };
    const moduleRef = await Test.createTestingModule({
      controllers: [DocumentsController],
      providers: [
        { provide: DocumentsService, useValue: service },
        { provide: DOCUMENT_TOOLS_CONFIG, useValue: {} },
        { provide: AccessPolicyService, useValue: h.policy },
        { provide: UploadMemoryBudget, useValue: new UploadMemoryBudget({}) },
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

  const DENIED = {
    statusCode: 403,
    code: 'feature_not_granted',
    message: 'Your role does not grant access to document analysis.',
    feature: 'documents',
  };

  describe('flag on', () => {
    beforeEach(() => boot(true));

    it('GET /tools without the feature: 403 with exactly the AccessDeniedBody as JSON text', async () => {
      const res = await request(app.getHttpServer())
        .get('/api/documents/tools')
        .set('x-test-groups', FINANCE);
      expect(res.status).toBe(403);
      expect(res.headers['content-type']).toMatch(/^application\/json/);
      // As the web app reads it: raw text → JSON.parse.
      expect(JSON.parse(res.text)).toEqual(DENIED);
      expect(service.listTools).not.toHaveBeenCalled();
    });

    it('POST /extract without the feature: 403 before the upload reaches the service', async () => {
      const res = await request(app.getHttpServer())
        .post('/api/documents/extract')
        .set('x-test-groups', FINANCE)
        .field('tool_id', 'pdf-provenance')
        .attach('file', Buffer.from('%PDF-1.7'), 'x.pdf');
      expect(res.status).toBe(403);
      expect(res.body).toEqual(DENIED);
      expect(service.extract).not.toHaveBeenCalled();
    });

    it('GET /jobs/:id without the feature: 403', async () => {
      const res = await request(app.getHttpServer())
        .get('/api/documents/jobs/aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa')
        .set('x-test-groups', FINANCE);
      expect(res.status).toBe(403);
      expect(service.getJob).not.toHaveBeenCalled();
    });

    it('a user without access: 403 no_access_role', async () => {
      const res = await request(app.getHttpServer())
        .get('/api/documents/tools')
        .set('x-test-groups', 'Other');
      expect(res.status).toBe(403);
      expect(res.body.code).toBe('no_access_role');
    });

    it('the Standard role has documents', async () => {
      const res = await request(app.getHttpServer())
        .get('/api/documents/tools')
        .set('x-test-groups', REQUIRED_GROUP);
      expect(res.status).toBe(200);
    });
  });

  describe('flag off', () => {
    beforeEach(() => boot(false));

    it('any group may use documents', async () => {
      const res = await request(app.getHttpServer())
        .get('/api/documents/tools')
        .set('x-test-groups', FINANCE);
      expect(res.status).toBe(200);
      expect(service.listTools).toHaveBeenCalled();
    });
  });
});
