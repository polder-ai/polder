/**
 * POST /api/documents/extract through the real FileInterceptor (multer + busboy): the
 * multipart limits refuse extra files, extra fields, extra parts and oversized fields before
 * the service sees the upload; an unexpected failure is a generic 500 that never echoes the
 * error's message (which can name paths or hosts), with the detail in the log. The upload is
 * under the gateway's memory budget of uploads in flight (#386) with the route's own cap: 503
 * `upload_busy` when it does not fit, 413 `document_too_large` for a Content-Length above the cap
 * plus the framing, both before multer reads the body, and the reservation released after.
 */

import { INestApplication, Logger } from '@nestjs/common';
import { Test } from '@nestjs/testing';
import type { NextFunction, Request, Response } from 'express';
import request from 'supertest';

import { AccessPolicyService } from '../access/access-policy.service';
import { accessHarness, testSettings } from '../access/access.test-utils';
import type { AccessHarness } from '../access/access.test-utils';

import { UploadMemoryBudget } from '../projects/upload-budget';

import {
  DocumentsController,
  DocumentUploadMemoryInterceptor,
  EXTRACT_FILE_SIZE_CAP,
  EXTRACT_MULTIPART_LIMITS,
} from './documents.controller';
import { DocumentsService } from './documents.service';
import { DOCUMENT_TOOLS_CONFIG } from './documents.tokens';

const PDF = Buffer.from('%PDF-1.7\n', 'utf-8');

function fakeSession(req: Request, _res: Response, next: NextFunction): void {
  (req as Request & { session?: unknown }).session = {
    sub: 'u1',
    authorized: true,
    groups: [],
    iat: 0,
    exp: 0,
  };
  (req as Request & { userId?: string }).userId = 'user-a';
  next();
}

describe('POST /api/documents/extract — multipart limits and errors', () => {
  let h: AccessHarness;
  let app: INestApplication;
  let extract: jest.Mock;
  let logError: jest.SpyInstance;
  let budget: UploadMemoryBudget;

  beforeAll(() => {
    jest.spyOn(Logger.prototype, 'log').mockImplementation(() => undefined);
    jest.spyOn(Logger.prototype, 'warn').mockImplementation(() => undefined);
  });
  afterAll(() => jest.restoreAllMocks());

  beforeEach(async () => {
    logError = jest.spyOn(Logger.prototype, 'error').mockImplementation(() => undefined);
    h = await accessHarness(testSettings({ access: { enabled: false } }));
    extract = jest.fn().mockResolvedValue({ jobId: 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa' });
    budget = new UploadMemoryBudget({ maxUploadMemoryMb: 1 });
    const moduleRef = await Test.createTestingModule({
      controllers: [DocumentsController],
      providers: [
        {
          provide: DocumentsService,
          useValue: { listTools: jest.fn(), extract, getJob: jest.fn() },
        },
        { provide: DOCUMENT_TOOLS_CONFIG, useValue: {} },
        { provide: AccessPolicyService, useValue: h.policy },
        { provide: UploadMemoryBudget, useValue: budget },
        DocumentUploadMemoryInterceptor,
      ],
    }).compile();
    app = moduleRef.createNestApplication({ logger: false });
    app.use(fakeSession);
    await app.init();
  });

  afterEach(async () => {
    logError.mockRestore();
    await app?.close();
    if (h?.ds.isInitialized) await h.ds.destroy();
  });

  const post = () => request(app.getHttpServer()).post('/api/documents/extract');

  it('has the limits of the brief, besides the file size', () => {
    expect(EXTRACT_MULTIPART_LIMITS).toEqual({
      files: 1,
      fields: 2,
      parts: 3,
      fieldSize: 16_384,
      headerPairs: 20,
    });
  });

  it('accepts tool_id, options and one file', async () => {
    const res = await post()
      .field('tool_id', 'pdf-provenance')
      .field('options', '{}')
      .attach('file', PDF, 'x.pdf');
    expect(res.status).toBe(201);
    expect(extract).toHaveBeenCalledTimes(1);
  });

  it('reserves the upload in the memory budget and releases it afterwards (#386)', async () => {
    const reserve = jest.spyOn(budget, 'tryReserve');
    const res = await post().field('tool_id', 'pdf-provenance').attach('file', PDF, 'x.pdf');
    expect(res.status).toBe(201);
    expect(reserve).toHaveBeenCalledWith(expect.any(Number), 'user:u1'); // the session's sub (#457)
    expect(budget.uploadsInFlight).toBe(0);
  });

  it('503 upload_busy before multer reads the body when the budget is held (#386)', async () => {
    const held = budget.tryReserve(budget.limitBytes, 'user-b');
    try {
      const res = await post().field('tool_id', 'pdf-provenance').attach('file', PDF, 'x.pdf');
      expect(res.status).toBe(503);
      expect(res.body).toMatchObject({ statusCode: 503, code: 'upload_busy' });
      expect(extract).not.toHaveBeenCalled();
    } finally {
      held?.();
    }
    expect(budget.uploadsInFlight).toBe(0);
  });

  it('413 document_too_large for a Content-Length above the cap plus the framing (#386)', async () => {
    const res = await post()
      .set('content-type', 'multipart/form-data; boundary=synthetic')
      .set('content-length', String(EXTRACT_FILE_SIZE_CAP + 256 * 1024))
      .send('--synthetic--\r\n')
      .catch((err: { response?: request.Response }) => err.response);
    expect(res?.status).toBe(413);
    expect(res?.body).toMatchObject({ code: 'document_too_large' });
    expect(extract).not.toHaveBeenCalled();
    expect(budget.uploadsInFlight).toBe(0);
  });

  it('refuses a third field', async () => {
    const res = await post()
      .field('tool_id', 'pdf-provenance')
      .field('options', '{}')
      .field('extra', 'x')
      .attach('file', PDF, 'x.pdf');
    expect([400, 413]).toContain(res.status);
    expect(extract).not.toHaveBeenCalled();
  });

  it('refuses a second file', async () => {
    const res = await post()
      .field('tool_id', 'pdf-provenance')
      .attach('file', PDF, 'a.pdf')
      .attach('file', PDF, 'b.pdf');
    expect([400, 413]).toContain(res.status);
    expect(extract).not.toHaveBeenCalled();
  });

  it('refuses a field above 16 KiB', async () => {
    const res = await post()
      .field('tool_id', 'pdf-provenance')
      .field('options', 'x'.repeat(16_385))
      .attach('file', PDF, 'x.pdf');
    expect([400, 413]).toContain(res.status);
    expect(extract).not.toHaveBeenCalled();
  });

  it('refuses many parts without buffering them', async () => {
    let req = post();
    for (let i = 0; i < 50; i += 1) req = req.field(`f${i}`, 'x');
    const res = await req.attach('file', PDF, 'x.pdf');
    expect([400, 413]).toContain(res.status);
    expect(extract).not.toHaveBeenCalled();
  });

  it('answers an unexpected failure with a generic 500 and logs the detail', async () => {
    extract.mockRejectedValueOnce(new Error('ENOENT: /srv/secret.example.test/path'));
    const res = await post().field('tool_id', 'pdf-provenance').attach('file', PDF, 'x.pdf');
    expect(res.status).toBe(500);
    expect(res.text).not.toContain('secret.example.test');
    expect(res.body.message).toBe('The document request failed unexpectedly.');
    expect(logError).toHaveBeenCalledWith(expect.stringContaining('secret.example.test'));
  });

  it('logs only the name of a JSON.parse failure, never its input', async () => {
    let parseError: unknown;
    try {
      JSON.parse('{"document": "confidential-content"');
    } catch (e) {
      parseError = e;
    }
    extract.mockRejectedValueOnce(parseError);
    const res = await post().field('tool_id', 'pdf-provenance').attach('file', PDF, 'x.pdf');
    expect(res.status).toBe(500);
    expect(logError).toHaveBeenCalledWith('document request failed unexpectedly: SyntaxError');
  });

  it('logs at most 200 characters of an error message', async () => {
    extract.mockRejectedValueOnce(new Error(`${'a'.repeat(200)}TAIL-NOT-LOGGED`));
    await post().field('tool_id', 'pdf-provenance').attach('file', PDF, 'x.pdf');
    const logged = String(logError.mock.calls.at(-1)?.[0]);
    expect(logged).toContain('a'.repeat(200));
    expect(logged).not.toContain('TAIL-NOT-LOGGED');
  });
});
