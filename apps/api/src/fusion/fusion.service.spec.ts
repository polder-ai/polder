/**
 * Tests for FusionService: every request to fusion carries the configured assistant name as
 * `persona` (only the name, never the gender), on both the synchronous and the streaming call,
 * the language an admin saved as `language`, only while one is saved (issue #124), and
 * `inventory` only when it is true (#455).
 */

import { defer, EMPTY, NEVER, type Observable, of, throwError } from 'rxjs';
import type { FusionStreamChunk, Snippet } from '@polder-ai/shared-types';

import { FusionBusyError, type FusionClient } from './fusion.client';
import { FusionService } from './fusion.service';

const snippets: Snippet[] = [
  {
    id: 'conf-1',
    source: 'confluence',
    title: 't',
    url: 'http://x',
    score: 1,
    text: 'x',
    metadata: {},
  },
];

function client(): FusionClient & { synthesize: jest.Mock; synthesizeStream: jest.Mock } {
  return {
    synthesize: jest.fn().mockResolvedValue({ answer: 'a', citations: [] }),
    synthesizeStream: jest.fn().mockReturnValue(of()),
  } as unknown as FusionClient & { synthesize: jest.Mock; synthesizeStream: jest.Mock };
}

describe('FusionService', () => {
  it('sends the configured name as persona on /synthesize', async () => {
    const c = client();
    await new FusionService(c, { name: 'Fien', gender: 'neutral' }).synthesize(
      'q',
      snippets,
      'req-1',
      'summary',
    );
    expect(c.synthesize).toHaveBeenCalledWith(
      { question: 'q', snippets, threadSummary: 'summary', persona: { name: 'Fien' } },
      'req-1',
    );
  });

  it('sends the configured name as persona on /synthesize/stream', () => {
    const c = client();
    const signal = new AbortController().signal;
    new FusionService(c, { name: 'Fien', gender: 'male' }).synthesizeStream(
      'q',
      snippets,
      'req-2',
      undefined,
      signal,
    );
    expect(c.synthesizeStream).toHaveBeenCalledWith(
      { question: 'q', snippets, threadSummary: undefined, persona: { name: 'Fien' } },
      'req-2',
      signal,
    );
  });

  it('reads the name per request, so a settings change applies without a restart', async () => {
    const c = client();
    let assistant = { name: 'Fien', gender: 'neutral' as const };
    const svc = new FusionService(c, () => assistant);
    await svc.synthesize('q', snippets);
    assistant = { name: 'Bram', gender: 'neutral' };
    await svc.synthesize('q', snippets);
    svc.synthesizeStream('q', snippets);
    const personas = [
      ...c.synthesize.mock.calls.map((call) => (call[0] as { persona: unknown }).persona),
      (c.synthesizeStream.mock.calls[0]![0] as { persona: unknown }).persona,
    ];
    expect(personas).toEqual([{ name: 'Fien' }, { name: 'Bram' }, { name: 'Bram' }]);
  });

  it('sends a saved language on /synthesize and /synthesize/stream', async () => {
    const c = client();
    const svc = new FusionService(c, { name: 'Fien', gender: 'neutral' }, () => 'nl');
    await svc.synthesize('q', snippets, 'req-1');
    svc.synthesizeStream('q', snippets, 'req-2');
    expect(c.synthesize).toHaveBeenCalledWith(
      {
        question: 'q',
        snippets,
        threadSummary: undefined,
        persona: { name: 'Fien' },
        language: 'nl',
      },
      'req-1',
    );
    expect((c.synthesizeStream.mock.calls[0]![0] as { language?: unknown }).language).toBe('nl');
  });

  it('reads the saved language per request, so saving one applies without a restart', async () => {
    const c = client();
    let saved: 'en' | 'nl' | undefined;
    const svc = new FusionService(c, undefined, () => saved);
    await svc.synthesize('q', snippets);
    saved = 'nl';
    await svc.synthesize('q', snippets);
    svc.synthesizeStream('q', snippets);
    const languages = [
      ...c.synthesize.mock.calls.map((call) => (call[0] as { language?: unknown }).language),
      (c.synthesizeStream.mock.calls[0]![0] as { language?: unknown }).language,
    ];
    expect(languages).toEqual([undefined, 'nl', 'nl']);
  });

  it('sends no language while none is saved, so fusion keeps its configured one', async () => {
    const c = client();
    const svc = new FusionService(c, undefined, () => undefined);
    await svc.synthesize('q', snippets);
    svc.synthesizeStream('q', snippets);
    for (const body of [c.synthesize.mock.calls[0]![0], c.synthesizeStream.mock.calls[0]![0]]) {
      expect(JSON.stringify(body)).not.toContain('"language"');
    }
  });

  it('sends inventory: true when asked to skip the relevance gate (#455)', async () => {
    const c = client();
    const svc = new FusionService(c);
    await svc.synthesize('q', snippets, 'req-1', undefined, true);
    svc.synthesizeStream('q', snippets, 'req-1', undefined, undefined, true);
    for (const body of [c.synthesize.mock.calls[0]![0], c.synthesizeStream.mock.calls[0]![0]]) {
      expect((body as { inventory?: unknown }).inventory).toBe(true);
    }
  });

  it.each([
    ['undefined', undefined],
    ['false', false],
  ])('leaves inventory out when it is %s (#455)', async (_label, inventory) => {
    const c = client();
    const svc = new FusionService(c);
    await svc.synthesize('q', snippets, 'req-1', undefined, inventory);
    svc.synthesizeStream('q', snippets, 'req-1', undefined, undefined, inventory);
    for (const body of [c.synthesize.mock.calls[0]![0], c.synthesizeStream.mock.calls[0]![0]]) {
      expect('inventory' in (body as object)).toBe(false);
    }
  });

  describe('the questions of one user at once (#300)', () => {
    const bounded = (c: FusionClient) =>
      new FusionService(c, undefined, undefined, { maxQuestionsPerUser: 2 });
    const stream = (svc: FusionService, user?: string) =>
      svc.synthesizeStream('q', snippets, 'r', undefined, undefined, undefined, user);
    /** Subscribes, and gives the error if the question was refused. */
    function ask(svc: FusionService, user?: string): { error?: unknown; stop: () => void } {
      const seen: { error?: unknown; stop: () => void } = { stop: () => undefined };
      const sub = stream(svc, user).subscribe({ error: (e: unknown) => (seen.error = e) });
      seen.stop = () => sub.unsubscribe();
      return seen;
    }

    it('refuses the next one as busy, of that user only, and sends nothing', () => {
      const c = client();
      const sent = jest.fn();
      c.synthesizeStream.mockReturnValue(defer(() => (sent(), NEVER)));
      const svc = bounded(c);
      ask(svc, 'ann');
      ask(svc, 'ann');
      const refused = ask(svc, 'ann').error;
      expect(refused).toBeInstanceOf(FusionBusyError);
      expect((refused as FusionBusyError).retryAfterS).toBe(30);
      expect((refused as FusionBusyError).message).not.toContain('ann');
      expect(sent).toHaveBeenCalledTimes(2);
      expect(ask(svc, 'ben').error).toBeUndefined();
    });

    it.each<[string, () => Observable<FusionStreamChunk>, boolean]>([
      ['ended', () => EMPTY, false],
      ['failed', () => throwError(() => new Error('x')), false],
      ['was left by its reader', () => NEVER, true],
    ])('counts a stream until it %s', (_name, answer, leave) => {
      const c = client();
      c.synthesizeStream.mockImplementation(answer);
      const svc = bounded(c);
      for (let i = 0; i < 5; i++) {
        const asked = ask(svc, 'ann');
        expect(asked.error).not.toBeInstanceOf(FusionBusyError);
        if (leave) asked.stop();
      }
    });

    it('counts synchronous answers together with streams, also failed ones', async () => {
      const c = client();
      c.synthesizeStream.mockReturnValue(NEVER);
      const svc = bounded(c);
      const sync = () => svc.synthesize('q', snippets, 'r', undefined, undefined, 'ann');
      ask(svc, 'ann');
      c.synthesize.mockRejectedValueOnce(new Error('x'));
      await expect(sync()).rejects.toThrow('x');
      await expect(sync()).resolves.toBeDefined();
      ask(svc, 'ann');
      await expect(sync()).rejects.toBeInstanceOf(FusionBusyError);
    });

    it('has no bound without the setting (single-user mode)', () => {
      const c = client();
      c.synthesizeStream.mockReturnValue(NEVER);
      const svc = new FusionService(c, undefined, undefined, {});
      for (let i = 0; i < 20; i++) expect(ask(svc, 'ann').error).toBeUndefined();
    });

    it('never tells fusion who asks', async () => {
      const c = client();
      const svc = bounded(c);
      await svc.synthesize('q', snippets, 'r', undefined, undefined, 'ann');
      stream(svc, 'ann').subscribe();
      expect(JSON.stringify([c.synthesize.mock.calls, c.synthesizeStream.mock.calls])).not.toMatch(
        /ann/,
      );
    });
  });

  it('never sends the gender, and defaults to Berta', async () => {
    const c = client();
    await new FusionService(c).synthesize('q', snippets);
    const [request] = c.synthesize.mock.calls[0] as [Record<string, unknown>];
    expect(request['persona']).toEqual({ name: 'Berta' });
    expect(JSON.stringify(request)).not.toMatch(/female|gender/);
  });
});
