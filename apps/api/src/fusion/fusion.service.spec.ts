/**
 * Tests for FusionService: every request to fusion carries the configured assistant name as
 * `persona` (only the name, never the gender), on both the synchronous and the streaming call.
 */

import { of } from 'rxjs';
import type { Snippet } from '@polder-ai/shared-types';

import type { FusionClient } from './fusion.client';
import { FusionService } from './fusion.service';

const snippets: Snippet[] = [
  { id: 'conf-1', source: 'confluence', title: 't', url: 'http://x', score: 1, text: 'x', metadata: {} },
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

  it('never sends the gender, and defaults to Berta', async () => {
    const c = client();
    await new FusionService(c).synthesize('q', snippets);
    const [request] = c.synthesize.mock.calls[0] as [Record<string, unknown>];
    expect(request['persona']).toEqual({ name: 'Berta' });
    expect(JSON.stringify(request)).not.toMatch(/female|gender/);
  });
});
