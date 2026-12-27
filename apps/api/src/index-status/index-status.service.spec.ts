/**
 * IndexStatusService and IndexStatusClient against the `index` block of the index-status
 * agent's `GET /v1/status` (issue #225, ADR 0025), with fetch mocked: the four run states and no run, the agent
 * unreachable, timed out or answering 503/500/not JSON, malformed blocks of several shapes, the
 * run error cleaned and cut, the other keys of `/status` dropped, and a warning only when the
 * agent's state changes. The answers are synthetic.
 */

import { Logger } from '@nestjs/common';

import type { AgentEndpointConfig } from '../config/configuration';

import { IndexStatusClient } from './index-status.client';
import {
  ERROR_MAX_CHARS,
  IndexStatusService,
  cleanError,
  cleanRootText,
} from './index-status.service';

const cfg: AgentEndpointConfig = {
  endpoint: 'http://127.0.0.1:7777',
  timeoutMs: 5000,
  topK: 5,
};

const ROOTS = [{ key: 'docs', path: '/srv/docs' }];

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'content-type': 'application/json' },
  });
}

function run(over: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    id: 42,
    state: 'running',
    phase: 'parse',
    files_done: 120,
    files_total: 800,
    files_failed: 3,
    started_at: '2026-12-07T10:00:00.123456+00:00',
    ended_at: null,
    error: null,
    ...over,
  };
}

/** A `/status` body as the agent sends it, with the keys the gateway must drop. */
function agentStatus(index: Record<string, unknown>): Record<string, unknown> {
  return {
    last_run: { id: 41, status: 'ok' },
    stats: { files: 800 },
    pipeline_running: true,
    potential_domains: [{ name: 'finance', path: '/srv/docs/finance' }],
    schedule: { enabled: false, cron: '0 2 * * *' },
    index,
  };
}

describe('IndexStatusService', () => {
  let fetchMock: jest.SpyInstance;
  let service: IndexStatusService;

  beforeEach(() => {
    service = new IndexStatusService(new IndexStatusClient(cfg));
    // Quiet; the logging tests below look at these spies.
    jest.spyOn(Logger.prototype, 'warn').mockImplementation(() => undefined);
    jest.spyOn(Logger.prototype, 'log').mockImplementation(() => undefined);
  });

  afterEach(() => {
    fetchMock?.mockRestore();
    jest.restoreAllMocks();
  });

  const answer = (body: unknown, status = 200): void => {
    // A fresh Response per call: a body can be read once.
    fetchMock = jest
      .spyOn(globalThis, 'fetch')
      .mockImplementation(() => Promise.resolve(jsonResponse(body, status)));
  };

  describe('the run states', () => {
    it('maps a running run: phase and counters, roots, the run as lastRun', async () => {
      answer(agentStatus({ roots: ROOTS, run: run() }));
      const res = await service.status({ requestId: 'req-1' });
      expect(res).toStrictEqual({
        agent: 'ok',
        status: {
          phase: 'parse',
          filesDone: 120,
          filesTotal: 800,
          failed: 3,
          roots: ROOTS,
          lastRun: {
            id: '42',
            state: 'running',
            startedAt: '2026-12-07T10:00:00.123456+00:00',
            endedAt: null,
            error: null,
            filesFailed: 3,
          },
        },
      });

      // GET {endpoint}/v1/status, no credential, the request id passed on, a timeout signal.
      expect(fetchMock).toHaveBeenCalledTimes(1);
      const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
      expect(url).toBe('http://127.0.0.1:7777/v1/status');
      expect(init.method).toBe('GET');
      expect(init.redirect).toBe('error');
      expect(init.signal).toBeInstanceOf(AbortSignal);
      const headers = init.headers as Record<string, string>;
      expect(Object.keys(headers).map((h) => h.toLowerCase())).not.toContain('authorization');
      expect(headers['X-Request-ID'] ?? headers['x-request-id']).toBe('req-1');
    });

    it('passes on the uploads folder (ADR 0020), cleaned, and leaves it out when absent', async () => {
      answer(
        agentStatus({ roots: ROOTS, run: null, uploads_folder: '/srv/docs/Polder\u202euploads' }),
      );
      expect((await service.status()).status?.uploadsFolder).toBe('/srv/docs/Polder\uFFFDuploads');

      answer(agentStatus({ roots: ROOTS, run: run(), uploads_folder: null }));
      expect((await service.status()).status).toHaveProperty('uploadsFolder', null);

      answer(agentStatus({ roots: ROOTS, run: null }));
      expect((await service.status()).status).not.toHaveProperty('uploadsFolder');

      for (const folder of ['', 42, ['/srv']]) {
        answer(agentStatus({ roots: ROOTS, run: null, uploads_folder: folder }));
        expect(await service.status()).toStrictEqual({ agent: 'error', status: null });
      }
    });

    it('passes on the number of files to retry (issue #402), and leaves it out when absent', async () => {
      answer(agentStatus({ roots: ROOTS, run: null, files_to_retry: 7 }));
      expect((await service.status()).status).toHaveProperty('filesToRetry', 7);

      answer(agentStatus({ roots: ROOTS, run: null, files_to_retry: 0 }));
      expect((await service.status()).status).toHaveProperty('filesToRetry', 0);

      answer(agentStatus({ roots: ROOTS, run: null }));
      expect((await service.status()).status).not.toHaveProperty('filesToRetry');

      for (const bad of [-1, 1.5, '3', null, true]) {
        answer(agentStatus({ roots: ROOTS, run: null, files_to_retry: bad }));
        expect(await service.status()).toStrictEqual({ agent: 'error', status: null });
      }
    });

    it('passes on the files waiting for the classifier (issue #401), and leaves it out when absent', async () => {
      answer(agentStatus({ roots: ROOTS, run: null, files_unclassified: 5 }));
      expect((await service.status()).status).toHaveProperty('filesUnclassified', 5);

      answer(agentStatus({ roots: ROOTS, run: null, files_unclassified: 0 }));
      expect((await service.status()).status).toHaveProperty('filesUnclassified', 0);

      answer(agentStatus({ roots: ROOTS, run: null }));
      expect((await service.status()).status).not.toHaveProperty('filesUnclassified');

      for (const bad of [-1, 1.5, '3', null, true]) {
        answer(agentStatus({ roots: ROOTS, run: null, files_unclassified: bad }));
        expect(await service.status()).toStrictEqual({ agent: 'error', status: null });
      }
    });

    it('passes on what a run left for the classifier, when the agent says so', async () => {
      answer(agentStatus({ roots: ROOTS, run: run({ files_unclassified: 2 }) }));
      expect((await service.status()).status?.lastRun).toHaveProperty('filesUnclassified', 2);

      answer(agentStatus({ roots: ROOTS, run: run() }));
      expect((await service.status()).status?.lastRun).not.toHaveProperty('filesUnclassified');

      answer(agentStatus({ roots: ROOTS, run: run({ files_unclassified: -1 }) }));
      expect(await service.status()).toStrictEqual({ agent: 'error', status: null });
    });

    it('passes on whether scans are read (#486), and leaves it out when absent', async () => {
      for (const [available, state] of [
        [true, 'on'],
        [false, 'on'],
        [false, 'off'],
        [false, 'config_off'],
      ]) {
        const index = { roots: ROOTS, run: null, ocr_available: available, ocr_switch: state };
        answer(agentStatus(index));
        expect((await service.status()).status).toMatchObject({
          ocrAvailable: available,
          ocrSwitch: state,
        });
      }

      answer(agentStatus({ roots: ROOTS, run: null }));
      const { status } = await service.status();
      expect(status).not.toHaveProperty('ocrAvailable');
      expect(status).not.toHaveProperty('ocrSwitch');

      for (const bad of [{ ocr_available: 'yes' }, { ocr_switch: 'maybe' }, { ocr_switch: null }]) {
        answer(agentStatus({ roots: ROOTS, run: null, ...bad }));
        expect(await service.status()).toStrictEqual({ agent: 'error', status: null });
      }
    });

    it('keeps null counters of a phase without them (embed)', async () => {
      answer(
        agentStatus({
          roots: ROOTS,
          run: run({ phase: 'embed', files_done: null, files_total: null }),
        }),
      );
      const res = await service.status();
      expect(res.agent).toBe('ok');
      expect(res.status).toMatchObject({ phase: 'embed', filesDone: null, filesTotal: null });
    });

    it.each(['finished', 'failed', 'interrupted'])(
      'drops phase and counters of a %s run but keeps its failed files',
      async (state) => {
        answer(
          agentStatus({
            roots: ROOTS,
            run: run({
              state,
              phase: 'classify',
              ended_at: '2026-12-07T11:00:00+00:00',
              files_failed: 7,
              error: state === 'finished' ? null : 'the model server stopped',
            }),
          }),
        );
        const res = await service.status();
        expect(res).toStrictEqual({
          agent: 'ok',
          status: {
            phase: null,
            filesDone: null,
            filesTotal: null,
            failed: 7,
            roots: ROOTS,
            lastRun: {
              id: '42',
              state,
              startedAt: '2026-12-07T10:00:00.123456+00:00',
              endedAt: '2026-12-07T11:00:00+00:00',
              error: state === 'finished' ? null : 'the model server stopped',
              filesFailed: 7,
            },
          },
        });
      },
    );

    it('answers no run yet with zero failed files and no lastRun', async () => {
      answer(agentStatus({ roots: [], run: null }));
      expect(await service.status()).toStrictEqual({
        agent: 'ok',
        status: {
          phase: null,
          filesDone: null,
          filesTotal: null,
          failed: 0,
          roots: [],
          lastRun: null,
        },
      });
    });

    it('drops every other key of /status, the block, the roots and the run', async () => {
      answer({
        ...agentStatus({
          roots: [{ key: 'docs', path: '/srv/docs', domains: ['finance'] }],
          run: run({ pid: 98765, log_path: '/var/log/index.log' }),
          queue: ['/srv/docs/a.pdf'],
        }),
      });
      const res = await service.status();
      expect(res.agent).toBe('ok');
      expect(Object.keys(res)).toEqual(['agent', 'status']);
      expect(Object.keys(res.status!).sort()).toEqual(
        ['failed', 'filesDone', 'filesTotal', 'lastRun', 'phase', 'roots'].sort(),
      );
      expect(res.status!.roots).toStrictEqual(ROOTS);
      expect(Object.keys(res.status!.lastRun!).sort()).toEqual(
        ['endedAt', 'error', 'filesFailed', 'id', 'startedAt', 'state'].sort(),
      );
      const text = JSON.stringify(res);
      for (const dropped of ['potential', 'pipeline', 'finance', 'a.pdf', 'index.log', '98765']) {
        expect(text).not.toContain(dropped);
      }
    });
  });

  describe('the agent out of reach', () => {
    it('answers unavailable when the connection is refused', async () => {
      fetchMock = jest.spyOn(globalThis, 'fetch').mockRejectedValue(new TypeError('fetch failed'));
      expect(await service.status()).toStrictEqual({ agent: 'unavailable', status: null });
    });

    it('answers unavailable when the agent does not answer in time', async () => {
      const fast = new IndexStatusService(new IndexStatusClient({ ...cfg, timeoutMs: 20 }));
      fetchMock = jest.spyOn(globalThis, 'fetch').mockImplementation(
        (_url, init) =>
          new Promise<Response>((_resolve, reject) => {
            const signal = (init as RequestInit).signal!;
            signal.addEventListener('abort', () => reject(signal.reason));
          }),
      );
      expect(await fast.status()).toStrictEqual({ agent: 'unavailable', status: null });
    });

    it('answers unavailable without a call when no index-status agent is enabled', async () => {
      fetchMock = jest.spyOn(globalThis, 'fetch').mockRejectedValue(new Error('no call'));
      const disabled = new IndexStatusService(new IndexStatusClient(null));
      expect(await disabled.status()).toStrictEqual({ agent: 'unavailable', status: null });
      expect(fetchMock).not.toHaveBeenCalled();
    });

    it('answers unavailable on HTTP 503', async () => {
      answer({ detail: 'starting' }, 503);
      expect(await service.status()).toStrictEqual({ agent: 'unavailable', status: null });
    });

    it('answers error on another HTTP error', async () => {
      answer({ detail: 'boom' }, 500);
      expect(await service.status()).toStrictEqual({ agent: 'error', status: null });
    });

    it('answers error on a body that is not JSON', async () => {
      fetchMock = jest
        .spyOn(globalThis, 'fetch')
        .mockResolvedValue(new Response('<html>not the agent</html>', { status: 200 }));
      expect(await service.status()).toStrictEqual({ agent: 'error', status: null });
    });
  });

  describe('a malformed answer', () => {
    const shapes: Array<[string, unknown]> = [
      ['a body that is a list', [agentStatus({ roots: ROOTS, run: null })]],
      ['no index block (an older agent)', { last_run: null, stats: {} }],
      ['an index block that is null', { index: null }],
      ['roots that are not a list', { index: { roots: { docs: '/srv/docs' }, run: null } }],
      ['a root without a path', { index: { roots: [{ key: 'docs' }], run: null } }],
      ['a root with a numeric key', { index: { roots: [{ key: 1, path: '/srv' }], run: null } }],
      ['a root with an empty path', { index: { roots: [{ key: 'docs', path: '' }], run: null } }],
      ['no run key', { index: { roots: ROOTS } }],
      ['a run that is a string', { index: { roots: ROOTS, run: 'running' } }],
      ['an unknown state', { index: { roots: ROOTS, run: run({ state: 'paused' }) } }],
      ['a missing state', { index: { roots: ROOTS, run: run({ state: undefined }) } }],
      ['an unknown phase', { index: { roots: ROOTS, run: run({ phase: 'ocr' }) } }],
      ['a missing phase', { index: { roots: ROOTS, run: run({ phase: undefined }) } }],
      ['a negative files_done', { index: { roots: ROOTS, run: run({ files_done: -1 }) } }],
      ['a fractional files_total', { index: { roots: ROOTS, run: run({ files_total: 1.5 }) } }],
      ['files_total as text', { index: { roots: ROOTS, run: run({ files_total: '800' }) } }],
      ['a negative files_failed', { index: { roots: ROOTS, run: run({ files_failed: -3 }) } }],
      ['no files_failed', { index: { roots: ROOTS, run: run({ files_failed: undefined }) } }],
      ['an id as text', { index: { roots: ROOTS, run: run({ id: '42' }) } }],
      ['a negative id', { index: { roots: ROOTS, run: run({ id: -1 }) } }],
      [
        'a started_at that is not ISO',
        { index: { roots: ROOTS, run: run({ started_at: 'today' }) } },
      ],
      [
        'a started_at with a space',
        { index: { roots: ROOTS, run: run({ started_at: '2026-12-07 10:00:00' }) } },
      ],
      [
        'an ended_at as a number',
        { index: { roots: ROOTS, run: run({ ended_at: 1_796_637_600 }) } },
      ],
      ['an error as an object', { index: { roots: ROOTS, run: run({ error: { msg: 'x' } }) } }],
    ];

    it.each(shapes)('answers error on %s', async (_label, body) => {
      answer(body);
      expect(await service.status()).toStrictEqual({ agent: 'error', status: null });
    });
  });

  describe('the run error', () => {
    const withError = async (error: string): Promise<string | null | undefined> => {
      answer(agentStatus({ roots: ROOTS, run: run({ state: 'failed', error }) }));
      const res = await service.status();
      expect(res.agent).toBe('ok');
      return res.status?.lastRun?.error;
    };

    it(`is cut to ${ERROR_MAX_CHARS} characters`, async () => {
      const error = await withError('x'.repeat(ERROR_MAX_CHARS + 100));
      expect(error).toBe('x'.repeat(ERROR_MAX_CHARS));
    });

    it('loses its control and bidi characters', async () => {
      const c = (code: number): string => String.fromCharCode(code);
      const raw =
        `Traceback:${c(10)}line 1${c(13)}${c(10)}${c(9)}disk full${c(0)}${c(27)}[31m` +
        `${c(0x202e)}fdp.exe${c(0x2066)}`;
      const error = await withError(raw);
      expect(error).toBe('Traceback: line 1 disk full [31m fdp.exe');
      for (const code of [0, 9, 10, 13, 27, 0x202e, 0x2066]) {
        expect(error).not.toContain(c(code));
      }
    });

    it('becomes null when nothing is left', async () => {
      expect(await withError(String.fromCharCode(10, 9, 13))).toBeNull();
    });

    it('does not split a character made of two code units', () => {
      const emoji = String.fromCodePoint(0x1f4c4);
      const cleaned = cleanError(`${'x'.repeat(ERROR_MAX_CHARS - 1)}${emoji}tail`);
      expect(Array.from(cleaned!)).toHaveLength(ERROR_MAX_CHARS);
      expect(cleaned!.endsWith(emoji)).toBe(true);
    });
  });

  describe('a root path', () => {
    it('shows a bidi override or control character as a visible replacement', () => {
      const c = (code: number): string => String.fromCharCode(code);
      const replacement = String.fromCharCode(0xfffd);
      expect(cleanRootText(`/srv/docs/a${c(0x202e)}gpj.exe`)).toBe(
        `/srv/docs/a${replacement}gpj.exe`,
      );
      expect(cleanRootText(`/srv/${c(10)}${c(13)}x`)).toBe(`/srv/${replacement}${replacement}x`);
      expect(cleanRootText('/srv/Gedeelde documenten/café')).toBe('/srv/Gedeelde documenten/café');
    });
  });

  describe('logging', () => {
    it('warns once when the agent goes away, and logs once when it is back', async () => {
      const warn = jest.spyOn(Logger.prototype, 'warn').mockImplementation(() => undefined);
      const log = jest.spyOn(Logger.prototype, 'log').mockImplementation(() => undefined);
      fetchMock = jest.spyOn(globalThis, 'fetch');

      fetchMock.mockResolvedValueOnce(jsonResponse(agentStatus({ roots: ROOTS, run: run() })));
      await service.status();
      expect(warn).not.toHaveBeenCalled();
      expect(log).not.toHaveBeenCalled();

      fetchMock.mockRejectedValue(new TypeError('fetch failed'));
      await service.status();
      await service.status();
      await service.status();
      expect(warn).toHaveBeenCalledTimes(1);

      fetchMock.mockImplementation(() =>
        Promise.resolve(jsonResponse(agentStatus({ roots: ROOTS, run: run() }))),
      );
      await service.status();
      await service.status();
      expect(log).toHaveBeenCalledTimes(1);
      expect(warn).toHaveBeenCalledTimes(1);
    });

    it('names the field of a malformed answer, never a path or the error text', async () => {
      const warn = jest.spyOn(Logger.prototype, 'warn').mockImplementation(() => undefined);
      answer(
        agentStatus({
          roots: [{ key: 'docs', path: '/srv/secret-folder' }],
          run: run({ state: 'exploded', error: 'cannot read /srv/secret-folder/a.pdf' }),
        }),
      );
      await service.status();
      await service.status();
      expect(warn).toHaveBeenCalledTimes(1);
      const message = String(warn.mock.calls[0]![0]);
      expect(message).toContain('index.run.state');
      expect(message).not.toContain('secret-folder');
      expect(message).not.toContain('exploded');
    });
  });
});
