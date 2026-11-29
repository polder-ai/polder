/**
 * Unit tests for DocumentsClient against the wire contract of the
 * document-tools service (services/document-tools): `GET /tools` with
 * `label`/`description` and the result description, multipart `POST /extract`
 * without the original filename, `GET /jobs/{jobId}` with a tool's generic
 * payload passed through unchanged, and the
 * unreachable / non-2xx mapping. Every call carries the service's bearer token
 * (#120), only to a loopback endpoint, and never follows a redirect.
 */

import { Logger } from '@nestjs/common';
import type { DocumentJobStatus, DocumentToolsRegistryResponse } from '@polder-ai/shared-types';

import type { DocumentToolsConfig } from '../config/configuration';

import {
  DocumentsClient,
  DocumentsSidecarHttpError,
  DocumentsSidecarUnreachableError,
} from './documents.client';
import type { DocumentToolsAuth } from './documents.tokens';

const cfg: DocumentToolsConfig = {
  endpoint: 'http://127.0.0.1:8007',
  timeoutMs: 1000,
  pollIntervalMs: 500,
  maxFileSizeMb: 25,
  allowedMimeTypes: ['application/pdf'],
};

const JOB_ID = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa';

const FAKE_TOKEN = 'fake-document-tools-token-for-tests';
const auth: DocumentToolsAuth = { header: () => `Bearer ${FAKE_TOKEN}` };

const EMPTY_JOB: DocumentJobStatus = {
  jobId: JOB_ID,
  toolId: 'pdf-origin',
  status: 'queued',
  fileSha256: 'a'.repeat(64),
  fileSizeBytes: 1,
  createdAt: 1,
  startedAt: null,
  finishedAt: null,
  queueSeconds: 0,
  runSeconds: 0,
  totalSeconds: 0,
  position: 0,
  queueSize: 0,
  isBusy: false,
  result: null,
  error: null,
};

/** One call of each kind, so a test can check what every request sends. */
async function callAll(
  client: DocumentsClient,
  fetchMock: jest.SpyInstance,
): Promise<RequestInit[]> {
  fetchMock
    .mockResolvedValueOnce(jsonResponse({ tools: [] }))
    .mockResolvedValueOnce(
      jsonResponse({
        jobId: JOB_ID,
        toolId: 'pdf-origin',
        status: 'queued',
        position: 0,
        queueSize: 1,
        message: '',
      }),
    )
    .mockResolvedValueOnce(jsonResponse(EMPTY_JOB));
  await client.listTools('req-1');
  await client.extract({
    toolId: 'pdf-origin',
    filename: 'upload.bin',
    mimeType: 'application/pdf',
    buffer: Buffer.from('%PDF-1.7'),
  });
  await client.getJob(JOB_ID);
  expect(fetchMock).toHaveBeenCalledTimes(3);
  return fetchMock.mock.calls.map((call) => call[1] as RequestInit);
}

function sentHeaders(init: RequestInit): Record<string, string> {
  return init.headers as Record<string, string>;
}

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'content-type': 'application/json' },
  });
}

describe('DocumentsClient', () => {
  let fetchMock: jest.SpyInstance;
  afterEach(() => fetchMock?.mockRestore());

  it('GET /tools returns the registry with label, description and result description', async () => {
    const registry: DocumentToolsRegistryResponse = {
      tools: [
        {
          id: 'pdf-info',
          label: 'Show PDF details',
          description: 'Reads the page count, title, author and dates of a PDF.',
          supportedMime: ['application/pdf'],
          kind: 'deterministic',
          estimatedSeconds: 3,
          extractionVersion: 1,
          result: {
            fields: [
              { key: 'title', label: 'Title', kind: 'text' },
              { key: 'pageCount', label: 'Pages', kind: 'number' },
              {
                key: 'lines',
                label: 'Lines',
                kind: 'table',
                columns: [{ key: 'amount', label: 'Amount', kind: 'number' }],
              },
            ],
          },
        },
      ],
    };
    fetchMock = jest.spyOn(globalThis, 'fetch').mockResolvedValueOnce(jsonResponse(registry));
    const res = await new DocumentsClient(cfg).listTools('req-1');
    expect(res).toEqual(registry);
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe('http://127.0.0.1:8007/tools');
    expect(init.method).toBe('GET');
    expect((init.headers as Record<string, string>)['X-Request-ID']).toBe('req-1');
  });

  it('POST /extract sends tool_id, options and the file under a generic name', async () => {
    fetchMock = jest.spyOn(globalThis, 'fetch').mockResolvedValueOnce(
      jsonResponse({
        jobId: JOB_ID,
        toolId: 'pdf-origin',
        status: 'queued',
        position: 0,
        queueSize: 1,
        message: `Queued. Use GET /jobs/${JOB_ID} to poll status.`,
      }),
    );
    const res = await new DocumentsClient(cfg).extract({
      toolId: 'pdf-origin',
      filename: 'upload.bin',
      mimeType: 'application/pdf',
      buffer: Buffer.from('%PDF-1.7'),
      options: '{"ocr":true}',
    });
    expect(res.jobId).toBe(JOB_ID);
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe('http://127.0.0.1:8007/extract');
    expect(init.method).toBe('POST');
    const form = init.body as FormData;
    expect(form.get('tool_id')).toBe('pdf-origin');
    expect(form.get('options')).toBe('{"ocr":true}');
    const file = form.get('file') as File;
    expect(file.name).toBe('upload.bin');
    expect(file.type).toBe('application/pdf');
  });

  it('GET /jobs/{jobId} passes a tool result with its generic payload through unchanged', async () => {
    const payload = {
      title: 'Quarterly report',
      pageCount: 2,
      created: '2000-01-01T00:00:00+00:00',
      hasTextLayer: true,
      lines: [{ amount: 3 }],
    };
    const status: DocumentJobStatus = {
      jobId: JOB_ID,
      toolId: 'pdf-info',
      status: 'done',
      fileSha256: 'a'.repeat(64),
      fileSizeBytes: 2048,
      createdAt: 1,
      startedAt: 2,
      finishedAt: 3,
      queueSeconds: 0.001,
      runSeconds: 0.001,
      totalSeconds: 0.002,
      position: 0,
      queueSize: 0,
      isBusy: false,
      result: {
        toolId: 'pdf-info',
        bestConfidence: 1,
        evidence: [],
        extractionVersion: 1,
        payload,
      },
      error: null,
    };
    fetchMock = jest.spyOn(globalThis, 'fetch').mockResolvedValueOnce(jsonResponse(status));
    const res = await new DocumentsClient(cfg).getJob(JOB_ID);
    expect(fetchMock.mock.calls[0][0]).toBe(`http://127.0.0.1:8007/jobs/${JOB_ID}`);
    expect(res).toEqual(status);
  });

  it('maps a connection failure to DocumentsSidecarUnreachableError', async () => {
    fetchMock = jest
      .spyOn(globalThis, 'fetch')
      .mockRejectedValueOnce(new TypeError('fetch failed'));
    await expect(new DocumentsClient(cfg).listTools()).rejects.toBeInstanceOf(
      DocumentsSidecarUnreachableError,
    );
  });

  it('maps a non-2xx answer to DocumentsSidecarHttpError with the status and body', async () => {
    fetchMock = jest
      .spyOn(globalThis, 'fetch')
      .mockResolvedValueOnce(jsonResponse({ detail: 'job not found' }, 404));
    const err = await new DocumentsClient(cfg).getJob(JOB_ID).catch((e: unknown) => e);
    expect(err).toBeInstanceOf(DocumentsSidecarHttpError);
    expect((err as DocumentsSidecarHttpError).status).toBe(404);
    expect((err as DocumentsSidecarHttpError).bodyText).toContain('job not found');
  });

  it('sends the bearer token on /tools, /extract and /jobs/{id}', async () => {
    fetchMock = jest.spyOn(globalThis, 'fetch');
    const inits = await callAll(new DocumentsClient(cfg, auth), fetchMock);
    for (const init of inits) {
      expect(sentHeaders(init)['Authorization']).toBe(`Bearer ${FAKE_TOKEN}`);
    }
    expect(sentHeaders(inits[0])['X-Request-ID']).toBe('req-1');
  });

  it('sends no token when none is configured', async () => {
    fetchMock = jest.spyOn(globalThis, 'fetch');
    // The control: with a token, the same calls do carry it.
    const withToken = await callAll(new DocumentsClient(cfg, auth), fetchMock);
    expect(sentHeaders(withToken[0])['Authorization']).toBe(`Bearer ${FAKE_TOKEN}`);
    for (const configured of [undefined, null]) {
      fetchMock.mockReset();
      const inits = await callAll(new DocumentsClient(cfg, configured), fetchMock);
      for (const init of inits) {
        expect(Object.keys(sentHeaders(init)).map((k) => k.toLowerCase())).not.toContain(
          'authorization',
        );
      }
    }
  });

  it.each([
    'http://192.0.2.10:8007',
    'http://example.com:8007',
    'http://127.0.0.1.example.com:8007',
  ])('sends no token to an endpoint off loopback (%s)', async (endpoint) => {
    fetchMock = jest.spyOn(globalThis, 'fetch');
    // The control: the same client on loopback does send it.
    const onLoopback = await callAll(new DocumentsClient(cfg, auth), fetchMock);
    expect(sentHeaders(onLoopback[0])['Authorization']).toBe(`Bearer ${FAKE_TOKEN}`);
    fetchMock.mockReset();
    const inits = await callAll(new DocumentsClient({ ...cfg, endpoint }, auth), fetchMock);
    for (const init of inits) {
      expect(JSON.stringify(init.headers)).not.toContain(FAKE_TOKEN);
    }
  });

  it.each(['http://localhost:8007', 'http://[::1]:8007'])(
    'sends the token to the loopback endpoint %s',
    async (endpoint) => {
      fetchMock = jest.spyOn(globalThis, 'fetch');
      const inits = await callAll(new DocumentsClient({ ...cfg, endpoint }, auth), fetchMock);
      expect(
        inits.every((init) => sentHeaders(init)['Authorization'] === `Bearer ${FAKE_TOKEN}`),
      ).toBe(true);
    },
  );

  it('refuses to follow a redirect on every call', async () => {
    fetchMock = jest.spyOn(globalThis, 'fetch');
    const inits = await callAll(new DocumentsClient(cfg, auth), fetchMock);
    expect(inits.map((init) => init.redirect)).toEqual(['error', 'error', 'error']);
  });

  describe('when the service refuses the token', () => {
    let warn: jest.SpyInstance;
    beforeEach(() => {
      warn = jest.spyOn(Logger.prototype, 'warn').mockImplementation(() => undefined);
    });
    afterEach(() => warn.mockRestore());

    const extractArgs = {
      toolId: 'pdf-origin',
      filename: 'upload.bin',
      mimeType: 'application/pdf',
      buffer: Buffer.from('%PDF-1.7'),
    };

    it('warns once, without the token, when the service answers 401 or 403', async () => {
      fetchMock = jest
        .spyOn(globalThis, 'fetch')
        .mockResolvedValueOnce(jsonResponse({ detail: 'unauthorized' }, 401))
        .mockResolvedValueOnce(jsonResponse({ detail: 'unauthorized' }, 401))
        .mockResolvedValueOnce(jsonResponse({ detail: 'forbidden' }, 403));
      const client = new DocumentsClient(cfg, auth);

      const errors = [
        await client.listTools().catch((e: unknown) => e),
        await client.extract(extractArgs).catch((e: unknown) => e),
        await client.getJob(JOB_ID).catch((e: unknown) => e),
      ];

      expect(errors.map((e) => (e as DocumentsSidecarHttpError).status)).toEqual([401, 401, 403]);
      for (const err of errors) {
        expect(err).toBeInstanceOf(DocumentsSidecarHttpError);
      }
      expect(warn).toHaveBeenCalledTimes(1);
      const message = String(warn.mock.calls[0][0]);
      expect(message).toContain('POLDER_DOCUMENT_TOOLS_TOKEN');
      expect(message).not.toContain(FAKE_TOKEN);
      expect(JSON.stringify(warn.mock.calls)).not.toContain(FAKE_TOKEN);
    });

    it('does not warn on other non-2xx answers', async () => {
      fetchMock = jest
        .spyOn(globalThis, 'fetch')
        .mockResolvedValueOnce(jsonResponse({ detail: 'job not found' }, 404))
        .mockResolvedValueOnce(jsonResponse({ detail: 'boom' }, 500))
        .mockResolvedValueOnce(jsonResponse({ detail: 'unauthorized' }, 401));
      const client = new DocumentsClient(cfg, auth);

      await expect(client.getJob(JOB_ID)).rejects.toBeInstanceOf(DocumentsSidecarHttpError);
      await expect(client.listTools()).rejects.toBeInstanceOf(DocumentsSidecarHttpError);
      expect(warn).not.toHaveBeenCalled();
      // The control: a refusal after them still gets its one warning.
      await expect(client.listTools()).rejects.toBeInstanceOf(DocumentsSidecarHttpError);
      expect(warn).toHaveBeenCalledTimes(1);
    });
  });
});
