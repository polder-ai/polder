/**
 * ProjectsAgentClient against the agent's /projects contract (ADR 0017), with fetch mocked:
 * the bearer token on every call and only to loopback, no call at all without a token,
 * `redirect: 'error'`, raw bytes with `?ext=` on the store, and the error mapping (unreachable
 * or 503 → unavailable, other non-2xx with the agent's detail, malformed answers).
 */

import { Logger } from '@nestjs/common';

import type { AgentEndpointConfig, ProjectsConfig } from '../config/configuration';

import {
  ProjectsAgentClient,
  ProjectsAgentHttpError,
  ProjectsAgentResponseError,
  ProjectsAgentUnavailableError,
} from './projects.client';
import type { ProjectsAgentAuth } from './projects.tokens';

const PID = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa';
const DID = 'bbbbbbbb-bbbb-4bbb-9bbb-bbbbbbbbbbbb';
const FAKE_TOKEN = 'fake-projects-token-for-tests';
const auth: ProjectsAgentAuth = { header: () => `Bearer ${FAKE_TOKEN}` };

const cfg: ProjectsConfig = {
  enabled: true,
  maxFileSizeMb: 25,
  allowedExtensions: ['pdf', 'docx', 'xlsx', 'txt', 'md', 'html'],
  maxDocumentsPerProject: 200,
  maxProjectsPerUser: 50,
  maxBytesPerUser: 1024,
  timeoutMs: 1000,
  topK: 8,
  maxSources: 16,
  scoreFloor: null,
};
const agent: AgentEndpointConfig = { endpoint: 'http://127.0.0.1:7777', timeoutMs: 1, topK: 5 };

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'content-type': 'application/json' },
  });
}

describe('ProjectsAgentClient', () => {
  let fetchMock: jest.SpyInstance;
  let warn: jest.SpyInstance;

  beforeEach(() => {
    fetchMock = jest.spyOn(global, 'fetch');
    warn = jest.spyOn(Logger.prototype, 'warn').mockImplementation(() => undefined);
  });
  afterEach(() => jest.restoreAllMocks());

  const client = (a: AgentEndpointConfig = agent, credential: ProjectsAgentAuth | null = auth) =>
    new ProjectsAgentClient(cfg, a, credential);

  function lastCall(): { url: string; init: RequestInit } {
    const [url, init] = fetchMock.mock.calls.at(-1) as [string, RequestInit];
    return { url, init };
  }

  it('reaches the incognito sessions under /ephemeral with the same token (ADR 0020)', async () => {
    const c = client();
    fetchMock.mockResolvedValueOnce(jsonResponse({ id: PID }));
    await c.createSession(PID);
    expect(lastCall().url).toBe(`http://127.0.0.1:7777/ephemeral/${PID}`);
    expect(lastCall().init.method).toBe('PUT');

    fetchMock.mockResolvedValueOnce(
      jsonResponse({ id: DID, status: 'queued', sha256: 'ab'.repeat(32), sizeBytes: 3 }, 202),
    );
    await c.putSessionDocument(PID, DID, 'txt', Buffer.from('abc'), 1024);
    expect(lastCall().url).toBe(
      `http://127.0.0.1:7777/ephemeral/${PID}/documents/${DID}?ext=txt&max_bytes=1024`,
    );

    fetchMock.mockResolvedValueOnce(
      jsonResponse({ hits: [{ documentId: DID, chunkId: 0, text: 't', score: 1 }] }),
    );
    expect(await c.searchSession(PID, 'q', 3)).toHaveLength(1);
    expect(lastCall().url).toBe(`http://127.0.0.1:7777/ephemeral/${PID}/search`);

    fetchMock.mockResolvedValueOnce(jsonResponse({ detail: 'not_found' }, 404));
    expect(await c.deleteSessionDocument(PID, DID)).toBe(false);

    fetchMock.mockResolvedValueOnce(jsonResponse({ deletedSessions: 2 }));
    expect(await c.deleteAllSessions()).toBe(2);
    expect(lastCall().url).toBe('http://127.0.0.1:7777/ephemeral');
    expect(lastCall().init.method).toBe('DELETE');
    expect(lastCall().init.headers).toMatchObject({ Authorization: `Bearer ${FAKE_TOKEN}` });
  });

  it('sends the bearer token, refuses redirects, and forwards the request id', async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse({ projects: [PID] }));
    expect(await client().listProjects({ requestId: 'req-1' })).toEqual([PID]);
    const { url, init } = lastCall();
    expect(url).toBe('http://127.0.0.1:7777/projects');
    expect(init.method).toBe('GET');
    expect(init.redirect).toBe('error');
    expect(init.headers).toMatchObject({
      Authorization: `Bearer ${FAKE_TOKEN}`,
      'X-Request-ID': 'req-1',
    });
  });

  it('makes no call at all without a token: unavailable', async () => {
    const c = client(agent, null);
    expect(c.configured).toBe(false);
    await expect(c.listProjects()).rejects.toBeInstanceOf(ProjectsAgentUnavailableError);
    expect(await c.status()).toBe(false);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('makes no call when no agent serves projects: unavailable, with one warning', async () => {
    const c = new ProjectsAgentClient(cfg, null, auth);
    expect(c.configured).toBe(false);
    await expect(c.listProjects()).rejects.toBeInstanceOf(ProjectsAgentUnavailableError);
    expect(await c.status()).toBe(false);
    expect(fetchMock).not.toHaveBeenCalled();
    expect(warn).toHaveBeenCalledTimes(1);
  });

  it('never sends the token off loopback: unavailable, with one warning', async () => {
    const c = client({ ...agent, endpoint: 'http://agent.example.test:7777' });
    expect(c.configured).toBe(false);
    await expect(c.deleteProject(PID)).rejects.toBeInstanceOf(ProjectsAgentUnavailableError);
    expect(fetchMock).not.toHaveBeenCalled();
    expect(warn).toHaveBeenCalledTimes(1);
  });

  it('PUT: raw bytes as octet-stream with ?ext= and the size cap, and the agent’s answer', async () => {
    fetchMock.mockResolvedValueOnce(
      jsonResponse({ id: DID, status: 'queued', sha256: 'ab'.repeat(32), sizeBytes: 3 }, 202),
    );
    const bytes = Buffer.from('abc');
    const stored = await client().putDocument(PID, DID, 'pdf', bytes, 40 * 1024 * 1024);
    expect(stored).toEqual({ id: DID, status: 'queued', sha256: 'ab'.repeat(32), sizeBytes: 3 });
    const { url, init } = lastCall();
    expect(url).toBe(
      `http://127.0.0.1:7777/projects/${PID}/documents/${DID}?ext=pdf&max_bytes=41943040`,
    );
    expect(init.method).toBe('PUT');
    expect(init.body).toBe(bytes);
    expect(init.headers).toMatchObject({ 'content-type': 'application/octet-stream' });
  });

  it('PUT: an answer for another id is a malformed answer', async () => {
    fetchMock.mockResolvedValueOnce(
      jsonResponse({ id: PID, status: 'queued', sha256: 'x', sizeBytes: 3 }, 202),
    );
    await expect(
      client().putDocument(PID, DID, 'pdf', Buffer.from('abc'), 1024),
    ).rejects.toBeInstanceOf(ProjectsAgentResponseError);
  });

  it.each([
    [413, 'too_large'],
    [415, 'type_not_allowed'],
    [415, 'content_mismatch'],
    [409, 'exists'],
  ])('PUT: HTTP %i carries the agent’s detail %s', async (status, detail) => {
    fetchMock.mockResolvedValueOnce(jsonResponse({ detail }, status));
    const err = await client()
      .putDocument(PID, DID, 'pdf', Buffer.from('abc'), 1024)
      .catch((e: unknown) => e);
    expect(err).toBeInstanceOf(ProjectsAgentHttpError);
    expect(err).toMatchObject({ status, detail });
  });

  it('drops a detail that is free text, not a code: it goes into error messages and logs', async () => {
    // A detail that quotes a file name, as a validation message might (#397).
    fetchMock.mockResolvedValueOnce(
      jsonResponse({ detail: 'cannot read Severance zebra-4711.pdf' }, 422),
    );
    const err = await client()
      .putDocument(PID, DID, 'pdf', Buffer.from('abc'), 1024)
      .catch((e: unknown) => e);
    expect(err).toMatchObject({ status: 422, detail: '' });
    expect((err as Error).message).not.toContain('zebra-4711');
  });

  it('maps connection refused, timeouts and HTTP 503 to unavailable', async () => {
    fetchMock.mockRejectedValueOnce(new TypeError('fetch failed'));
    await expect(client().listDocuments(PID)).rejects.toBeInstanceOf(ProjectsAgentUnavailableError);
    fetchMock.mockRejectedValueOnce(new DOMException('timed out', 'TimeoutError'));
    await expect(client().listDocuments(PID)).rejects.toBeInstanceOf(ProjectsAgentUnavailableError);
    fetchMock.mockResolvedValueOnce(jsonResponse({ detail: 'projects_unavailable' }, 503));
    await expect(client().listDocuments(PID)).rejects.toBeInstanceOf(ProjectsAgentUnavailableError);
  });

  it('warns once when the agent refuses the token, without the token', async () => {
    const c = client();
    fetchMock.mockResolvedValue(jsonResponse({ detail: 'unauthorized' }, 401));
    await expect(c.listProjects()).rejects.toMatchObject({ status: 401 });
    await expect(c.listProjects()).rejects.toMatchObject({ status: 401 });
    expect(warn).toHaveBeenCalledTimes(1);
    expect(String(warn.mock.calls[0]?.[0])).not.toContain(FAKE_TOKEN);
  });

  it('lists documents with their status; an unknown error code reads as null', async () => {
    fetchMock.mockResolvedValueOnce(
      jsonResponse({
        documents: [
          { id: DID, status: 'failed', errorCode: 'no_text' },
          { id: PID, status: 'ready', errorCode: 'from_a_newer_agent' },
        ],
      }),
    );
    expect(await client().listDocuments(PID)).toEqual([
      { id: DID, status: 'failed', errorCode: 'no_text' },
      { id: PID, status: 'ready', errorCode: null },
    ]);
    expect(lastCall().url).toBe(`http://127.0.0.1:7777/projects/${PID}/documents`);
  });

  it('an unknown status is a malformed answer', async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse({ documents: [{ id: DID, status: 'odd' }] }));
    await expect(client().listDocuments(PID)).rejects.toBeInstanceOf(ProjectsAgentResponseError);
  });

  it('deleteDocument: true when deleted, false when the agent does not know it', async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse({ id: DID, deleted: true }));
    expect(await client().deleteDocument(PID, DID)).toBe(true);
    expect(lastCall().init.method).toBe('DELETE');
    fetchMock.mockResolvedValueOnce(jsonResponse({ detail: 'not_found' }, 404));
    expect(await client().deleteDocument(PID, DID)).toBe(false);
    fetchMock.mockResolvedValueOnce(jsonResponse({ detail: 'boom' }, 500));
    await expect(client().deleteDocument(PID, DID)).rejects.toBeInstanceOf(ProjectsAgentHttpError);
  });

  it('deleteProject: the agent’s count', async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse({ id: PID, deletedDocuments: 4 }));
    expect(await client().deleteProject(PID)).toBe(4);
    expect(lastCall().url).toBe(`http://127.0.0.1:7777/projects/${PID}`);
  });

  it('search: query and topK as JSON, hits validated', async () => {
    fetchMock.mockResolvedValueOnce(
      jsonResponse({
        hits: [{ documentId: DID, chunkId: 3, text: 'synthetic chunk', score: 0.7, metadata: {} }],
      }),
    );
    expect(await client().search(PID, 'a question', 5)).toEqual([
      { documentId: DID, chunkId: 3, text: 'synthetic chunk', score: 0.7 },
    ]);
    const { url, init } = lastCall();
    expect(url).toBe(`http://127.0.0.1:7777/projects/${PID}/search`);
    expect(JSON.parse(String(init.body))).toEqual({ query: 'a question', topK: 5 });
    fetchMock.mockResolvedValueOnce(jsonResponse({ hits: [{ documentId: DID }] }));
    await expect(client().search(PID, 'q', 5)).rejects.toBeInstanceOf(ProjectsAgentResponseError);
  });

  it('status: true only for available: true; never throws', async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse({ available: true, maxFileSizeMb: 25 }));
    expect(await client().status()).toBe(true);
    expect(lastCall().url).toBe('http://127.0.0.1:7777/projects/status');
    fetchMock.mockResolvedValueOnce(jsonResponse({ detail: 'projects_unavailable' }, 503));
    expect(await client().status()).toBe(false);
    fetchMock.mockRejectedValueOnce(new TypeError('fetch failed'));
    expect(await client().status()).toBe(false);
  });
  describe('the /uploads routes (ADR 0020)', () => {
    const UID = 'cccccccc-cccc-4ccc-8ccc-cccccccccccc';

    it('writes the bytes with the token, the name only in a header, never in the URL', async () => {
      fetchMock.mockResolvedValueOnce(
        jsonResponse(
          { id: UID, status: 'waiting', storedName: 'Q3 ü.pdf', sha256: 'ab', sizeBytes: 4 },
          202,
        ),
      );
      const stored = await client().putUpload(UID, 'pdf', Buffer.from('%PDF'), 1024, 'Q3 ü.pdf');
      expect(stored).toEqual({ id: UID, storedName: 'Q3 ü.pdf', sha256: 'ab', sizeBytes: 4 });
      const { url, init } = lastCall();
      expect(url).toBe(`http://127.0.0.1:7777/uploads/${UID}?ext=pdf&max_bytes=1024`);
      expect(url).not.toContain('Q3');
      expect(init.method).toBe('PUT');
      expect(init.redirect).toBe('error');
      expect(init.headers).toMatchObject({
        Authorization: `Bearer ${FAKE_TOKEN}`,
        'x-polder-upload-name': 'Q3%20%C3%BC.pdf',
        'content-type': 'application/octet-stream',
      });
    });

    it('a header from the caller cannot replace the token', async () => {
      fetchMock.mockResolvedValueOnce(
        jsonResponse({ id: UID, storedName: 'a.pdf', sha256: 'ab', sizeBytes: 1 }, 202),
      );
      await client().putUpload(UID, 'pdf', Buffer.from('%'), 1, 'a.pdf');
      expect(lastCall().init.headers).toMatchObject({ Authorization: `Bearer ${FAKE_TOKEN}` });
    });

    it('reads the status and the run progress; unknown values read as null', async () => {
      fetchMock.mockResolvedValueOnce(
        jsonResponse({
          id: UID,
          status: 'failed',
          errorCode: 'something_new',
          storedName: 'a.pdf',
          index: { phase: 'warp', filesDone: -1, filesTotal: 3 },
        }),
      );
      expect(await client().getUpload(UID)).toEqual({
        id: UID,
        status: 'failed',
        errorCode: null,
        storedName: 'a.pdf',
        index: { phase: null, filesDone: null, filesTotal: 3 },
      });
      fetchMock.mockResolvedValueOnce(jsonResponse({ id: UID, status: 'done', storedName: 'a' }));
      await expect(client().getUpload(UID)).rejects.toBeInstanceOf(ProjectsAgentResponseError);
    });

    it('deletes: removed, gone (404 reads false), changed (409 thrown)', async () => {
      fetchMock.mockResolvedValueOnce(jsonResponse({ id: UID, deleted: true, fileRemoved: true }));
      expect(await client().deleteUpload(UID)).toBe(true);
      fetchMock.mockResolvedValueOnce(jsonResponse({ detail: 'not_found' }, 404));
      expect(await client().deleteUpload(UID)).toBe(false);
      fetchMock.mockResolvedValueOnce(jsonResponse({ detail: 'changed' }, 409));
      await expect(client().deleteUpload(UID)).rejects.toMatchObject({
        status: 409,
        detail: 'changed',
      });
      expect(lastCall().init.method).toBe('DELETE');
    });
  });
});
