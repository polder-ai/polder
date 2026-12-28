/**
 * Unit tests for RerankService — covers enabled/disabled, fallback on
 * client error, top-K truncation and reordering against the input snippets,
 * and `topKAfterRerank` as RerankModule resolves it (with the
 * POLDER_RERANK_TOP_K_AFTER_RERANK override; #413).
 */

import { resolve } from 'node:path';

import { Logger } from '@nestjs/common';
import { ConfigModule } from '@nestjs/config';
import { Test } from '@nestjs/testing';
import type { Snippet } from '@polder-ai/shared-types';

import { sourcesCoverageNote } from '../ask/project-retrieval';
import { loadConfig } from '../config/configuration';
import { RerankModule } from './rerank.module';

import { RERANK_SCORE_KEY, RerankService } from './rerank.service';
import { RerankClient } from './rerank.client';
import type { RerankConfig } from '../config/configuration';

function snippet(id: string): Snippet {
  return {
    id,
    source: 'confluence',
    title: id,
    url: `http://x/${id}`,
    score: 1,
    text: `text-${id}`,
    metadata: {},
  };
}

const enabledCfg: RerankConfig = {
  enabled: true,
  endpoint: 'http://127.0.0.1:8004',
  timeoutMs: 1000,
  topKAfterRerank: 5,
  modelName: 'cross-encoder/mmarco-mMiniLMv2-L12-H384-v1',
  maxScoreGap: null,
  minSnippetScore: null,
  minSnippetsKept: 1,
};

const disabledCfg: RerankConfig = { ...enabledCfg, enabled: false };

describe('RerankService', () => {
  it('returns snippets unchanged when rerank is disabled (no HTTP call)', async () => {
    const client = { rerank: jest.fn() } as unknown as RerankClient;
    const svc = new RerankService(client, disabledCfg);
    const snippets = [snippet('a'), snippet('b')];
    const out = await svc.rerank('q', snippets);
    expect(out.snippets).toEqual(snippets);
    expect(out.applied).toBe(false);
    expect(out.fallbackReason).toBe('disabled');
    expect(client.rerank).not.toHaveBeenCalled();
  });

  it('returns snippets unchanged on empty input (skips HTTP)', async () => {
    const client = { rerank: jest.fn() } as unknown as RerankClient;
    const svc = new RerankService(client, enabledCfg);
    const out = await svc.rerank('q', []);
    expect(out.snippets).toEqual([]);
    expect(out.applied).toBe(false);
    expect(client.rerank).not.toHaveBeenCalled();
  });

  it('reorders snippets by score and forwards the request id', async () => {
    const rerank = jest.fn().mockResolvedValue({
      ranked: [
        { id: 'c', score: 0.9 },
        { id: 'a', score: 0.4 },
        { id: 'b', score: 0.1 },
      ],
    });
    const client = { rerank } as unknown as RerankClient;
    const svc = new RerankService(client, enabledCfg);
    const snippets = [snippet('a'), snippet('b'), snippet('c')];
    const out = await svc.rerank('q', snippets, { requestId: 'req-7' });
    expect(out.applied).toBe(true);
    expect(out.snippets.map((s) => s.id)).toEqual(['c', 'a', 'b']);
    const call = rerank.mock.calls[0];
    expect(call[1]).toBe('req-7');
    // Snippets are converted into {id, text} pairs for the wire payload.
    expect(call[0].documents).toEqual([
      { id: 'a', text: 'text-a' },
      { id: 'b', text: 'text-b' },
      { id: 'c', text: 'text-c' },
    ]);
  });

  it('adds the rerank score to the metadata of each reranked snippet', async () => {
    const rerank = jest.fn().mockResolvedValue({
      ranked: [
        { id: 'b', score: -1.25 },
        { id: 'a', score: 0.75 },
      ],
    });
    const client = { rerank } as unknown as RerankClient;
    const svc = new RerankService(client, enabledCfg);
    const a = { ...snippet('a'), metadata: { path: 'docs/a.md' } };
    const b = snippet('b');
    const out = await svc.rerank('q', [a, b]);
    expect(RERANK_SCORE_KEY).toBe('rerankScore');
    expect(out.snippets.map((s) => s.metadata)).toEqual([
      { rerankScore: -1.25 },
      { path: 'docs/a.md', rerankScore: 0.75 },
    ]);
    // Every other field is kept, and the input snippets are not mutated.
    expect(out.snippets[1]).toEqual({ ...a, metadata: { path: 'docs/a.md', rerankScore: 0.75 } });
    expect(a.metadata).toEqual({ path: 'docs/a.md' });
    expect(b.metadata).toEqual({});
  });

  it('leaves metadata untouched when rerank is disabled or fails', async () => {
    const snippets = [snippet('a'), snippet('b')];
    const disabled = new RerankService(
      { rerank: jest.fn() } as unknown as RerankClient,
      disabledCfg,
    );
    const failing = new RerankService(
      { rerank: jest.fn().mockRejectedValue(new Error('timeout')) } as unknown as RerankClient,
      enabledCfg,
    );
    for (const svc of [disabled, failing]) {
      const out = await svc.rerank('q', snippets);
      expect(out.applied).toBe(false);
      expect(out.snippets.every((s) => !(RERANK_SCORE_KEY in s.metadata))).toBe(true);
    }
  });

  it('falls back to the raw fan-out order when the rerank service throws', async () => {
    const rerank = jest.fn().mockRejectedValue(new Error('connection refused'));
    const client = { rerank } as unknown as RerankClient;
    const svc = new RerankService(client, enabledCfg);
    const snippets = [snippet('a'), snippet('b')];
    const out = await svc.rerank('q', snippets);
    expect(out.snippets).toEqual(snippets);
    expect(out.applied).toBe(false);
    expect(out.fallbackReason).toMatch(/connection refused/);
  });

  it('keeps upstream text out of fallbackReason (#397)', async () => {
    const parse = new SyntaxError('Unexpected token < in JSON at position 0: <html>secret page');
    const long = new Error(`upstream said ${'x'.repeat(500)}`);
    for (const [err, expected] of [
      [parse, 'SyntaxError'],
      [long, `Error: upstream said ${'x'.repeat(186)}…`],
    ] as const) {
      const client = { rerank: jest.fn().mockRejectedValue(err) } as unknown as RerankClient;
      const out = await new RerankService(client, enabledCfg).rerank('q', [snippet('a')]);
      expect(out.fallbackReason).toBe(expected);
    }
  });

  it('drops unknown ids returned by the reranker (defensive)', async () => {
    const rerank = jest.fn().mockResolvedValue({
      ranked: [
        { id: 'a', score: 0.5 },
        { id: 'unknown-99', score: 0.4 },
      ],
    });
    const client = { rerank } as unknown as RerankClient;
    const svc = new RerankService(client, enabledCfg);
    const snippets = [snippet('a'), snippet('b')];
    const out = await svc.rerank('q', snippets);
    expect(out.applied).toBe(true);
    expect(out.snippets.map((s) => s.id)).toEqual(['a']);
  });

  describe('repeated snippets (#531)', () => {
    const on: RerankConfig = { ...enabledCfg, topKAfterRerank: 2, dropRepeatedSnippets: true };
    const copy = (id: string, of: string): Snippet => ({
      ...snippet(id),
      title: `${of}.pdf`,
      text: `text-${of}`,
    });
    /** b repeats a; c is the next best. */
    const input = (): Snippet[] => [snippet('c'), copy('b', 'a'), snippet('a')];
    const ranking = [
      { id: 'a', score: 7 },
      { id: 'b', score: 6 },
      { id: 'c', score: 5 },
    ];
    /** A reranker that cuts to `topK`, else to its own default of 2. */
    const reranker = () =>
      jest.fn((req: { topK?: number }) =>
        Promise.resolve({ ranked: ranking.slice(0, req.topK ?? 2) }),
      );
    const service = (rerank: jest.Mock, cfg = on): RerankService =>
      new RerankService({ rerank } as unknown as RerankClient, cfg);

    it('ranks every snippet, so the next best one takes the place of a repeat', async () => {
      const rerank = reranker();
      const log = jest.spyOn(Logger.prototype, 'log').mockImplementation(() => undefined);
      try {
        const out = await service(rerank).rerank('secret question', input());
        expect(rerank.mock.calls[0][0].topK).toBe(3);
        expect(out.snippets.map((s) => s.id)).toEqual(['a', 'c']);
        expect(log.mock.calls.map((c) => String(c[0]))).toEqual([
          'rerank dropped 1 repeated snippets of 3',
        ]);
      } finally {
        log.mockRestore();
      }
    });

    it('cuts to topKAfterRerank and applies the score cut after the repeats', async () => {
      const three = { ...on, topKAfterRerank: 3, maxScoreGap: 1.5 };
      const out = await service(reranker(), three).rerank('q', input());
      expect(out.snippets.map((s) => s.id)).toEqual(['a']);
      const one = await service(reranker(), { ...on, topKAfterRerank: 1 }).rerank('q', input());
      expect(one.snippets.map((s) => s.id)).toEqual(['a']);
    });

    it('only drops the repeats when the caller passes its own topK', async () => {
      const rerank = reranker();
      const out = await service(rerank, { ...on, topKAfterRerank: 1 }).rerank('q', input(), {
        topK: 3,
      });
      expect(rerank.mock.calls[0][0].topK).toBe(3);
      expect(out.snippets.map((s) => s.id)).toEqual(['a', 'c']);
    });

    it('changes nothing while it is off', async () => {
      const rerank = reranker();
      const out = await service(rerank, { ...on, dropRepeatedSnippets: false }).rerank(
        'q',
        input(),
      );
      expect(rerank.mock.calls[0][0].topK).toBeUndefined();
      expect(out.snippets.map((s) => s.id)).toEqual(['a', 'b']);
    });

    it('drops nothing when rerank falls back', async () => {
      const failing = jest.fn().mockRejectedValue(new Error('connection refused'));
      const snippets = input();
      const out = await service(failing).rerank('q', snippets);
      expect(out.snippets).toBe(snippets);
    });

    it('does not report the document of a dropped repeat as left out', async () => {
      const found = input();
      const out = await service(reranker()).rerank('q', found);
      expect(sourcesCoverageNote(undefined, found, out.snippets, 'en')).toBeUndefined();
      // Not covered when the model did not read the copy that stayed (fusion's budget, #381).
      expect(sourcesCoverageNote(undefined, found, out.snippets.slice(1), 'en')).toBeDefined();
    });
  });

  describe('score cut after rerank (#449)', () => {
    const ranked = {
      ranked: [
        { id: 'c', score: 7.5 },
        { id: 'a', score: 4 },
        { id: 'b', score: -2 },
      ],
    };

    it('drops the snippets far below the best and logs only counts and scores', async () => {
      const client = { rerank: jest.fn().mockResolvedValue(ranked) } as unknown as RerankClient;
      const svc = new RerankService(client, { ...enabledCfg, maxScoreGap: 5 });
      const log = jest.spyOn(Logger.prototype, 'log').mockImplementation(() => undefined);
      try {
        const out = await svc.rerank('secret question', [snippet('a'), snippet('b'), snippet('c')]);
        expect(out.applied).toBe(true);
        expect(out.snippets.map((s) => s.id)).toEqual(['c', 'a']);
        const lines = log.mock.calls.map((c) => String(c[0]));
        expect(lines).toEqual(['rerank score cut dropped 1 of 3 snippets (best 7.5, dropped -2)']);
        expect(lines.join('\n')).not.toMatch(/secret question|text-/);
      } finally {
        log.mockRestore();
      }
    });

    it('keeps the ranking as it came while the cut is off', async () => {
      const client = { rerank: jest.fn().mockResolvedValue(ranked) } as unknown as RerankClient;
      const out = await new RerankService(client, enabledCfg).rerank('q', [
        snippet('a'),
        snippet('b'),
        snippet('c'),
      ]);
      expect(out.snippets.map((s) => s.id)).toEqual(['c', 'a', 'b']);
    });

    it('cuts nothing when rerank falls back', async () => {
      const client = {
        rerank: jest.fn().mockRejectedValue(new Error('connection refused')),
      } as unknown as RerankClient;
      const svc = new RerankService(client, { ...enabledCfg, maxScoreGap: 0, minSnippetScore: 99 });
      const snippets = [snippet('a'), snippet('b')];
      const out = await svc.rerank('q', snippets);
      expect(out.applied).toBe(false);
      expect(out.snippets).toEqual(snippets);
    });
  });

  it('falls back to raw fan-out when the reranker returns zero matching ids', async () => {
    const rerank = jest.fn().mockResolvedValue({ ranked: [{ id: 'mystery', score: 1 }] });
    const client = { rerank } as unknown as RerankClient;
    const svc = new RerankService(client, enabledCfg);
    const snippets = [snippet('a'), snippet('b')];
    const out = await svc.rerank('q', snippets);
    expect(out.applied).toBe(false);
    expect(out.fallbackReason).toBe('empty-ranking');
    expect(out.snippets).toEqual(snippets);
  });
});

describe('RerankService.topKAfterRerank (#413)', () => {
  /** The service as RerankModule builds it from the platform config loaded with `env`. */
  async function fromModule(overrides: NodeJS.ProcessEnv): Promise<RerankService> {
    const cwd = resolve(__dirname, '..', '..');
    // The example file, never a local polder.yaml (topKAfterRerank 5 there).
    const env = { POLDER_CONFIG: resolve(cwd, '..', '..', 'polder.example.yaml'), ...overrides };
    const moduleRef = await Test.createTestingModule({
      imports: [
        ConfigModule.forRoot({
          isGlobal: true,
          ignoreEnvFile: true,
          load: [() => loadConfig({ env, cwd, warn: () => undefined })],
        }),
        RerankModule,
      ],
    }).compile();
    return moduleRef.get(RerankService);
  }

  it('is the configured rerank.topKAfterRerank', () => {
    const client = { rerank: jest.fn() } as unknown as RerankClient;
    expect(new RerankService(client, { ...enabledCfg, topKAfterRerank: 7 }).topKAfterRerank).toBe(
      7,
    );
  });

  it('follows the POLDER_RERANK_TOP_K_AFTER_RERANK override, like the rerank service', async () => {
    const plain = await fromModule({});
    const overridden = await fromModule({ POLDER_RERANK_TOP_K_AFTER_RERANK: '3' });
    expect(plain.topKAfterRerank).toBe(5);
    expect(overridden.topKAfterRerank).toBe(3);
  });
});
