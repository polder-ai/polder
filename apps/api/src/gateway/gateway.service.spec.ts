/**
 * Unit tests for GatewayService — the parallel fan-out across the agent
 * clients (one per enabled agent). Validates partial-failure handling, error mapping and
 * latency bookkeeping.
 */

import type { AgentSource, QuestionFilter, Snippet } from '@polder-ai/shared-types';

import { DEFAULT_GUARDS } from '../guards/guards.config';
import { GuardsService } from '../guards/guards.service';

import { type FanOutEvent, GatewayService } from './gateway.service';
import type { AgentSearchClient } from './v1-agent.client';

function snippet(id: string, source: Snippet['source']): Snippet {
  return { id, source, title: id, url: `http://x/${id}`, score: 1, text: id, metadata: {} };
}

function makeService(
  confluence: jest.Mock,
  jira: jest.Mock,
  filesystem: jest.Mock = jest.fn().mockResolvedValue({ snippets: [] }),
): GatewayService {
  return new GatewayService(clients({ confluence, jira, filesystem }));
}

function clients(
  searches: Partial<Record<AgentSource, jest.Mock>>,
): ReadonlyMap<AgentSource, AgentSearchClient> {
  return new Map(
    Object.entries(searches).map(([id, search]) => [
      id as AgentSource,
      { id: id as AgentSource, search } as AgentSearchClient,
    ]),
  );
}

describe('GatewayService.fanOut', () => {
  it('queries the enabled agents only, in map order, when no sources are given', async () => {
    const jira = jest.fn().mockResolvedValue({ snippets: [snippet('jira-1-0', 'jira')] });
    const filesystem = jest
      .fn()
      .mockResolvedValue({ snippets: [snippet('filesystem-1-0', 'filesystem')] });
    const svc = new GatewayService(clients({ filesystem, jira }));

    const sources: string[] = [];
    await new Promise<void>((resolve, reject) => {
      svc.fanOutObservable('q').subscribe({
        next: (e) => {
          if (e.phase.endsWith('.fetching')) sources.push(e.source);
        },
        complete: resolve,
        error: reject,
      });
    });
    expect(sources).toEqual(['filesystem', 'jira']);
  });

  it('ignores a requested source that has no client (an agent that is not enabled)', async () => {
    const filesystem = jest.fn().mockResolvedValue({ snippets: [] });
    const svc = new GatewayService(clients({ filesystem }));

    const result = await svc.fanOut('q', { sources: ['confluence', 'filesystem'] });
    expect(filesystem).toHaveBeenCalledTimes(1);
    expect(Object.keys(result.latencies)).toEqual(['filesystem']);
    expect(result.errors).toEqual({});
  });

  it('aggregates snippets from all three agents in parallel', async () => {
    const confluence = jest.fn().mockResolvedValue({ snippets: [snippet('conf-1', 'confluence')] });
    const jira = jest.fn().mockResolvedValue({ snippets: [snippet('jira-1', 'jira')] });
    const filesystem = jest.fn().mockResolvedValue({ snippets: [snippet('fs-0', 'filesystem')] });
    const svc = makeService(confluence, jira, filesystem);

    const result = await svc.fanOut('q', { requestId: 'r-1' });
    expect(result.snippets.map((s) => s.id).sort()).toEqual(['conf-1', 'fs-0', 'jira-1']);
    expect(result.errors).toEqual({});
    expect(result.latencies['confluence']).not.toBeNull();
    expect(result.latencies['jira']).not.toBeNull();
    expect(result.latencies['filesystem']).not.toBeNull();
    // requestId propagated
    expect(confluence).toHaveBeenCalledWith('q', expect.objectContaining({ requestId: 'r-1' }));
  });

  it('records partial failure as null latency + error string without throwing', async () => {
    const confluence = jest.fn().mockResolvedValue({ snippets: [snippet('conf-1', 'confluence')] });
    const jira = jest.fn().mockRejectedValue(new Error('connection refused'));
    const filesystem = jest.fn().mockResolvedValue({ snippets: [snippet('fs-0', 'filesystem')] });
    const svc = makeService(confluence, jira, filesystem);

    const result = await svc.fanOut('q');
    expect(result.snippets.map((s) => s.id).sort()).toEqual(['conf-1', 'fs-0']);
    expect(result.errors['jira']).toMatch(/connection refused/);
    expect(result.latencies['jira']).toBeNull();
  });

  it('honors the sources filter (only queries selected agents)', async () => {
    const confluence = jest.fn().mockResolvedValue({ snippets: [] });
    const jira = jest.fn().mockResolvedValue({ snippets: [] });
    const filesystem = jest.fn().mockResolvedValue({ snippets: [snippet('fs-0', 'filesystem')] });
    const svc = makeService(confluence, jira, filesystem);

    const result = await svc.fanOut('q', { sources: ['filesystem'] });
    expect(confluence).not.toHaveBeenCalled();
    expect(jira).not.toHaveBeenCalled();
    expect(filesystem).toHaveBeenCalledTimes(1);
    expect(result.snippets).toHaveLength(1);
    expect(result.latencies['confluence']).toBeUndefined();
    expect(result.latencies['filesystem']).not.toBeNull();
  });

  it('fanOutObservable emits per-agent fetching → done|skipped events', async () => {
    const confluence = jest.fn().mockResolvedValue({ snippets: [snippet('conf-1', 'confluence')] });
    const jira = jest.fn().mockRejectedValue(new Error('connection refused'));
    const filesystem = jest.fn().mockResolvedValue({ snippets: [snippet('fs-0', 'filesystem')] });
    const svc = makeService(confluence, jira, filesystem);

    const events: { phase: string; source: string; error?: string }[] = [];
    await new Promise<void>((resolve, reject) => {
      svc.fanOutObservable('q', { requestId: 'r-1' }).subscribe({
        next: (e) => events.push({ phase: e.phase, source: e.source, error: e.error }),
        complete: resolve,
        error: reject,
      });
    });

    // Three fetching events (one per agent) come first, synchronously.
    const fetching = events
      .filter((e) => e.phase.endsWith('.fetching'))
      .map((e) => e.source)
      .sort();
    expect(fetching).toEqual(['confluence', 'filesystem', 'jira']);
    // Then two .done and one .skipped.
    const done = events
      .filter((e) => e.phase.endsWith('.done'))
      .map((e) => e.source)
      .sort();
    expect(done).toEqual(['confluence', 'filesystem']);
    const skipped = events.find((e) => e.phase === 'agent.jira.skipped');
    expect(skipped?.error).toMatch(/connection refused/);
  });

  it('fanOutObservable forwards the abort signal to each agent', async () => {
    const seen: (AbortSignal | undefined)[] = [];
    const capture = (s: any) => {
      seen.push(s.signal);
      return Promise.resolve([]);
    };
    const confluence = jest.fn().mockImplementation((_q, opts) => capture(opts));
    const jira = jest.fn().mockImplementation((_q, opts) => capture(opts));
    const filesystem = jest.fn().mockImplementation((_q, opts) => capture(opts));
    const svc = makeService(confluence, jira, filesystem);

    const ctrl = new AbortController();
    await new Promise<void>((resolve) => {
      svc
        .fanOutObservable('q', { signal: ctrl.signal })
        .subscribe({ complete: resolve, error: () => resolve() });
    });
    expect(seen).toHaveLength(3);
    for (const s of seen) {
      expect(s).toBe(ctrl.signal);
    }
  });

  it('passes on the question filter of an agent, on its done event and in the result (#479)', async () => {
    const questionFilter: QuestionFilter = {
      source: 'filesystem',
      applied: false,
      dateFrom: '2024-01-01',
      dateTo: '2024-12-31',
      fileTypes: [],
    };
    const svc = makeService(
      jest.fn().mockResolvedValue({ snippets: [] }),
      jest.fn().mockResolvedValue({ snippets: [] }),
      jest.fn().mockResolvedValue({ snippets: [], questionFilter }),
    );

    const events: FanOutEvent[] = [];
    await new Promise<void>((resolve, reject) => {
      svc
        .fanOutObservable('q')
        .subscribe({ next: (e) => events.push(e), complete: resolve, error: reject });
    });
    expect(events.filter((e) => 'questionFilter' in e)).toEqual([
      expect.objectContaining({ phase: 'agent.filesystem.done', questionFilter }),
    ]);

    expect((await svc.fanOut('q')).questionFilters).toEqual([questionFilter]);
    expect('questionFilters' in (await svc.fanOut('q', { sources: ['jira'] }))).toBe(false);
  });

  it('maps timeout errors to the errors record', async () => {
    const confluence = jest
      .fn()
      .mockRejectedValue(Object.assign(new Error('timeout'), { name: 'TimeoutError' }));
    const jira = jest.fn().mockResolvedValue({ snippets: [] });
    const filesystem = jest.fn().mockResolvedValue({ snippets: [] });
    const svc = makeService(confluence, jira, filesystem);

    const result = await svc.fanOut('q');
    expect(result.errors['confluence']).toMatch(/timeout/);
    expect(result.snippets).toHaveLength(0);
  });
});

describe('GatewayService — the `project` option (a project question)', () => {
  function agents(): { confluence: jest.Mock; jira: jest.Mock; filesystem: jest.Mock } {
    return {
      confluence: jest.fn().mockResolvedValue({ snippets: [snippet('conf-1', 'confluence')] }),
      jira: jest.fn().mockResolvedValue({ snippets: [snippet('jira-1', 'jira')] }),
      filesystem: jest.fn().mockResolvedValue({ snippets: [snippet('fs-0', 'filesystem')] }),
    };
  }

  it('replaces the fan-out: only the project search runs, whatever the sources', async () => {
    const a = agents();
    const svc = makeService(a.confluence, a.jira, a.filesystem);
    const project = jest.fn().mockResolvedValue([snippet('prj-0-3', 'project')]);

    const result = await svc.fanOut('q', { sources: ['confluence', 'jira'], project });

    expect(project).toHaveBeenCalledTimes(1);
    expect(a.confluence).not.toHaveBeenCalled();
    expect(a.jira).not.toHaveBeenCalled();
    expect(a.filesystem).not.toHaveBeenCalled();
    expect(result.snippets.map((s) => s.id)).toEqual(['prj-0-3']);
    expect(Object.keys(result.latencies)).toEqual(['project']);
    expect(result.latencies['project']).not.toBeNull();
    expect(result.errors).toEqual({});
  });

  it('emits agent.project.fetching → agent.project.done', async () => {
    const a = agents();
    const svc = makeService(a.confluence, a.jira, a.filesystem);
    const project = jest.fn().mockResolvedValue([snippet('prj-0-3', 'project')]);

    const events: { phase: string; source: string; count?: number }[] = [];
    await new Promise<void>((resolve, reject) => {
      svc.fanOutObservable('q', { project }).subscribe({
        next: (e) => events.push({ phase: e.phase, source: e.source, count: e.snippets?.length }),
        complete: resolve,
        error: reject,
      });
    });

    expect(events).toEqual([
      { phase: 'agent.project.fetching', source: 'project', count: undefined },
      { phase: 'agent.project.done', source: 'project', count: 1 },
    ]);
  });

  it('a failing search is agent.project.skipped with its message, never a throw', async () => {
    const a = agents();
    const svc = makeService(a.confluence, a.jira, a.filesystem);
    const project = jest.fn().mockRejectedValue(new Error('project_agent_unavailable'));

    const result = await svc.fanOut('q', { project });

    expect(result.snippets).toEqual([]);
    expect(result.latencies).toEqual({ project: null });
    expect(result.errors).toEqual({ project: 'project_agent_unavailable' });
    expect(a.filesystem).not.toHaveBeenCalled();
  });
});

describe('GatewayService — the `conversation` option (the files of a chat, #413)', () => {
  const agents = () => ({
    confluence: jest.fn().mockResolvedValue({ snippets: [snippet('conf-1', 'confluence')] }),
    jira: jest.fn().mockResolvedValue({ snippets: [] }),
    filesystem: jest.fn().mockResolvedValue({ snippets: [] }),
  });

  it('runs next to the agents with agent.conversation.* events', async () => {
    const a = agents();
    const svc = makeService(a.confluence, a.jira, a.filesystem);
    const conversation = jest.fn().mockResolvedValue([snippet('cnv-0-3', 'conversation')]);

    const events: { phase: string; source: string; count?: number }[] = [];
    await new Promise<void>((resolve, reject) => {
      svc.fanOutObservable('q', { sources: ['confluence'], conversation }).subscribe({
        next: (e) => events.push({ phase: e.phase, source: e.source, count: e.snippets?.length }),
        complete: resolve,
        error: reject,
      });
    });

    expect(a.confluence).toHaveBeenCalledTimes(1);
    expect(conversation).toHaveBeenCalledTimes(1);
    expect(events).toEqual(
      expect.arrayContaining([
        { phase: 'agent.conversation.fetching', source: 'conversation', count: undefined },
        { phase: 'agent.conversation.done', source: 'conversation', count: 1 },
        { phase: 'agent.confluence.done', source: 'confluence', count: 1 },
      ]),
    );
  });

  it('runs next to a project search, which still replaces the agents', async () => {
    const a = agents();
    const svc = makeService(a.confluence, a.jira, a.filesystem);
    const project = jest.fn().mockResolvedValue([snippet('prj-0-1', 'project')]);
    const conversation = jest.fn().mockResolvedValue([snippet('cnv-0-3', 'conversation')]);

    const result = await svc.fanOut('q', { sources: ['confluence'], project, conversation });

    expect(a.confluence).not.toHaveBeenCalled();
    expect(result.snippets.map((s) => s.id).sort()).toEqual(['cnv-0-3', 'prj-0-1']);
    expect(Object.keys(result.latencies).sort()).toEqual(['conversation', 'project']);
  });

  it('a failing search is agent.conversation.skipped with its message', async () => {
    const a = agents();
    const svc = makeService(a.confluence, a.jira, a.filesystem);
    const conversation = jest.fn().mockRejectedValue(new Error('project_agent_unavailable'));

    const result = await svc.fanOut('q', { sources: ['confluence'], conversation });

    expect(result.snippets.map((s) => s.id)).toEqual(['conf-1']);
    expect(result.latencies['conversation']).toBeNull();
    expect(result.errors).toEqual({ conversation: 'project_agent_unavailable' });
  });
});

describe('GatewayService: guards on every retrieval (#284)', () => {
  const personal = (id: string, source: Snippet['source']): Snippet => ({
    ...snippet(id, source),
    text: 'Mail jan@example.com',
  });

  function guarded(guards: GuardsService): Promise<{
    snippets: Snippet[];
    errors: Partial<Record<string, string>>;
    originals: Snippet[];
  }> {
    const originals = [
      personal('prj-0-0', 'project'),
      personal('cnv-0-0', 'conversation'),
      personal('inc-0-0', 'incognito'),
    ];
    const agent = personal('jira-1-0', 'jira');
    const byProject = new GatewayService(clients({}), guards).fanOut('q', {
      project: async () => [originals[0]],
      conversation: async () => [originals[1]],
    });
    const byAgent = new GatewayService(
      clients({ jira: jest.fn().mockResolvedValue({ snippets: [agent] }) }),
      guards,
    ).fanOut('q', { incognito: async () => [originals[2]] });
    return Promise.all([byProject, byAgent]).then(([a, b]) => ({
      snippets: [...a.snippets, ...b.snippets],
      errors: { ...a.errors, ...b.errors },
      originals: [...originals, agent],
    }));
  }

  it('redacts the snippets of a project, a chat file, an incognito file and an agent', async () => {
    const out = await guarded(new GuardsService({ ...DEFAULT_GUARDS, pii: { redact: ['email'] } }));
    expect(out.snippets.map((s) => s.source).sort()).toEqual([
      'conversation',
      'incognito',
      'jira',
      'project',
    ]);
    expect(new Set(out.snippets.map((s) => s.text))).toEqual(new Set(['Mail EMAIL-REMOVED']));
    expect(out.errors).toEqual({});
  });

  it('hands on the same objects with the default guards', async () => {
    const out = await guarded(new GuardsService());
    for (const original of out.originals) {
      expect(out.snippets.find((s) => s.id === original.id)).toBe(original);
    }
  });

  it('skips a source whose redaction fails, and only that source', async () => {
    const svc = new GatewayService(
      clients({
        jira: jest.fn().mockResolvedValue({ snippets: [snippet('jira-1-0', 'jira')] }),
        confluence: jest.fn().mockResolvedValue({ snippets: [personal('c-1', 'confluence')] }),
      }),
      new GuardsService(DEFAULT_GUARDS, [
        {
          name: 'broken',
          onError: 'reject',
          apply: (s) => {
            if (s.source === 'confluence') throw new Error(s.text);
            return s;
          },
        },
      ]),
    );
    const out = await svc.fanOut('q');
    expect(out.snippets.map((s) => s.id)).toEqual(['jira-1-0']);
    expect(out.latencies['confluence']).toBeNull();
    expect(out.errors).toEqual({
      confluence: 'the results could not be checked for personal data',
    });
  });
});
