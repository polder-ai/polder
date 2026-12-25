/**
 * Unit tests for RerankClient — happy path, non-2xx mapping and abort.
 */

import { RerankClient } from './rerank.client';
import type { RerankConfig } from '../config/configuration';

const cfg: RerankConfig = {
  enabled: true,
  endpoint: 'http://127.0.0.1:8004',
  timeoutMs: 1000,
  topKAfterRerank: 5,
  modelName: 'cross-encoder/mmarco-mMiniLMv2-L12-H384-v1',
  maxScoreGap: null,
  minSnippetScore: null,
  minSnippetsKept: 1,
};

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'content-type': 'application/json' },
  });
}

describe('RerankClient', () => {
  let fetchMock: jest.SpyInstance;
  afterEach(() => fetchMock?.mockRestore());

  it('POSTs the RerankRequest and returns the RerankResponse on 200', async () => {
    const client = new RerankClient(cfg);
    fetchMock = jest.spyOn(globalThis, 'fetch').mockResolvedValueOnce(
      jsonResponse({
        ranked: [
          { id: 'b', score: 0.9 },
          { id: 'a', score: 0.4 },
        ],
      }),
    );
    const res = await client.rerank(
      {
        query: 'q',
        documents: [
          { id: 'a', text: 'x' },
          { id: 'b', text: 'y' },
        ],
      },
      'req-99',
    );
    expect(res.ranked).toHaveLength(2);
    expect(res.ranked[0]).toEqual({ id: 'b', score: 0.9 });
    const call = fetchMock.mock.calls[0];
    expect(call[0]).toBe('http://127.0.0.1:8004/rerank');
    expect((call[1] as RequestInit).method).toBe('POST');
    const headers = (call[1] as RequestInit).headers as Record<string, string>;
    expect(headers['X-Request-ID']).toBe('req-99');
  });

  it('surfaces a non-2xx response as a thrown error', async () => {
    const client = new RerankClient(cfg);
    fetchMock = jest.spyOn(globalThis, 'fetch').mockResolvedValueOnce(jsonResponse({}, 503));
    await expect(client.rerank({ query: 'q', documents: [] })).rejects.toThrow(/HTTP 503/);
  });

  it('forwards the upstream abort signal so SSE-disconnect cancels the in-flight POST', async () => {
    const client = new RerankClient(cfg);
    let captured: AbortSignal | undefined;
    fetchMock = jest.spyOn(globalThis, 'fetch').mockImplementationOnce((_url, init) => {
      captured = (init as RequestInit).signal as AbortSignal;
      return new Promise(() => undefined); // never resolves
    });
    const ctrl = new AbortController();
    const pending = client.rerank({ query: 'q', documents: [] }, undefined, ctrl.signal);
    // Allow microtasks to run so fetch is invoked and the signal is captured.
    await new Promise((r) => setTimeout(r, 5));
    ctrl.abort();
    expect(captured?.aborted).toBe(true);
    pending.catch(() => undefined); // suppress unhandled-rejection in the test runner.
  });
});
