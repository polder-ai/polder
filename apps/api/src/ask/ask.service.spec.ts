/**
 * Unit tests for AskService — orchestration over a mocked GatewayService
 * and FusionService. Verifies the 0-snippet early return and the happy
 * path with full meta assembly.
 */

import type { Snippet } from '@polder-ai/shared-types';

import {
  FusionBusyError,
  FusionFailedError,
  FusionUnavailableError,
} from '../fusion/fusion.client';

import { AskService } from './ask.service';
import { GatewayService } from '../gateway/gateway.service';
import type { FollowupRewriteService } from '../fusion/followup-rewrite.service';
import { FusionService } from '../fusion/fusion.service';
import { RerankService } from '../rerank/rerank.service';
import { ThreadsService } from '../threads/threads.service';

// By default, the test reranker is a pass-through that returns
// the input snippets unchanged. Individual tests can spy on `rerank` when
// they need to assert reordering or error fallback.
const passthroughRerank = {
  rerank: jest.fn().mockImplementation(async (_q: string, snippets) => ({
    snippets,
    applied: false,
    latencyMs: null,
    fallbackReason: 'disabled',
  })),
} as unknown as RerankService;

const noopThreads = {
  getOwned: jest.fn(),
  buildThreadSummary: jest.fn().mockResolvedValue(undefined),
  create: jest.fn(),
  persistMessage: jest.fn().mockResolvedValue({ id: 'm-1' }),
  deriveTitle: jest.fn().mockReturnValue('t'),
  dropFailedTurn: jest.fn().mockResolvedValue(false),
} as unknown as ThreadsService;

function snippet(id: string): Snippet {
  return { id, source: 'confluence', title: id, url: 'http://x', score: 1, text: id, metadata: {} };
}

describe('AskService', () => {
  it('returns the no_results fallback answer when the gateway yields zero snippets', async () => {
    const gateway = {
      fanOut: jest
        .fn()
        .mockResolvedValue({ snippets: [], latencies: { confluence: 12 }, errors: {} }),
    } as unknown as GatewayService;
    const fusion = { synthesize: jest.fn() } as unknown as FusionService;
    const svc = new AskService(gateway, fusion, passthroughRerank, noopThreads);

    const res = await svc.ask({ question: 'q' }, 'req-1');
    expect(res.answer).toBe('No information found in the sources.');
    expect(res.answerCode).toBe('no_results');
    expect(res.citations).toEqual([]);
    expect(res.snippets).toEqual([]);
    expect(res.meta.requestId).toBe('req-1');
    expect(res.meta.fusionLatencyMs).toBe(0);
    expect(fusion.synthesize).not.toHaveBeenCalled();
    // The gateway's own answer is never uncited (issue #26).
    expect(res.uncited).toBeUndefined();
  });

  it('writes the no_results answer in the configured language, answerCode unchanged', async () => {
    const gateway = {
      fanOut: jest.fn().mockResolvedValue({ snippets: [], latencies: {}, errors: {} }),
    } as unknown as GatewayService;
    const fusion = { synthesize: jest.fn() } as unknown as FusionService;
    const persistMessage = jest.fn().mockResolvedValue({ id: 'm-1' });
    const threads = {
      ...noopThreads,
      create: jest.fn().mockResolvedValue({ id: 't-1' }),
      persistMessage,
    } as unknown as ThreadsService;
    const svc = new AskService(gateway, fusion, passthroughRerank, threads, 'nl');

    const res = await svc.ask({ question: 'q' }, 'req-nl', { userId: 'u-1' });
    expect(res.answer).toBe('Geen informatie gevonden in de bronnen.');
    expect(res.answerCode).toBe('no_results');
    // The thread stores the same text, so later turns read it back in the same language.
    expect(persistMessage).toHaveBeenLastCalledWith({
      threadId: 't-1',
      role: 'assistant',
      content: 'Geen informatie gevonden in de bronnen.',
    });
  });

  describe('identity questions', () => {
    function setup(language: 'en' | 'nl' = 'en') {
      const gateway = { fanOut: jest.fn() } as unknown as GatewayService;
      const fusion = { synthesize: jest.fn() } as unknown as FusionService;
      const rerank = { rerank: jest.fn() } as unknown as RerankService;
      const persistMessage = jest.fn().mockResolvedValue({ id: 'm-1' });
      const threads = {
        ...noopThreads,
        create: jest.fn().mockResolvedValue({ id: 't-1' }),
        persistMessage,
      } as unknown as ThreadsService;
      const svc = new AskService(gateway, fusion, rerank, threads, language, {
        name: 'Fien',
        gender: 'neutral',
      });
      return { svc, gateway, fusion, rerank, persistMessage };
    }

    it('reads the name and the language per request (runtime settings)', async () => {
      let language: 'en' | 'nl' = 'en';
      let name = 'Fien';
      const svc = new AskService(
        { fanOut: jest.fn() } as unknown as GatewayService,
        { synthesize: jest.fn() } as unknown as FusionService,
        { rerank: jest.fn() } as unknown as RerankService,
        noopThreads,
        () => language,
        () => ({ name, gender: 'neutral' }),
      );
      expect((await svc.ask({ question: 'What is your name?' }, 'r1')).answer).toMatch(
        /^My name is Fien\./,
      );
      language = 'nl';
      name = 'Bram';
      expect((await svc.ask({ question: 'What is your name?' }, 'r2')).answer).toMatch(
        /^Ik heet Bram\./,
      );
    });

    it('answers with the configured name, without retrieval, rerank or fusion', async () => {
      const { svc, gateway, fusion, rerank } = setup();

      const res = await svc.ask({ question: 'What is your name?' }, 'req-id');
      expect(res.answer).toBe(
        'My name is Fien. I answer questions from your documents and cite the source.',
      );
      expect(res.answerCode).toBe('identity');
      expect(res.citations).toEqual([]);
      expect(res.snippets).toEqual([]);
      expect(res.uncited).toBeUndefined();
      expect(res.meta).toMatchObject({
        requestId: 'req-id',
        agentLatencies: {},
        fusionLatencyMs: 0,
      });
      expect(gateway.fanOut).not.toHaveBeenCalled();
      expect(rerank.rerank).not.toHaveBeenCalled();
      expect(fusion.synthesize).not.toHaveBeenCalled();
    });

    it('writes the answer in the configured language and persists it on the thread', async () => {
      const { svc, persistMessage } = setup('nl');

      const res = await svc.ask({ question: 'Hoe heet je?' }, 'req-nl', { userId: 'u-1' });
      const text = 'Ik heet Fien. Ik beantwoord vragen uit je documenten en noem de bron.';
      expect(res.answer).toBe(text);
      expect(res.answerCode).toBe('identity');
      expect(persistMessage).toHaveBeenNthCalledWith(1, {
        threadId: 't-1',
        role: 'user',
        content: 'Hoe heet je?',
      });
      expect(persistMessage).toHaveBeenLastCalledWith({
        threadId: 't-1',
        role: 'assistant',
        content: text,
      });
    });

    it('defaults to Berta when no assistant config is injected', async () => {
      const gateway = { fanOut: jest.fn() } as unknown as GatewayService;
      const fusion = { synthesize: jest.fn() } as unknown as FusionService;
      const svc = new AskService(gateway, fusion, passthroughRerank, noopThreads);

      const res = await svc.ask({ question: 'who are you' }, 'req-d');
      expect(res.answer).toMatch(/^My name is Berta\. /);
    });

    it('sends a near-miss to retrieval as usual', async () => {
      const { svc, gateway } = setup();
      (gateway.fanOut as jest.Mock).mockResolvedValue({ snippets: [], latencies: {}, errors: {} });

      const res = await svc.ask({ question: 'What is the name of the policy?' }, 'req-n');
      expect(gateway.fanOut).toHaveBeenCalledTimes(1);
      expect(res.answerCode).toBe('no_results');
    });
  });

  it('happy path: calls fusion and assembles full meta with agent latencies', async () => {
    const snippets = [snippet('conf-1'), snippet('jira-1')];
    const gateway = {
      fanOut: jest.fn().mockResolvedValue({
        snippets,
        latencies: { confluence: 10, jira: 20, filesystem: null },
        errors: { filesystem: 'connection refused' },
      }),
    } as unknown as GatewayService;
    const fusion = {
      synthesize: jest.fn().mockResolvedValue({
        response: { answer: 'final', citations: [{ snippetId: 'conf-1', positions: [3] }] },
        fusionLatencyMs: 250,
      }),
    } as unknown as FusionService;
    const svc = new AskService(gateway, fusion, passthroughRerank, noopThreads);

    const res = await svc.ask({ question: 'q' }, 'req-2');
    expect(res.answer).toBe('final');
    expect(res.answerCode).toBeUndefined();
    expect(res.uncited).toBeUndefined();
    expect(res.citations).toHaveLength(1);
    expect(res.snippets).toHaveLength(2);
    expect(res.meta.fusionLatencyMs).toBe(250);
    expect(res.meta.agentLatencies['filesystem']).toBeNull();
    expect(res.meta.agentErrors?.['filesystem']).toMatch(/connection refused/);
    expect(fusion.synthesize).toHaveBeenCalledWith(
      'q',
      snippets,
      'req-2',
      undefined,
      false,
      undefined,
    );
  });

  describe('uncited answers (issue #26)', () => {
    function setup(response: Record<string, unknown>) {
      const gateway = {
        fanOut: jest
          .fn()
          .mockResolvedValue({ snippets: [snippet('conf-1')], latencies: {}, errors: {} }),
      } as unknown as GatewayService;
      const fusion = {
        synthesize: jest.fn().mockResolvedValue({ response, fusionLatencyMs: 5 }),
      } as unknown as FusionService;
      const persistMessage = jest.fn().mockResolvedValue({ id: 'm-1' });
      const threads = {
        ...noopThreads,
        create: jest.fn().mockResolvedValue({ id: 't-1' }),
        persistMessage,
      } as unknown as ThreadsService;
      return { svc: new AskService(gateway, fusion, passthroughRerank, threads), persistMessage };
    }

    it('passes uncited: true through and persists it with the assistant message', async () => {
      const { svc, persistMessage } = setup({ answer: 'unsourced', citations: [], uncited: true });

      const res = await svc.ask({ question: 'q' }, 'req-u', { userId: 'u-1' });
      expect(res.uncited).toBe(true);
      expect(res.answerCode).toBeUndefined();
      expect(persistMessage).toHaveBeenLastCalledWith(
        expect.objectContaining({ role: 'assistant', content: 'unsourced', uncited: true }),
      );
    });

    it.each([
      [
        'false',
        { answer: 'a', citations: [{ snippetId: 'conf-1', positions: [0] }], uncited: false },
      ],
      ['absent (older fusion)', { answer: 'a', citations: [] }],
    ])('leaves uncited out when fusion sends it %s', async (_label, response) => {
      const { svc, persistMessage } = setup(response);

      const res = await svc.ask({ question: 'q' }, 'req-c', { userId: 'u-1' });
      expect(res.uncited).toBeUndefined();
      expect(persistMessage).toHaveBeenLastCalledWith(
        expect.objectContaining({ role: 'assistant', uncited: false }),
      );
    });
  });

  describe('a missing source (#537)', () => {
    const NOTE =
      '\n\nNo response from Jira; this answer may be incomplete, and a count or total may be too low.';

    async function ask(snippets: Snippet[], response: Record<string, unknown>) {
      const gateway = {
        fanOut: jest.fn().mockResolvedValue({
          snippets,
          latencies: { jira: null },
          errors: { jira: 'jira is unreachable' },
          missing: [{ id: 'jira', displayName: 'Jira issues' }],
        }),
      } as unknown as GatewayService;
      const fusion = {
        synthesize: jest.fn().mockResolvedValue({ response, fusionLatencyMs: 5 }),
      } as unknown as FusionService;
      const persistMessage = jest.fn().mockResolvedValue({ id: 'm-1' });
      const threads = {
        ...noopThreads,
        create: jest.fn().mockResolvedValue({ id: 't-1' }),
        persistMessage,
      } as unknown as ThreadsService;
      const svc = new AskService(gateway, fusion, passthroughRerank, threads);
      const res = await svc.ask({ question: 'q' }, 'req-m', { userId: 'u-1' });
      return { res, stored: persistMessage.mock.calls.at(-1)?.[0] as { content: string } };
    }

    it.each([
      ['an answer', { answer: 'Five.', citations: [] }, 'Five.'],
      [
        'an answer that declines',
        { answer: 'Unknown.', citations: [], declined: true },
        'Unknown.',
      ],
    ])('is named under %s, in the response and in the thread', async (_label, response, text) => {
      const { res, stored } = await ask([snippet('conf-1')], response);
      expect(res.answer).toBe(text + NOTE);
      expect(res.missingSources).toEqual(['jira']);
      expect(stored.content).toBe(res.answer);
    });

    it('is named when nothing was found', async () => {
      const { res, stored } = await ask([], {});
      expect(res.answerCode).toBe('no_results');
      expect(res.answer).toBe(`No information found in the sources.${NOTE}`);
      expect(res.missingSources).toEqual(['jira']);
      expect(stored.content).toBe(res.answer);
    });
  });

  it('forwards the rerankered snippets (and order) to fusion', async () => {
    const original = [snippet('conf-1'), snippet('jira-1'), snippet('fs-1')];
    const reordered = [snippet('jira-1'), snippet('conf-1'), snippet('fs-1')];
    const gateway = {
      fanOut: jest.fn().mockResolvedValue({
        snippets: original,
        latencies: { confluence: 1, jira: 2, filesystem: 3 },
        errors: {},
      }),
    } as unknown as GatewayService;
    const synth = jest.fn().mockResolvedValue({
      response: { answer: 'a', citations: [] },
      fusionLatencyMs: 10,
    });
    const fusion = { synthesize: synth } as unknown as FusionService;
    const reranker = {
      rerank: jest.fn().mockResolvedValue({
        snippets: reordered,
        applied: true,
        latencyMs: 8,
      }),
    } as unknown as RerankService;
    const svc = new AskService(gateway, fusion, reranker, noopThreads);
    const res = await svc.ask({ question: 'q' }, 'req-rr');
    // Fusion received the reordered snippets in the rerankered order.
    expect(synth).toHaveBeenCalledWith('q', reordered, 'req-rr', undefined, false, undefined);
    // Response snippets reflect the post-rerank ordering, not the raw fan-out one.
    expect(res.snippets.map((s) => s.id)).toEqual(['jira-1', 'conf-1', 'fs-1']);
  });

  it('forwards sources/topK to the gateway', async () => {
    const gateway = {
      fanOut: jest.fn().mockResolvedValue({ snippets: [], latencies: {}, errors: {} }),
    } as unknown as GatewayService;
    const fusion = { synthesize: jest.fn() } as unknown as FusionService;
    const svc = new AskService(gateway, fusion, passthroughRerank, noopThreads);

    await svc.ask({ question: 'q', topK: 9, sources: ['jira'] }, 'req-3');
    expect(gateway.fanOut).toHaveBeenCalledWith(
      'q',
      expect.objectContaining({
        sources: ['jira'],
        topK: 9,
        requestId: 'req-3',
      }),
    );
  });

  it('says under All sources when rerank left out documents that were found (#418)', async () => {
    const found = ['conf-1', 'conf-2', 'conf-3'].map((id) => ({
      ...snippet(id),
      url: `https://wiki.example.test/${id}`,
    }));
    const gateway = {
      fanOut: jest.fn().mockResolvedValue({ snippets: found, latencies: {}, errors: {} }),
    } as unknown as GatewayService;
    const rerank = {
      rerank: jest
        .fn()
        .mockResolvedValue({ snippets: found.slice(0, 1), applied: true, latencyMs: 1 }),
    } as unknown as RerankService;
    const fusion = {
      synthesize: jest.fn().mockResolvedValue({
        response: { answer: 'Een antwoord [conf-1].', citations: [] },
        fusionLatencyMs: 1,
      }),
    } as unknown as FusionService;
    const svc = new AskService(gateway, fusion, rerank, noopThreads, 'nl');

    const res = await svc.ask({ question: 'Hoeveel?' }, 'req-418');
    expect(res.answer).toBe(
      'Een antwoord [conf-1].\n\nDit antwoord gebruikt het best passende document; er zijn meer documenten gevonden.',
    );
  });

  it.each([
    ['declined', true, ''],
    [
      'no flag (older fusion)',
      undefined,
      '\n\nDit antwoord gebruikt het best passende document; er zijn meer documenten gevonden.',
    ],
  ])('adds the note to a decline only without the flag: %s (#519)', async (_label, flag, note) => {
    const found = ['conf-1', 'conf-2'].map((id) => ({
      ...snippet(id),
      url: `https://wiki.example.test/${id}`,
    }));
    const gateway = {
      fanOut: jest.fn().mockResolvedValue({ snippets: found, latencies: {}, errors: {} }),
    } as unknown as GatewayService;
    const rerank = {
      rerank: jest
        .fn()
        .mockResolvedValue({ snippets: found.slice(0, 1), applied: true, latencyMs: 1 }),
    } as unknown as RerankService;
    const answer = 'De bronnen bevatten geen informatie over het budget.';
    const fusion = {
      synthesize: jest.fn().mockResolvedValue({
        response: { answer, citations: [], uncited: false, declined: flag },
        fusionLatencyMs: 1,
      }),
    } as unknown as FusionService;
    const svc = new AskService(gateway, fusion, rerank, noopThreads, 'nl');

    const res = await svc.ask({ question: 'Wat is het budget?' }, 'req-519');
    expect(res.answer).toBe(`${answer}${note}`);
    expect(res.declined).toBe(flag);
  });

  it('asks the thread summary without the history of a repeated question (#420)', async () => {
    const buildThreadSummary = jest.fn().mockResolvedValue(undefined);
    const threads = {
      ...noopThreads,
      getOwned: jest.fn().mockResolvedValue({ id: 't-1' }),
      buildThreadSummary,
    } as unknown as ThreadsService;
    const gateway = {
      fanOut: jest.fn().mockResolvedValue({ snippets: [], latencies: {}, errors: {} }),
    } as unknown as GatewayService;
    const svc = new AskService(
      gateway,
      { synthesize: jest.fn() } as unknown as FusionService,
      passthroughRerank,
      threads,
    );

    await svc.ask({ question: 'What is the notice period?', threadId: 't-1' }, 'r', {
      userId: 'u-1',
    });
    expect(buildThreadSummary).toHaveBeenCalledWith('t-1', 'What is the notice period?');
  });
});

describe('AskService follow-up rewriting (#433)', () => {
  const QUESTION = 'and who signed it?';
  const STANDALONE = 'who signed the support contract';

  function setup(opts: { rewrite?: FollowupRewriteService; threadId?: string } = {}) {
    const gateway = {
      fanOut: jest.fn().mockResolvedValue({
        snippets: [snippet('conf-1')],
        latencies: { confluence: 1 },
        errors: {},
      }),
    } as unknown as GatewayService;
    const fusion = {
      synthesize: jest.fn().mockResolvedValue({
        response: { answer: 'Signed by [conf-1].', citations: [] },
        fusionLatencyMs: 1,
      }),
    } as unknown as FusionService;
    const rerank = {
      rerank: jest.fn().mockImplementation(async (_q: string, snippets: Snippet[]) => ({
        snippets,
        applied: false,
        latencyMs: null,
      })),
    } as unknown as RerankService;
    const followupTurns = jest
      .fn()
      .mockResolvedValue([{ question: 'What does the contract cover?', answer: 'Support.' }]);
    const threads = {
      ...noopThreads,
      getOwned: jest.fn().mockResolvedValue({ id: 't-1' }),
      create: jest.fn().mockResolvedValue({ id: 't-new' }),
      buildThreadSummary: jest.fn().mockResolvedValue('Question: ...\nAnswer: Support.'),
      followupTurns,
    } as unknown as ThreadsService;
    const svc = new AskService(
      gateway,
      fusion,
      rerank,
      threads,
      undefined,
      undefined,
      undefined,
      opts.rewrite,
    );
    return { svc, gateway, fusion, rerank, followupTurns };
  }

  function rewriter(enabled: boolean, result = STANDALONE) {
    return {
      enabled,
      searchQuery: jest.fn().mockResolvedValue(result),
    } as unknown as FollowupRewriteService & { searchQuery: jest.Mock };
  }

  it('searches and reranks with the standalone query; fusion gets the question', async () => {
    const rewrite = rewriter(true);
    const { svc, gateway, fusion, rerank, followupTurns } = setup({ rewrite });

    await svc.ask({ question: QUESTION, threadId: 't-1' }, 'req-r', { userId: 'u-1' });

    expect(followupTurns).toHaveBeenCalledWith('t-1', 2);
    expect(rewrite.searchQuery).toHaveBeenCalledWith(
      QUESTION,
      [{ question: 'What does the contract cover?', answer: 'Support.' }],
      { requestId: 'req-r' },
    );
    expect((gateway.fanOut as jest.Mock).mock.calls[0][0]).toBe(STANDALONE);
    expect((rerank.rerank as jest.Mock).mock.calls[0][0]).toBe(STANDALONE);
    expect((fusion.synthesize as jest.Mock).mock.calls[0][0]).toBe(QUESTION);
  });

  it('searches as typed when the switch is off', async () => {
    const rewrite = rewriter(false);
    const { svc, gateway, followupTurns } = setup({ rewrite });

    await svc.ask({ question: QUESTION, threadId: 't-1' }, 'req-o', { userId: 'u-1' });

    expect(followupTurns).not.toHaveBeenCalled();
    expect(rewrite.searchQuery).not.toHaveBeenCalled();
    expect((gateway.fanOut as jest.Mock).mock.calls[0][0]).toBe(QUESTION);
  });

  it('loads no earlier turns for an identity question in a thread', async () => {
    const rewrite = rewriter(true);
    const { svc, gateway, followupTurns } = setup({ rewrite });

    const res = await svc.ask({ question: 'What is your name?', threadId: 't-1' }, 'req-i', {
      userId: 'u-1',
    });

    expect(res.answerCode).toBe('identity');
    expect(followupTurns).not.toHaveBeenCalled();
    expect(rewrite.searchQuery).not.toHaveBeenCalled();
    expect(gateway.fanOut as jest.Mock).not.toHaveBeenCalled();
  });

  it('searches a first question as typed: no earlier turns', async () => {
    const rewrite = rewriter(true);
    const { svc, gateway, followupTurns } = setup({ rewrite });

    await svc.ask({ question: QUESTION }, 'req-f', { userId: 'u-1' });

    expect(followupTurns).not.toHaveBeenCalled();
    expect(rewrite.searchQuery).not.toHaveBeenCalled();
    expect((gateway.fanOut as jest.Mock).mock.calls[0][0]).toBe(QUESTION);
  });
});

describe('AskService failed answers (#458)', () => {
  function setup(opts: { fanOut?: jest.Mock; synthesize?: jest.Mock } = {}) {
    const persistMessage = jest.fn().mockResolvedValue({ id: 'm-1' });
    const dropFailedTurn = jest.fn().mockResolvedValue(true);
    const threads = {
      ...noopThreads,
      getOwned: jest.fn().mockResolvedValue({ id: 't-1' }),
      create: jest.fn().mockResolvedValue({ id: 't-new' }),
      persistMessage,
      dropFailedTurn,
    } as unknown as ThreadsService;
    const gateway = {
      fanOut:
        opts.fanOut ??
        jest.fn().mockResolvedValue({ snippets: [snippet('conf-1')], latencies: {}, errors: {} }),
    } as unknown as GatewayService;
    const fusion = {
      synthesize: opts.synthesize ?? jest.fn(),
    } as unknown as FusionService;
    const svc = new AskService(gateway, fusion, passthroughRerank, threads);
    return { svc, persistMessage, dropFailedTurn };
  }

  it.each([
    [new FusionUnavailableError('down'), 'fusion_unavailable'],
    [new FusionBusyError(45), 'fusion_busy'],
    [new FusionFailedError('too long', 'context_overflow'), 'fusion_context_overflow'],
    [new FusionFailedError('model failed', 'inference_failed'), 'fusion_error'],
    [new Error('boom'), 'stream_failed'],
  ])('stores %s as an error row with the stream code and rethrows', async (err, code) => {
    const { svc, persistMessage } = setup({ synthesize: jest.fn().mockRejectedValue(err) });
    await expect(svc.ask({ question: 'q', threadId: 't-1' }, 'r', { userId: 'u-1' })).rejects.toBe(
      err,
    );
    expect(persistMessage).toHaveBeenNthCalledWith(1, {
      threadId: 't-1',
      role: 'user',
      content: 'q',
    });
    expect(persistMessage).toHaveBeenLastCalledWith({
      threadId: 't-1',
      role: 'error',
      content: code,
    });
    expect(persistMessage).toHaveBeenCalledTimes(2);
  });

  it('records a failed fan-out in the thread it created', async () => {
    const { svc, persistMessage } = setup({
      fanOut: jest.fn().mockRejectedValue(new Error('gateway down')),
    });
    await expect(svc.ask({ question: 'q' }, 'r', { userId: 'u-1' })).rejects.toThrow(
      'gateway down',
    );
    expect(persistMessage).toHaveBeenLastCalledWith({
      threadId: 't-new',
      role: 'error',
      content: 'stream_failed',
    });
  });

  it('still throws the original error when the failure cannot be stored', async () => {
    const err = new FusionUnavailableError('down');
    const { svc, persistMessage } = setup({ synthesize: jest.fn().mockRejectedValue(err) });
    persistMessage.mockResolvedValueOnce({ id: 'm-user' }).mockRejectedValueOnce(new Error('db'));
    await expect(svc.ask({ question: 'q', threadId: 't-1' }, 'r', { userId: 'u-1' })).rejects.toBe(
      err,
    );
  });

  it('stores nothing without a user (no thread)', async () => {
    const { svc, persistMessage } = setup({
      synthesize: jest.fn().mockRejectedValue(new Error('boom')),
    });
    await expect(svc.ask({ question: 'q' }, 'r')).rejects.toThrow('boom');
    expect(persistMessage).not.toHaveBeenCalled();
  });

  it('does not store a failure for a thread the user does not own', async () => {
    const { svc, persistMessage } = setup();
    const getOwned = (svc as unknown as { threads: { getOwned: jest.Mock } }).threads.getOwned;
    getOwned.mockRejectedValue(new Error('not found'));
    await expect(
      svc.ask({ question: 'q', threadId: 't-9' }, 'r', { userId: 'u-1' }),
    ).rejects.toThrow();
    expect(persistMessage).not.toHaveBeenCalled();
  });

  it('replaces the failed turn of the same question before storing the retry', async () => {
    const { svc, persistMessage, dropFailedTurn } = setup({
      fanOut: jest.fn().mockResolvedValue({ snippets: [], latencies: {}, errors: {} }),
    });
    const order: string[] = [];
    dropFailedTurn.mockImplementation(async () => void order.push('drop'));
    persistMessage.mockImplementation(async (m: { role: string }) => {
      order.push(m.role);
      return { id: 'm' };
    });
    await svc.ask({ question: 'q', threadId: 't-1' }, 'r', { userId: 'u-1' });
    expect(dropFailedTurn).toHaveBeenCalledWith('t-1', 'q');
    expect(order).toEqual(['drop', 'user', 'assistant']);
  });
});

describe('AskService stored options and question filters (#458, #479)', () => {
  const questionFilters = [
    {
      source: 'filesystem',
      applied: true,
      dateFrom: '2024-01-01',
      dateTo: '2024-12-31',
      fileTypes: ['pdf'],
    },
  ];

  function setup(snippets: Snippet[]) {
    const persistMessage = jest.fn().mockResolvedValue({ id: 'm-1' });
    const threads = {
      ...noopThreads,
      create: jest.fn().mockResolvedValue({ id: 't-new' }),
      persistMessage,
    } as unknown as ThreadsService;
    const gateway = {
      fanOut: jest.fn().mockResolvedValue({ snippets, latencies: {}, errors: {}, questionFilters }),
    } as unknown as GatewayService;
    const fusion = {
      synthesize: jest
        .fn()
        .mockResolvedValue({ response: { answer: 'A', citations: [] }, fusionLatencyMs: 1 }),
    } as unknown as FusionService;
    return { svc: new AskService(gateway, fusion, passthroughRerank, threads), persistMessage };
  }

  it('stores the options with the question', async () => {
    const { svc, persistMessage } = setup([]);
    await svc.ask({ question: 'q', picks: ['jira'] }, 'r', { userId: 'u-1' });
    expect(persistMessage.mock.calls[0][0]).toMatchObject({
      role: 'user',
      ask: { picks: ['jira'] },
    });
  });

  it.each([
    ['a model answer', [snippet('conf-1')], undefined],
    ['a no_results answer', [], 'no_results'],
  ])('returns and stores the filters with %s', async (_label, snippets, answerCode) => {
    const { svc, persistMessage } = setup(snippets);
    const res = await svc.ask({ question: 'q' }, 'r', { userId: 'u-1' });
    expect(res.answerCode).toBe(answerCode);
    expect(res.questionFilters).toEqual(questionFilters);
    expect(persistMessage).toHaveBeenLastCalledWith(
      expect.objectContaining({ role: 'assistant', questionFilters }),
    );
  });
});
