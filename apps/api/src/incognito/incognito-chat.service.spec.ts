/**
 * IncognitoChatService (ADR 0020, #252): a question searches the granted agents plus the
 * session's files, streams like /api/chat/stream, ends with a `done` that names no thread, and
 * keeps the turn in the session's memory only (no ThreadsService exists in this test at all).
 */

import { Observable, of, throwError } from 'rxjs';
import type { FusionStreamChunk, Snippet, StreamEvent } from '@polder-ai/shared-types';

import type { FollowupRewriteService } from '../fusion/followup-rewrite.service';
import { FusionBusyError } from '../fusion/fusion.client';
import type { FusionService } from '../fusion/fusion.service';
import { GatewayService } from '../gateway/gateway.service';
import type { RerankService } from '../rerank/rerank.service';

import { IncognitoChatService } from './incognito-chat.service';
import type { IncognitoService } from './incognito.service';

const SID = '0b6f3f5e-1c2d-4e5f-8a9b-0c1d2e3f4a5b';
const SHARED: Snippet = {
  id: 'fs-0',
  source: 'filesystem',
  title: 'Handbook',
  url: '',
  score: 0.5,
  text: 'shared',
  metadata: {},
};
const OWN: Snippet = {
  id: 'inc-0-1',
  source: 'incognito',
  title: 'notes.txt',
  url: '',
  score: 0.9,
  text: 'own',
  metadata: { uploadId: 'u' },
};

function collect(obs: Observable<StreamEvent>): Promise<StreamEvent[]> {
  return new Promise((resolve, reject) => {
    const out: StreamEvent[] = [];
    obs.subscribe({ next: (e) => out.push(e), complete: () => resolve(out), error: reject });
  });
}

describe('IncognitoChatService', () => {
  let incognito: {
    search: jest.Mock;
    historySummary: jest.Mock;
    recordTurn: jest.Mock;
    followupTurns: jest.Mock;
  };
  let fusionChunks: FusionStreamChunk[];
  let fusion: { synthesizeStream: jest.Mock };
  let filesystem: { search: jest.Mock };

  const make = (language: 'en' | 'nl' = 'en', rewrite?: FollowupRewriteService) => {
    const gateway = new GatewayService(
      new Map([
        ['confluence', { id: 'confluence', search: jest.fn().mockResolvedValue({ snippets: [] }) }],
        ['jira', { id: 'jira', search: jest.fn().mockResolvedValue({ snippets: [] }) }],
        ['filesystem', { id: 'filesystem', ...filesystem }],
      ] as const),
    );
    const rerank = {
      rerank: jest.fn(async (_q: string, snippets: Snippet[]) => ({ snippets })),
    } as unknown as RerankService;
    return new IncognitoChatService(
      gateway,
      fusion as unknown as FusionService,
      rerank,
      incognito as unknown as IncognitoService,
      () => language,
      rewrite,
    );
  };

  beforeEach(() => {
    incognito = {
      search: jest.fn().mockResolvedValue([OWN]),
      historySummary: jest.fn().mockReturnValue('Previous question: before?'),
      recordTurn: jest.fn(),
      followupTurns: jest.fn().mockReturnValue([{ question: 'Who is ACME?', answer: 'A firm.' }]),
    };
    filesystem = { search: jest.fn().mockResolvedValue({ snippets: [SHARED] }) };
    fusionChunks = [
      { type: 'token', text: 'The answer ' },
      { type: 'token', text: '[inc-0-1].' },
      { type: 'done', citations: [] },
    ] as FusionStreamChunk[];
    fusion = { synthesizeStream: jest.fn(() => of(...fusionChunks)) };
  });

  it('searches the granted agents and the session, and names no thread', async () => {
    const events = await collect(
      make().stream({ question: 'What did I add?', topK: 4 }, 'req-1', {
        sessionId: SID,
        userId: 'ann',
        sources: ['filesystem'],
      }),
    );
    const phases = events.flatMap((e) => (e.type === 'phase' ? [e.phase] : []));
    expect(phases).toEqual(
      expect.arrayContaining([
        'gateway.start',
        'agent.filesystem.fetching',
        'agent.incognito.fetching',
        'agent.incognito.done',
        'fusion.start',
        'fusion.streaming',
      ]),
    );
    expect(phases).not.toContain('agent.confluence.fetching');
    expect(incognito.search).toHaveBeenCalledWith(SID, 'What did I add?', 4, expect.anything());
    const done = events.at(-1);
    expect(done?.type).toBe('done');
    if (done?.type !== 'done') throw new Error('no done');
    expect(done.thread).toBeUndefined();
    expect(done.snippets.map((s) => s.source).sort()).toEqual(['filesystem', 'incognito']);
    expect(fusion.synthesizeStream.mock.calls[0][3]).toBe('Previous question: before?');
    // Whose question it is, for the bound per user (#300).
    expect(fusion.synthesizeStream.mock.calls[0][6]).toBe('ann');
    // The new question decides whether the history goes along (#420).
    expect(incognito.historySummary).toHaveBeenCalledWith(SID, 'What did I add?');
    expect(incognito.recordTurn).toHaveBeenCalledWith(
      SID,
      'What did I add?',
      'The answer [inc-0-1].',
    );
  });

  it('searches only the session’s files when they are picked (#480)', async () => {
    const events = await collect(
      make().stream({ question: 'What did I add?', picks: ['conversation'] }, 'req-1', {
        sessionId: SID,
        sources: ['filesystem'],
      }),
    );
    expect(filesystem.search).not.toHaveBeenCalled();
    const done = events.at(-1);
    if (done?.type !== 'done') throw new Error('no done');
    expect(done.snippets.map((s) => s.source)).toEqual(['incognito']);
  });

  it('searches a follow-up as its standalone query and keeps only the question (#433)', async () => {
    const rewrite = {
      enabled: true,
      searchQuery: jest.fn().mockResolvedValue('who founded ACME'),
    } as unknown as FollowupRewriteService & { searchQuery: jest.Mock };
    const svc = make('en', rewrite);
    const rerank = (svc as unknown as { rerank: { rerank: jest.Mock } }).rerank;
    await collect(
      svc.stream({ question: 'who founded it?', topK: 4 }, 'req-r', {
        sessionId: SID,
        sources: ['filesystem'],
      }),
    );
    expect(rewrite.searchQuery).toHaveBeenCalledWith(
      'who founded it?',
      [{ question: 'Who is ACME?', answer: 'A firm.' }],
      expect.objectContaining({ requestId: 'req-r' }),
    );
    expect(incognito.search).toHaveBeenCalledWith(SID, 'who founded ACME', 4, expect.anything());
    expect(filesystem.search.mock.calls[0][0]).toBe('who founded ACME');
    expect(rerank.rerank.mock.calls[0][0]).toBe('who founded ACME');
    expect(fusion.synthesizeStream.mock.calls[0][0]).toBe('who founded it?');
    // The session keeps the user's question as the turn, and nothing else.
    expect(incognito.recordTurn).toHaveBeenCalledTimes(1);
    expect(incognito.recordTurn).toHaveBeenCalledWith(SID, 'who founded it?', expect.any(String));
  });

  it('searches as typed while rewriting is off (#433)', async () => {
    const rewrite = {
      enabled: false,
      searchQuery: jest.fn(),
    } as unknown as FollowupRewriteService & { searchQuery: jest.Mock };
    await collect(
      make('en', rewrite).stream({ question: 'who founded it?' }, 'req-o', {
        sessionId: SID,
        sources: ['filesystem'],
      }),
    );
    expect(incognito.followupTurns).not.toHaveBeenCalled();
    expect(rewrite.searchQuery).not.toHaveBeenCalled();
    expect(incognito.search.mock.calls[0][1]).toBe('who founded it?');
  });

  it('answers no_results without a thread and keeps that turn too', async () => {
    incognito.search.mockResolvedValue([]);
    filesystem.search.mockResolvedValue({ snippets: [] });
    const events = await collect(
      make().stream({ question: 'Anything?' }, 'req-2', {
        sessionId: SID,
        sources: ['filesystem'],
      }),
    );
    const done = events.at(-1);
    expect(done).toMatchObject({ type: 'done', answerCode: 'no_results' });
    expect(done && 'thread' in done).toBe(false);
    expect(fusion.synthesizeStream).not.toHaveBeenCalled();
    expect(incognito.recordTurn).toHaveBeenCalledTimes(1);
  });

  it('sends the question filters with an answer and with no_results (#479)', async () => {
    const questionFilter = {
      source: 'filesystem',
      applied: true,
      dateFrom: null,
      dateTo: null,
      fileTypes: ['pdf'],
    };
    for (const found of [[SHARED], []]) {
      incognito.search.mockResolvedValue([]);
      filesystem.search.mockResolvedValue({ snippets: found, questionFilter });
      const events = await collect(
        make().stream({ question: 'The PDFs?' }, 'req-6', {
          sessionId: SID,
          sources: ['filesystem'],
        }),
      );
      expect(events.at(-1)).toMatchObject({ type: 'done', questionFilters: [questionFilter] });
    }
  });

  it('keeps no history of an interrupted answer, and reports a failed session search', async () => {
    incognito.search.mockRejectedValue(new Error('project_agent_unavailable'));
    fusionChunks = [
      { type: 'token', text: 'Part' },
      { type: 'error', message: 'stalled' },
    ] as FusionStreamChunk[];
    const events = await collect(
      make().stream({ question: 'Q?' }, 'req-3', { sessionId: SID, sources: ['filesystem'] }),
    );
    const skipped = events.find((e) => e.type === 'phase' && e.phase === 'agent.incognito.skipped');
    expect(skipped).toMatchObject({ meta: { reason: 'project_agent_unavailable' } });
    expect(events.at(-1)).toMatchObject({ type: 'done', interrupted: true });
    expect(incognito.recordTurn).not.toHaveBeenCalled();
  });

  it.each([
    ['a chunk', of({ type: 'error', code: 'busy', message: 'upstream', retryAfterS: 45 } as const)],
    ['a 429', throwError(() => new FusionBusyError(45))],
  ])(
    'ends with fusion_busy when fusion says so in %s, and keeps no turn (#300)',
    async (_w, out) => {
      const svc = make();
      fusion.synthesizeStream.mockReturnValue(out);
      const events = await collect(
        svc.stream({ question: 'Q?' }, 'req-b', { sessionId: SID, sources: ['filesystem'] }),
      );
      expect(events.at(-1)).toEqual({
        type: 'error',
        source: 'fusion',
        code: 'fusion_busy',
        message: 'The answer model is busy with other questions. Try again in a moment.',
      });
      expect(incognito.recordTurn).not.toHaveBeenCalled();
    },
  );

  it.each([
    [
      'en' as const,
      '\n\nThe answer was cut off at the length limit; ask about fewer documents or use Calculate in a project.',
    ],
    [
      'nl' as const,
      '\n\nHet antwoord is afgebroken bij de lengtegrens; vraag naar minder documenten of ' +
        'gebruik Berekenen in een project.',
    ],
  ])(
    'says under an answer fusion cut off that it was cut off (%s, #447)',
    async (language, note) => {
      for (const reason of ['length', 'stop', undefined] as const) {
        incognito.recordTurn.mockClear();
        fusionChunks = [
          { type: 'token', text: 'The first [inc-0-1], the sec' },
          { type: 'done', citations: [], ...(reason ? { finishReason: reason } : {}) },
        ];
        const events = await collect(
          make(language).stream({ question: 'List them.' }, 'req-4', {
            sessionId: SID,
            sources: ['filesystem'],
          }),
        );
        const text = events.flatMap((e) => (e.type === 'token' ? [e.text] : [])).join('');
        const expected = `The first [inc-0-1], the sec${reason === 'length' ? note : ''}`;
        expect(text).toBe(expected);
        expect(incognito.recordTurn).toHaveBeenCalledWith(SID, 'List them.', expected);
      }
    },
  );

  it('adds nothing to an answer that only declines (#519)', async () => {
    const answer = 'The sources contain no information about the budget.';
    fusionChunks = [
      { type: 'token', text: answer },
      // Fusion never sends both; the gateway follows `declined` all the same.
      { type: 'done', citations: [], declined: true, finishReason: 'length' },
    ];
    const events = await collect(
      make('en').stream({ question: 'What is the budget?' }, 'req-5', {
        sessionId: SID,
        sources: ['filesystem'],
      }),
    );
    const text = events.flatMap((e) => (e.type === 'token' ? [e.text] : [])).join('');
    expect(text).toBe(answer);
  });
});
