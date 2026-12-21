/**
 * Tests for FusionService: every request to fusion carries the configured assistant name as
 * `persona` (only the name, never the gender), on both the synchronous and the streaming call,
 * the language an admin saved as `language`, only while one is saved (issue #124), and
 * `inventory` only when it is true (#455).
 */

import { of } from 'rxjs';
import type { Snippet } from '@polder-ai/shared-types';

import type { FusionClient } from './fusion.client';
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

  it('never sends the gender, and defaults to Berta', async () => {
    const c = client();
    await new FusionService(c).synthesize('q', snippets);
    const [request] = c.synthesize.mock.calls[0] as [Record<string, unknown>];
    expect(request['persona']).toEqual({ name: 'Berta' });
    expect(JSON.stringify(request)).not.toMatch(/female|gender/);
  });
});
