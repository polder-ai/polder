/**
 * IncognitoService (ADR 0020, #252): sessions in memory, bound to their user, bounded, ended on
 * leave, idle timeout, missing heartbeat and shutdown; the wipe at start; the file checks; the
 * snippets of a session search; the in-memory history; and logs without names or text.
 */

import { HttpException, Logger } from '@nestjs/common';

import type { IncognitoConfig, ProjectsConfig } from '../config/configuration';
import {
  ProjectsAgentHttpError,
  ProjectsAgentUnavailableError,
  type ProjectsAgentClient,
} from '../projects/projects.client';
import { syntheticFile } from '../projects/projects.test-utils';

import { IncognitoService } from './incognito.service';

const CFG: IncognitoConfig = {
  enabled: true,
  idleMinutes: 30,
  maxBytes: 1000,
  maxSessions: 2,
  heartbeatSeconds: 30,
  heartbeatGraceSeconds: 180,
};
const PROJECTS: ProjectsConfig = {
  enabled: true,
  maxFileSizeMb: 1,
  allowedExtensions: ['pdf', 'txt', 'md'],
  maxDocumentsPerProject: 10,
  maxProjectsPerUser: 10,
  maxBytesPerUser: 10_000_000,
  timeoutMs: 1000,
  topK: 8,
  maxSources: 16,
  scoreFloor: null,
};
const SECRET_NAME = 'salary review Jansen.pdf';

function codeOf(err: unknown): unknown {
  return err instanceof HttpException
    ? (err.getResponse() as { code?: unknown }).code
    : String(err);
}

async function rejectsWith(promise: Promise<unknown> | (() => unknown), code: string) {
  let caught: unknown;
  try {
    await (typeof promise === 'function' ? promise() : promise);
  } catch (err) {
    caught = err;
  }
  expect(codeOf(caught)).toBe(code);
}

describe('IncognitoService', () => {
  let now: number;
  let agent: {
    configured: boolean;
    deleteAllSessions: jest.Mock;
    createSession: jest.Mock;
    putSessionDocument: jest.Mock;
    listSessionDocuments: jest.Mock;
    deleteSessionDocument: jest.Mock;
    searchSession: jest.Mock;
    deleteSession: jest.Mock;
  };
  let logged: string[];

  const make = (cfg: Partial<IncognitoConfig> = {}, projects: Partial<ProjectsConfig> = {}) =>
    new IncognitoService(
      { ...CFG, ...cfg },
      { ...PROJECTS, ...projects },
      () => 1,
      2,
      () => now,
      agent as unknown as ProjectsAgentClient,
    );

  beforeEach(() => {
    now = 1_000_000;
    logged = [];
    for (const level of ['log', 'warn', 'error', 'debug'] as const) {
      jest
        .spyOn(Logger.prototype, level)
        .mockImplementation((message: unknown, ..._rest: unknown[]) => {
          logged.push(JSON.stringify(message));
        });
    }
    agent = {
      configured: true,
      deleteAllSessions: jest.fn().mockResolvedValue(0),
      createSession: jest.fn().mockResolvedValue(undefined),
      putSessionDocument: jest.fn(async (_sid: string, id: string, _ext: string, b: Buffer) => ({
        id,
        status: 'queued',
        sha256: 'ab'.repeat(32),
        sizeBytes: b.length,
      })),
      listSessionDocuments: jest.fn().mockResolvedValue([]),
      deleteSessionDocument: jest.fn().mockResolvedValue(true),
      searchSession: jest.fn().mockResolvedValue([]),
      deleteSession: jest.fn().mockResolvedValue(undefined),
    };
  });

  afterEach(() => jest.restoreAllMocks());

  it('starts a session only after the agent wiped every earlier one', async () => {
    const service = make();
    const session = await service.create('user-a');
    expect(agent.deleteAllSessions).toHaveBeenCalledTimes(1);
    expect(agent.createSession).toHaveBeenCalledWith(session.id, {});
    expect(agent.deleteAllSessions.mock.invocationCallOrder[0]).toBeLessThan(
      agent.createSession.mock.invocationCallOrder[0],
    );
    expect(session).toMatchObject({
      idleSecondsLeft: 30 * 60,
      heartbeatSeconds: 30,
      uploads: [],
      totalBytes: 0,
    });
    await service.create('user-b');
    expect(agent.deleteAllSessions).toHaveBeenCalledTimes(1);
  });

  it('refuses a session while the agent has not confirmed the wipe', async () => {
    agent.deleteAllSessions.mockRejectedValue(new ProjectsAgentUnavailableError('starting'));
    const service = make();
    await rejectsWith(service.create('user-a'), 'project_agent_unavailable');
    expect(agent.createSession).not.toHaveBeenCalled();
    expect(service.size).toBe(0);
  });

  it('retries the wipe at start while the agent is still starting', async () => {
    agent.deleteAllSessions
      .mockRejectedValueOnce(new ProjectsAgentUnavailableError('starting'))
      .mockRejectedValueOnce(new ProjectsAgentUnavailableError('starting'))
      .mockResolvedValue(3);
    const service = make();
    await expect(service.wipeAtStart(1, 5)).resolves.toBe(true);
    expect(agent.deleteAllSessions).toHaveBeenCalledTimes(3);
  });

  it('is off while incognito or projects are off', async () => {
    await rejectsWith(make({ enabled: false }).create('user-a'), 'incognito_disabled');
    await rejectsWith(make({}, { enabled: false }).create('user-a'), 'incognito_disabled');
    expect(make({ enabled: false }).capability(true, true)).toBeUndefined();
  });

  it('binds a session to its user: another user gets 404 everywhere', async () => {
    const service = make();
    const { id } = await service.create('user-a');
    await rejectsWith(service.get('user-b', id), 'incognito_session_not_found');
    await rejectsWith(() => service.heartbeat('user-b', id), 'incognito_session_not_found');
    await rejectsWith(
      service.upload('user-b', id, { originalName: 'a.txt', buffer: Buffer.from('x') }),
      'incognito_session_not_found',
    );
    await rejectsWith(service.end('user-b', id, true), 'incognito_session_not_found');
    await service.end('user-b', id, false); // the beacon stays quiet and ends nothing
    expect(service.size).toBe(1);
    expect(agent.deleteSession).not.toHaveBeenCalled();
    await rejectsWith(service.get('user-a', 'not-a-uuid'), 'incognito_session_not_found');
  });

  it('keeps one session per user and at most maxSessions in all', async () => {
    const service = make();
    const first = await service.create('user-a');
    const second = await service.create('user-a');
    expect(agent.deleteSession).toHaveBeenCalledWith(first.id);
    await rejectsWith(service.get('user-a', first.id), 'incognito_session_not_found');
    await service.create('user-b');
    await rejectsWith(service.create('user-c'), 'incognito_session_limit_reached');
    expect(service.size).toBe(2);
    await service.get('user-a', second.id);
  });

  it('ends a session after the idle time, and deletes its files and history', async () => {
    const service = make();
    const { id } = await service.create('user-a');
    service.recordTurn(id, 'What is the secret plan?', 'An answer.');
    now += 29 * 60_000;
    service.heartbeat('user-a', id);
    expect(service.heartbeat('user-a', id).idleSecondsLeft).toBe(60);
    now += 60_000;
    service.heartbeat('user-a', id);
    await service.sweep();
    expect(agent.deleteSession).toHaveBeenCalledWith(id);
    await rejectsWith(service.get('user-a', id), 'incognito_session_not_found');
    expect(service.historySummary(id)).toBeUndefined();
  });

  it('a question or an upload resets the idle time; a heartbeat does not', async () => {
    const service = make();
    const { id } = await service.create('user-a');
    now += 20 * 60_000;
    service.sessionForQuestion('user-a', id);
    now += 20 * 60_000;
    service.heartbeat('user-a', id);
    await service.sweep();
    expect(service.size).toBe(1);
    expect(service.heartbeat('user-a', id).idleSecondsLeft).toBe(10 * 60);
  });

  it('ends a session whose heartbeat stopped (a closed tab)', async () => {
    const service = make();
    const kept = await service.create('user-a');
    const lost = await service.create('user-b');
    now += 170_000;
    service.heartbeat('user-a', kept.id);
    now += 20_000;
    await service.sweep();
    expect(agent.deleteSession).toHaveBeenCalledWith(lost.id);
    expect(agent.deleteSession).not.toHaveBeenCalledWith(kept.id);
    expect(service.size).toBe(1);
  });

  it('retries the delete at the agent until it succeeds', async () => {
    agent.deleteSession.mockRejectedValueOnce(new ProjectsAgentUnavailableError('down'));
    const service = make();
    const { id } = await service.create('user-a');
    await service.end('user-a', id, true);
    expect(service.size).toBe(0);
    await service.sweep();
    expect(agent.deleteSession).toHaveBeenCalledTimes(2);
    await service.sweep();
    expect(agent.deleteSession).toHaveBeenCalledTimes(2);
  });

  it('ends every session at shutdown', async () => {
    const service = make();
    const a = await service.create('user-a');
    const b = await service.create('user-b');
    await service.onModuleDestroy();
    expect(agent.deleteSession).toHaveBeenCalledWith(a.id);
    expect(agent.deleteSession).toHaveBeenCalledWith(b.id);
    expect(service.size).toBe(0);
  });

  describe('files', () => {
    it('checks a file like a project upload and stores it in the session', async () => {
      const service = make();
      const { id } = await service.create('user-a');
      const pdf = syntheticFile('pdf');
      const upload = await service.upload('user-a', id, { originalName: SECRET_NAME, buffer: pdf });
      expect(upload).toMatchObject({
        target: 'incognito',
        name: SECRET_NAME,
        extension: 'pdf',
        sizeBytes: pdf.length,
        status: 'queued',
        errorCode: null,
      });
      expect(agent.putSessionDocument).toHaveBeenCalledWith(
        id,
        upload.id,
        'pdf',
        pdf,
        1024 * 1024,
        {},
      );
      await rejectsWith(
        service.upload('user-a', id, { originalName: 'a.exe', buffer: Buffer.from('MZ') }),
        'project_type_not_allowed',
      );
      await rejectsWith(
        service.upload('user-a', id, { originalName: 'a.pdf', buffer: Buffer.from('plain') }),
        'project_content_mismatch',
      );
      await rejectsWith(
        service.upload('user-a', id, { originalName: 'a.pdf', buffer: Buffer.alloc(0) }),
        'project_file_missing',
      );
      expect(logged.join('\n')).not.toContain('Jansen');
    });

    it('holds a session to maxBytes, counting uploads still on their way', async () => {
      const service = make({ maxBytes: 30 });
      const { id } = await service.create('user-a');
      const file = (n: number) => ({ originalName: 'n.txt', buffer: Buffer.alloc(n, 'a') });
      const both = await Promise.allSettled([
        service.upload('user-a', id, file(20)),
        service.upload('user-a', id, file(20)),
      ]);
      expect(both.map((r) => r.status).sort()).toEqual(['fulfilled', 'rejected']);
      const refused = both.find((r) => r.status === 'rejected') as PromiseRejectedResult;
      expect(codeOf(refused.reason)).toBe('incognito_storage_limit_reached');
      await service.upload('user-a', id, file(10));
      const session = await service.get('user-a', id);
      expect(session.totalBytes).toBe(30);
    });

    it('gives the bytes back when the agent refuses a file or one is deleted', async () => {
      const service = make({ maxBytes: 30 });
      const { id } = await service.create('user-a');
      agent.putSessionDocument.mockRejectedValueOnce(
        new ProjectsAgentHttpError(415, 'content_mismatch'),
      );
      const file = { originalName: 'n.txt', buffer: Buffer.alloc(25, 'a') };
      await rejectsWith(service.upload('user-a', id, file), 'project_content_mismatch');
      const upload = await service.upload('user-a', id, file);
      const after = await service.removeUpload('user-a', id, upload.id);
      expect(agent.deleteSessionDocument).toHaveBeenCalledWith(id, upload.id, {});
      expect(after.uploads).toEqual([]);
      await service.upload('user-a', id, file);
    });

    it('reads the live status while a file is pending', async () => {
      const service = make();
      const { id } = await service.create('user-a');
      const upload = await service.upload('user-a', id, {
        originalName: 'a.txt',
        buffer: Buffer.from('kiwi'),
      });
      agent.listSessionDocuments.mockResolvedValue([
        { id: upload.id, status: 'failed', errorCode: 'no_text' },
      ]);
      const session = await service.get('user-a', id);
      expect(session.uploads[0]).toMatchObject({ status: 'failed', errorCode: 'no_text' });
    });
  });

  describe('search and history', () => {
    it('turns the session hits into incognito snippets without a path', async () => {
      const service = make();
      const { id } = await service.create('user-a');
      const upload = await service.upload('user-a', id, {
        originalName: SECRET_NAME,
        buffer: syntheticFile('pdf'),
      });
      expect(await service.search(id, 'q', 5)).toEqual([]); // the agent has nothing ready yet
      expect(agent.searchSession).toHaveBeenCalledTimes(1); // asked although the poll lagged
      agent.listSessionDocuments.mockResolvedValue([
        { id: upload.id, status: 'ready', errorCode: null },
      ]);
      await service.get('user-a', id);
      agent.searchSession.mockResolvedValue([
        { documentId: upload.id, chunkId: 4, text: 'kiwi', score: 0.9 },
        { documentId: 'unknown', chunkId: 1, text: 'x', score: 0.8 },
      ]);
      const snippets = await service.search(id, 'q', 5);
      expect(snippets).toEqual([
        {
          id: 'inc-0-4',
          source: 'incognito',
          title: SECRET_NAME,
          url: '',
          score: 0.9,
          text: 'kiwi',
          metadata: { uploadId: upload.id },
        },
      ]);
      agent.searchSession.mockRejectedValue(new ProjectsAgentUnavailableError('down'));
      await expect(service.search(id, 'q', 5)).rejects.toThrow(/^project_agent_unavailable$/);
    });

    it('keeps the last turns in memory only, in the thread summary format', async () => {
      const service = make();
      const { id } = await service.create('user-a');
      service.recordTurn(id, 'one?', 'A1');
      service.recordTurn(id, 'two?', 'A2');
      service.recordTurn(id, 'three?', 'A3');
      expect(service.historySummary(id)).toBe(
        'Previous question: two?\nPrevious answer: A2\nPrevious question: three?\nPrevious answer: A3',
      );
      await service.end('user-a', id, true);
      expect(service.historySummary(id)).toBeUndefined();
      expect(logged.join('\n')).not.toMatch(/two\?|A2/);
    });

    it('leaves the history out for a repeated question (#420)', async () => {
      const service = make();
      const { id } = await service.create('user-a');
      service.recordTurn(id, 'What is the notice period of the contract?', 'Six months.');
      expect(
        service.historySummary(id, 'What is the notice period of the contract'),
      ).toBeUndefined();
      expect(service.historySummary(id, 'And who signs the notice?')).toContain(
        'Previous answer: Six months.',
      );
    });
  });

  it('reports the capability with the configured limits', () => {
    const service = make();
    expect(service.capability(true, true)).toEqual({
      available: true,
      idleMinutes: 30,
      maxBytes: 1000,
    });
    expect(service.capability(true, false)?.available).toBe(false);
    expect(service.capability(false, true)?.available).toBe(false);
  });
});
