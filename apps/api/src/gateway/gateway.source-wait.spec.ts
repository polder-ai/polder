/**
 * GatewayService with `api.sources` (#537): a source that hangs no longer holds up the answer, a
 * slow one within the limit is used, the missing one is named, and it comes back when it recovers.
 * Fake agents and fake timers; the pause itself is tested in source-watch.spec.ts.
 */

import { ConfigModule } from '@nestjs/config';
import { Test } from '@nestjs/testing';
import type { AgentSource, Snippet } from '@polder-ai/shared-types';

import { GatewayModule } from './gateway.module';
import { type FanOutEvent, type FanOutResult, GatewayService } from './gateway.service';
import { SOURCE_WAIT } from './gateway.tokens';
import { SOURCE_WAIT_OFF, type SourceWaitConfig } from './source-watch';
import {
  AgentLateError,
  type AgentSearchClient,
  AgentSearchError,
  type AgentSearchOptions,
  type AgentSearchResult,
} from './v1-agent.client';

const WAIT: SourceWaitConfig = { extraWaitMs: 1000, pauseAfterTimeouts: 3, pauseMs: 60_000 };
/** The fake agents' own timeout. */
const AGENT_TIMEOUT_MS = 90_000;

function snippet(source: Snippet['source']): Snippet {
  return {
    id: `${source}-1-0`,
    source,
    title: 'T',
    url: '',
    score: 1,
    text: 't',
    metadata: {},
  };
}

/** An agent that answers after `delayMs` (null: never, until its own timeout). */
class FakeAgent implements AgentSearchClient {
  readonly signals: (AbortSignal | undefined)[] = [];
  readonly displayName: string;
  hits = true;
  error: Error | null = null;

  constructor(
    readonly id: AgentSource,
    public delayMs: number | null = 0,
  ) {
    this.displayName = `Agent ${id}`;
  }

  search(_question: string, options: AgentSearchOptions = {}): Promise<AgentSearchResult> {
    this.signals.push(options.signal);
    if (this.error) return Promise.reject(this.error);
    return new Promise((resolve, reject) => {
      const timer = setTimeout(
        () =>
          this.delayMs === null
            ? reject(new AgentSearchError(`${this.id} is unreachable`, 'timeout'))
            : resolve({ snippets: this.hits ? [snippet(this.id)] : [] }),
        this.delayMs ?? AGENT_TIMEOUT_MS,
      );
      options.signal?.addEventListener('abort', () => {
        clearTimeout(timer);
        reject(options.signal?.reason);
      });
    });
  }
}

type FanOutOptions = Parameters<GatewayService['fanOut']>[1];

describe('GatewayService — a source that hangs (#537)', () => {
  let wiki: FakeAgent;
  let jira: FakeAgent;
  let svc: GatewayService;
  let asked = 0;

  beforeEach(() => {
    jest.useFakeTimers();
    wiki = new FakeAgent('wiki', 10);
    jira = new FakeAgent('jira', 10);
    svc = build(WAIT);
  });
  afterEach(() => jest.useRealTimers());

  function build(wait: SourceWaitConfig): GatewayService {
    return new GatewayService(
      new Map<AgentSource, AgentSearchClient>([
        ['wiki', wiki],
        ['jira', jira],
      ]),
      undefined,
      wait,
    );
  }

  /** Asks and returns the result with how long it took. */
  async function ask(options: FanOutOptions = {}): Promise<FanOutResult & { ms: number }> {
    const start = Date.now();
    let ms = -1;
    const pending = svc.fanOut(`question ${++asked}`, options).then((result) => {
      ms = Date.now() - start;
      return result;
    });
    while (ms < 0) await jest.advanceTimersToNextTimerAsync();
    return { ...(await pending), ms };
  }

  /** Both agents answered once, so neither counts as starting. */
  async function warm(): Promise<void> {
    expect((await ask()).missing).toBeUndefined();
  }

  it('answers without it once the extra wait is over, aborts it and names it', async () => {
    await warm();
    jira.delayMs = null;

    const result = await ask();
    expect(result.ms).toBe(1010);
    expect(result.snippets.map((s) => s.source)).toEqual(['wiki']);
    expect(result.latencies).toEqual({ wiki: 10, jira: null });
    expect(result.errors['jira']).toBe('jira did not answer within 1000 ms after the first hits');
    expect(result.missing).toEqual([{ id: 'jira', displayName: 'Agent jira' }]);
    expect(jira.signals.at(-1)?.reason).toBeInstanceOf(AgentLateError);
  });

  it('uses a slow source that answers within the extra wait', async () => {
    await warm();
    jira.delayMs = 1000;
    const result = await ask();
    expect(result.ms).toBe(1000);
    expect(result.snippets).toHaveLength(2);
    expect(result.missing).toBeUndefined();
    expect(jest.getTimerCount()).toBe(0);
  });

  it('keeps waiting while no source has returned hits', async () => {
    await warm();
    wiki.hits = false;
    jira.delayMs = 20_000;
    const result = await ask();
    expect(result.ms).toBe(20_000);
    expect(result.snippets.map((s) => s.source)).toEqual(['jira']);
  });

  it('waits for the first search after a start, which loads the model, and only for that one', async () => {
    jira.delayMs = 40_000;
    const first = await ask();
    expect(first.ms).toBe(40_000);
    expect(first.snippets).toHaveLength(2);
    expect((await ask()).ms).toBe(1010);
  });

  it('waits for a picked source, and searches it while it is paused', async () => {
    await warm();
    jira.delayMs = null;
    for (let i = 0; i < 3; i++) await ask();
    const searched = jira.signals.length;
    expect((await ask()).ms).toBe(10);
    expect(jira.signals).toHaveLength(searched);

    jira.delayMs = 5000;
    const picked = await ask({ sources: ['wiki', 'jira'], picked: true });
    expect(picked.ms).toBe(5000);
    expect(picked.snippets).toHaveLength(2);
    // Its answer ended the pause.
    jira.delayMs = 10;
    expect((await ask()).snippets).toHaveLength(2);
  });

  it('skips a paused source at once, names it, and uses it again when it recovers', async () => {
    await warm();
    jira.delayMs = null;
    for (let i = 0; i < 3; i++) expect((await ask()).ms).toBe(1010);

    const skipped = await ask();
    expect(skipped.ms).toBe(10);
    expect(skipped.errors['jira']).toBe('jira is paused after repeated timeouts');
    expect(skipped.missing).toEqual([{ id: 'jira', displayName: 'Agent jira' }]);

    jira.delayMs = 10;
    await jest.advanceTimersByTimeAsync(WAIT.pauseMs);
    const back = await ask();
    expect(back.snippets).toHaveLength(2);
    expect(back.missing).toBeUndefined();
  });

  it('still searches a paused source when the question has no other', async () => {
    await warm();
    jira.delayMs = null;
    for (let i = 0; i < 3; i++) await ask();
    jira.delayMs = 10;
    expect((await ask({ sources: ['jira'] })).snippets).toHaveLength(1);
  });

  it('down + down + paused: the paused source is searched, so there is one that may work', async () => {
    const files = new FakeAgent('files', 10);
    svc = new GatewayService(
      new Map<AgentSource, AgentSearchClient>([
        ['wiki', wiki],
        ['files', files],
        ['jira', jira],
      ]),
      undefined,
      WAIT,
    );
    await warm();
    jira.delayMs = null;
    for (let i = 0; i < 3; i++) await ask();
    jira.delayMs = 10;
    let searched = jira.signals.length;
    expect((await ask()).snippets).toHaveLength(2);
    expect(jira.signals).toHaveLength(searched);

    wiki.error = new AgentSearchError('wiki is unreachable', 'down');
    files.error = new AgentSearchError('files is unreachable', 'down');
    // The question that finds out they are down still counted on them.
    await ask();
    searched = jira.signals.length;
    const result = await ask();
    expect(jira.signals).toHaveLength(searched + 1);
    expect(result.snippets.map((s) => s.source)).toEqual(['jira']);
  });

  it("names the chat's files when their search fails, in and outside an incognito session", async () => {
    await warm();
    const fail = () => Promise.reject(new Error('project_agent_error'));
    expect((await ask({ conversation: fail })).missing).toEqual([{ id: 'conversation' }]);
    expect((await ask({ incognito: fail })).missing).toEqual([{ id: 'incognito' }]);
    expect((await ask({ project: fail })).missing).toBeUndefined();
  });

  it('a cancelled question is no timeout of the source', async () => {
    await warm();
    jira.delayMs = null;
    for (let i = 0; i < 4; i++) {
      const ctrl = new AbortController();
      const pending = svc.fanOut('q', { signal: ctrl.signal });
      await jest.advanceTimersByTimeAsync(500);
      ctrl.abort();
      await pending;
    }
    jira.delayMs = 10;
    expect((await ask()).snippets).toHaveLength(2);
  });

  it('leaves no timer behind when the caller unsubscribes', async () => {
    await warm();
    jira.delayMs = null;
    const ctrl = new AbortController();
    const sub = svc.fanOutObservable('q', { signal: ctrl.signal }).subscribe();
    await jest.advanceTimersByTimeAsync(500);
    ctrl.abort();
    sub.unsubscribe();
    expect(jest.getTimerCount()).toBe(0);
  });

  it("the chat's files neither start the extra wait nor fall under it", async () => {
    await warm();
    wiki.delayMs = 5000;
    jira.delayMs = 5500;
    const files = (ms: number) => () =>
      new Promise<Snippet[]>((r) => setTimeout(() => r([snippet('conversation')]), ms));
    expect((await ask({ conversation: files(10) })).snippets).toHaveLength(3);
    const late = await ask({ conversation: files(9000) });
    expect(late.ms).toBe(9000);
    expect(late.snippets).toHaveLength(3);
  });

  it('an incognito question waits for every source, as before', async () => {
    await warm();
    jira.delayMs = 5000;
    const result = await ask({ incognito: () => Promise.resolve([snippet('incognito')]) });
    expect(result.ms).toBe(5000);
    expect(result.snippets).toHaveLength(3);
  });

  it('switched off, waits for every source and never pauses one', async () => {
    svc = build(SOURCE_WAIT_OFF);
    await warm();
    jira.delayMs = null;
    for (let i = 0; i < 4; i++) expect((await ask()).ms).toBe(AGENT_TIMEOUT_MS);
  });

  it('names a source that fails or went down, not one that never ran unless picked', async () => {
    jira.error = new AgentSearchError('jira is unreachable', 'down');
    expect((await ask()).missing).toBeUndefined();
    expect((await ask({ sources: ['jira'], picked: true })).missing).toHaveLength(1);

    jira.error = new AgentSearchError('jira /v1/search returned HTTP 500', 'failed');
    expect((await ask()).missing).toHaveLength(1);
    jira.error = new AgentSearchError('jira is unreachable', 'down');
    expect((await ask()).missing).toHaveLength(1);
  });

  it('streams the missing source on its skipped event', async () => {
    await warm();
    jira.delayMs = null;
    const events: FanOutEvent[] = [];
    svc.fanOutObservable('q').subscribe((e) => events.push(e));
    await jest.advanceTimersByTimeAsync(1010);
    expect(events.at(-1)).toMatchObject({
      phase: 'agent.jira.skipped',
      latencyMs: 1010,
      missing: { id: 'jira' },
    });
  });
});

it('GatewayModule reads the limits from api.sources', async () => {
  const module = await Test.createTestingModule({
    imports: [
      ConfigModule.forRoot({
        isGlobal: true,
        ignoreEnvFile: true,
        load: [() => ({ api: { sources: WAIT }, agents: {} })],
      }),
      GatewayModule,
    ],
  }).compile();
  expect(module.get(SOURCE_WAIT)).toEqual(WAIT);
  expect(module.get(GatewayService)).toHaveProperty('wait', WAIT);
  await module.close();
});
