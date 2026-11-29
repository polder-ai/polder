/**
 * Unit / integration tests for DocumentsController. We exercise the
 * controller directly (not via supertest + multer) so we can mock the
 * document-tools service at the DocumentsClient boundary and feed
 * pre-baked buffers.
 *
 * Multer happy-path handling is well-covered upstream; what we care about
 * here is the gateway's validation chain + error mapping, each with its
 * stable ApiErrorBody code:
 *   - happy path → 201/200 with DocumentExtractResponse
 *   - oversize → 413 document_too_large
 *   - wrong MIME → 415 document_type_not_allowed
 *   - PDF MIME with PNG-bytes → 415 document_content_mismatch
 *   - service down → 503 document_service_unavailable
 *   - service 4xx → passed through as document_service_rejected
 *   - service 401/403 (it refused the gateway's token) → 502 document_service_error
 */

import {
  BadRequestException,
  HttpException,
  PayloadTooLargeException,
  ServiceUnavailableException,
  UnsupportedMediaTypeException,
} from '@nestjs/common';
import type { Request } from 'express';
import type { ApiErrorBody } from '@polder-ai/shared-types';

import type { DocumentToolsConfig } from '../config/configuration';

import {
  DocumentsClient,
  DocumentsSidecarHttpError,
  DocumentsSidecarUnreachableError,
} from './documents.client';
import { DocumentsController, type UploadFile } from './documents.controller';
import { DocumentsService } from './documents.service';

const PDF_PREFIX = Buffer.from([0x25, 0x50, 0x44, 0x46, 0x2d]);
const PNG_PREFIX = Buffer.from([0x89, 0x50, 0x4e, 0x47]);

function makePdfBuffer(sizeBytes: number): Buffer {
  const padding = Buffer.alloc(Math.max(0, sizeBytes - PDF_PREFIX.length), 0x20);
  return Buffer.concat([PDF_PREFIX, padding]);
}

function buildCfg(): DocumentToolsConfig {
  return {
    endpoint: 'http://127.0.0.1:8007',
    timeoutMs: 1000,
    pollIntervalMs: 500,
    maxFileSizeMb: 25,
    allowedMimeTypes: ['application/pdf'],
  };
}

function fakeReq(): Request {
  return {
    header: () => undefined,
    on: () => undefined,
    off: () => undefined,
  } as unknown as Request;
}

function uploadFileFrom(buffer: Buffer, mimetype: string): UploadFile {
  return {
    fieldname: 'file',
    originalname: 'real-name-MUST-NOT-LEAK.pdf',
    encoding: '7bit',
    mimetype,
    size: buffer.length,
    buffer,
  };
}

/** The ApiErrorBody of a rejected call, plus the exception for its class. */
async function rejection(
  call: Promise<unknown>,
): Promise<{ err: HttpException; body: ApiErrorBody }> {
  try {
    await call;
  } catch (err) {
    expect(err).toBeInstanceOf(HttpException);
    return {
      err: err as HttpException,
      body: (err as HttpException).getResponse() as ApiErrorBody,
    };
  }
  throw new Error('expected the call to reject');
}

describe('DocumentsController', () => {
  function build(clientOverride: Partial<DocumentsClient> = {}): {
    controller: DocumentsController;
    client: jest.Mocked<DocumentsClient>;
  } {
    const cfg = buildCfg();
    const client = {
      listTools: jest.fn(),
      extract: jest.fn(),
      getJob: jest.fn(),
      ...clientOverride,
    } as unknown as jest.Mocked<DocumentsClient>;
    const service = new DocumentsService(cfg, client);
    const controller = new DocumentsController(service, cfg);
    return { controller, client };
  }

  it('happy path: accepts a small valid PDF and returns the service response', async () => {
    const { controller, client } = build();
    client.extract.mockResolvedValueOnce({
      jobId: 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa',
      toolId: 'pdf-origin',
      status: 'queued',
      position: 0,
      queueSize: 1,
      message: 'queued',
    });
    const file = uploadFileFrom(makePdfBuffer(2048), 'application/pdf');
    const out = await controller.extract('user-1', file, 'pdf-origin', undefined, fakeReq());
    expect(out.jobId).toBe('aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa');
    // The service must NOT receive the original filename — confirm we
    // forwarded our generic blob name.
    expect(client.extract).toHaveBeenCalledWith(
      expect.objectContaining({ filename: 'upload.bin', toolId: 'pdf-origin' }),
      expect.anything(),
    );
  });

  it('returns 413 document_too_large when the file is larger than the cap', async () => {
    const { controller } = build();
    const file = uploadFileFrom(makePdfBuffer(30 * 1024 * 1024), 'application/pdf');
    const { err, body } = await rejection(
      controller.extract('user-1', file, 'pdf-origin', undefined, fakeReq()),
    );
    expect(err).toBeInstanceOf(PayloadTooLargeException);
    expect(body).toEqual({
      statusCode: 413,
      code: 'document_too_large',
      message: 'The file is larger than the allowed 25 MB.',
    });
  });

  it('returns 415 document_type_not_allowed when the MIME type is not on the allow-list', async () => {
    const { controller } = build();
    const file = uploadFileFrom(makePdfBuffer(100), 'image/png');
    const { err, body } = await rejection(
      controller.extract('user-1', file, 'pdf-origin', undefined, fakeReq()),
    );
    expect(err).toBeInstanceOf(UnsupportedMediaTypeException);
    expect(body).toMatchObject({ statusCode: 415, code: 'document_type_not_allowed' });
  });

  it('returns 415 document_content_mismatch when MIME claims PDF but bytes are PNG', async () => {
    const { controller } = build();
    const fakePdf = Buffer.concat([PNG_PREFIX, Buffer.alloc(100)]);
    const file = uploadFileFrom(fakePdf, 'application/pdf');
    const { err, body } = await rejection(
      controller.extract('user-1', file, 'pdf-origin', undefined, fakeReq()),
    );
    expect(err).toBeInstanceOf(UnsupportedMediaTypeException);
    expect(body).toMatchObject({ statusCode: 415, code: 'document_content_mismatch' });
  });

  it('returns 400 with a code and field when tool_id or the file is missing', async () => {
    const { controller } = build();
    const file = uploadFileFrom(makePdfBuffer(100), 'application/pdf');
    const noTool = await rejection(
      controller.extract('user-1', file, undefined, undefined, fakeReq()),
    );
    expect(noTool.err).toBeInstanceOf(BadRequestException);
    expect(noTool.body).toMatchObject({
      statusCode: 400,
      code: 'document_tool_missing',
      field: 'tool_id',
    });
    const noFile = await rejection(
      controller.extract('user-1', undefined, 'pdf-origin', undefined, fakeReq()),
    );
    expect(noFile.body).toMatchObject({
      statusCode: 400,
      code: 'document_file_missing',
      field: 'file',
    });
  });

  it('returns 503 document_service_unavailable when the service is unreachable', async () => {
    const { controller, client } = build();
    client.extract.mockRejectedValueOnce(new DocumentsSidecarUnreachableError());
    const file = uploadFileFrom(makePdfBuffer(2048), 'application/pdf');
    const { err, body } = await rejection(
      controller.extract('user-1', file, 'pdf-origin', undefined, fakeReq()),
    );
    expect(err).toBeInstanceOf(ServiceUnavailableException);
    expect(body.code).toBe('document_service_unavailable');
    expect(body.message).toMatch(/temporarily unreachable/i);
  });

  it('passes a service 4xx through as document_service_rejected, a 5xx as 502', async () => {
    const { controller, client } = build();
    client.getJob.mockRejectedValueOnce(
      new DocumentsSidecarHttpError(404, '{"detail":"job not found"}'),
    );
    const notFound = await rejection(
      controller.job('aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', fakeReq()),
    );
    expect(notFound.err.getStatus()).toBe(404);
    expect(notFound.body).toEqual({
      statusCode: 404,
      code: 'document_service_rejected',
      message: '{"detail":"job not found"}',
    });

    client.getJob.mockRejectedValueOnce(new DocumentsSidecarHttpError(500, 'boom'));
    const failed = await rejection(
      controller.job('aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', fakeReq()),
    );
    expect(failed.err.getStatus()).toBe(502);
    expect(failed.body.code).toBe('document_service_error');
    expect(failed.body.message).not.toContain('boom');
  });

  it.each([401, 403])(
    'turns a %i from the service (it refused the gateway, not the user) into 502',
    async (status) => {
      const { controller, client } = build();
      client.getJob.mockRejectedValueOnce(
        new DocumentsSidecarHttpError(status, '{"detail":"unauthorized"}'),
      );
      const { err, body } = await rejection(
        controller.job('aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', fakeReq()),
      );
      expect(err.getStatus()).toBe(502);
      expect(body).toEqual({
        statusCode: 502,
        code: 'document_service_error',
        message: 'The document service failed unexpectedly.',
      });

      client.listTools.mockRejectedValueOnce(new DocumentsSidecarHttpError(status, ''));
      const tools = await rejection(controller.tools(fakeReq()));
      expect(tools.err.getStatus()).toBe(502);
      expect(tools.body.code).toBe('document_service_error');
    },
  );

  it('GET /tools 503s when the service is unreachable', async () => {
    const { controller, client } = build();
    client.listTools.mockRejectedValueOnce(new DocumentsSidecarUnreachableError());
    await expect(controller.tools(fakeReq())).rejects.toBeInstanceOf(ServiceUnavailableException);
  });

  it('GET /tools returns the registry with label, description and result description', async () => {
    const { controller, client } = build();
    const registry = {
      tools: [
        {
          id: 'pdf-info',
          label: 'Show PDF details',
          description: 'Reads the page count, title, author and dates of a PDF.',
          supportedMime: ['application/pdf'],
          kind: 'deterministic' as const,
          estimatedSeconds: 3,
          extractionVersion: 1,
          result: {
            fields: [
              { key: 'title', label: 'Title', kind: 'text' as const },
              { key: 'hasTextLayer', label: 'Text layer', kind: 'boolean' as const },
            ],
          },
        },
      ],
    };
    client.listTools.mockResolvedValueOnce(registry);
    await expect(controller.tools(fakeReq())).resolves.toEqual(registry);
  });

  it('GET /jobs/:id rejects non-UUIDv4 ids with 400 document_job_id_invalid', async () => {
    const { controller } = build();
    const { err, body } = await rejection(controller.job('not-a-uuid', fakeReq()));
    expect(err).toBeInstanceOf(BadRequestException);
    expect(body).toMatchObject({ code: 'document_job_id_invalid', field: 'id' });
    expect(body.message).toMatch(/UUIDv4/);
  });
});
