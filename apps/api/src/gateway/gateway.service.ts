/**
 * GatewayService — fans out a single question to the enabled agents (ADR 0025;
 * the requested subset) in parallel, returning their merged snippets plus
 * per-agent latency and error metadata. The agents come from AGENT_CLIENTS, one
 * search client per enabled agent, in built-in order.
 *
 * Failure isolation: a single failing agent must not break the response;
 * we use Promise.allSettled and surface the failure as a string in the
 * `errors` map plus a null latency for that source.
 *
 * `fanOutObservable` emits per-agent transition events as they happen
 * (fetching → done | skipped) so that the streaming SSE endpoint can forward
 * them to the client. The synchronous `fanOut` collects the same events for
 * the /api/ask flow.
 *
 * A question about a user's project (AskRequest.projectId, ADR 0017) passes
 * the project search as `options.project`: it then replaces the agent fan-out
 * (no agent is queried, `sources` is ignored) and runs as one retrieval of
 * source `project`, with `agent.project.*` events and the same failure
 * isolation. The search comes from the caller (ProjectsService.searchProject),
 * so this module does not depend on the projects module.
 *
 * A question in an incognito session (ADR 0020) passes the session's search as
 * `options.incognito`: one more retrieval of source `incognito`, next to the
 * agents (not instead of them), with `agent.incognito.*` events.
 *
 * A question in a chat that has files (#413, ADR 0024) passes the search of the
 * chat's project as `options.conversation`: one more retrieval of source
 * `conversation`, with `agent.conversation.*` events, next to the agents or
 * next to `options.project` when that replaces them.
 *
 * One source that hangs does not hold up the answer (#537, `api.sources`). In a question about
 * every source, the first hits of an agent start the extra wait; the agent searches that still
 * run when it ends are aborted and skipped. A source that may still be loading its model is left
 * to its own timeout, and one that timed out for several questions in a row is skipped at once for
 * a while (see source-watch.ts), as long as another agent works. Before any agent has hits, and
 * for picked sources, a project, the chat's files and an incognito session, every search runs until
 * its own timeout.
 *
 * Every retrieval passes the guards (#284, ADR 0028) before its `done` event, so what follows
 * (rerank, the model, the source panel, the stored thread) only ever holds the guarded snippets.
 * When the redaction of personal data fails, the source is skipped like one that did not answer.
 *
 * The files of the chat (`conversation`, or `incognito`) are named like an agent when their search
 * fails: an answer that silently leaves out the file the user just added is as misleading.
 */

import { Inject, Injectable, Logger } from '@nestjs/common';
import { Observable, Subject } from 'rxjs';
import type {
  AgentSource,
  QuestionFilter,
  RetrievalSource,
  Snippet,
  StreamPhase,
} from '@polder-ai/shared-types';

import { combineSignals } from '../common/abort-signals';
import { GuardsService } from '../guards/guards.service';
import { errorSummary } from '../media/error-summary';

import { AGENT_CLIENTS, SOURCE_WAIT } from './gateway.tokens';
import {
  type SearchAttempt,
  type SearchOutcome,
  SOURCE_WAIT_OFF,
  type SourceWaitConfig,
  SourceWatch,
} from './source-watch';
import {
  AgentLateError,
  type AgentSearchClient,
  AgentSearchError,
  type AgentSearchOptions,
  type AgentSearchResult,
  untilAborted,
} from './v1-agent.client';

/**
 * A source whose hits an answer lacks: an agent where something runs or that the user picked, or
 * the files of the chat (`conversation`, `incognito`).
 */
export interface MissingSource {
  id: RetrievalSource;
  /** The display name of an agent's manifest. */
  displayName?: string;
}

export interface FanOutResult {
  snippets: Snippet[];
  latencies: Partial<Record<RetrievalSource, number | null>>;
  errors: Partial<Record<RetrievalSource, string>>;
  /** The question filters the agents searched with (#479); absent when none did. */
  questionFilters?: QuestionFilter[];
  /** The sources whose hits are missing (#537), see MissingSource; absent when none are. */
  missing?: MissingSource[];
}

interface FanOutOptions {
  topK?: number;
  sources?: AgentSource[];
  /** True when the user chose `sources` for this question: then it waits for each of them. */
  picked?: boolean;
  requestId?: string;
  /** Optional abort signal — when triggered, in-flight agent calls are canceled. */
  signal?: AbortSignal;
  /**
   * A user's project search: when set, the only retrieval (source `project`); no agent is
   * queried. It owns its abort signal and must reject with a message that is safe to show:
   * the message becomes the skipped reason and `errors.project`.
   */
  project?: () => Promise<Snippet[]>;
  /**
   * An incognito session's search: an extra retrieval of source `incognito`, next to the
   * agents. The same rules as `project` for its signal and its rejection message.
   */
  incognito?: () => Promise<Snippet[]>;
  /**
   * The search of the files of the chat the question belongs to: an extra retrieval of source
   * `conversation`, next to the agents or to `project`. The same rules as `project` for its
   * signal and its rejection message.
   */
  conversation?: () => Promise<Snippet[]>;
}

/** Single transition event emitted by `fanOutObservable`. */
export interface FanOutEvent {
  source: RetrievalSource;
  phase: StreamPhase;
  /** Wall-clock latency in ms. Present on `done` and `skipped`. */
  latencyMs?: number;
  /** Snippets returned by the agent. Present on `done`. */
  snippets?: Snippet[];
  /** The question filter the agent searched with. Present on `done` when it read one. */
  questionFilter?: QuestionFilter;
  /** Error reason. Present on `skipped`. */
  error?: string;
  /** Present on `skipped` when the answer has to name the source. */
  missing?: MissingSource;
}

/** The agent searches that may be cut off, each with the controller that does it. */
type Cuttable = Map<AgentSource, AbortController>;

/** A project, chat or session search (`invoke`), or the search of an agent (`agent`). */
type SearchTask = { source: RetrievalSource } & (
  { invoke: () => Promise<AgentSearchResult>; agent?: undefined } | { agent: AgentSearchClient }
);

/** What a failed agent search says about the agent; `callerSignal` is the question's own. */
function outcomeOf(err: unknown, callerSignal: AbortSignal | undefined): SearchOutcome {
  if (err instanceof AgentLateError) return 'timeout';
  if (callerSignal?.aborted) return 'cancelled';
  return err instanceof AgentSearchError ? err.kind : 'failed';
}

/** A project, chat or session search as a task: snippets only, those read no question filter. */
function snippetsOnly(search: () => Promise<Snippet[]>): () => Promise<AgentSearchResult> {
  return () => search().then((snippets) => ({ snippets }));
}

@Injectable()
export class GatewayService {
  private readonly logger = new Logger(GatewayService.name);
  private readonly watch: SourceWatch;

  constructor(
    @Inject(AGENT_CLIENTS)
    private readonly agents: ReadonlyMap<AgentSource, AgentSearchClient>,
    /** The default (the default guards) serves hand-built specs. */
    @Inject(GuardsService) private readonly guards: GuardsService = new GuardsService(),
    /** `api.sources`; the default (wait for every source) serves hand-built specs. */
    @Inject(SOURCE_WAIT) private readonly wait: Readonly<SourceWaitConfig> = SOURCE_WAIT_OFF,
  ) {
    this.watch = new SourceWatch(wait);
  }

  async fanOut(question: string, options: FanOutOptions = {}): Promise<FanOutResult> {
    const result: FanOutResult = { snippets: [], latencies: {}, errors: {} };
    await new Promise<void>((resolve) => {
      const sub = this.fanOutObservable(question, options).subscribe({
        next: (evt) => {
          if (evt.phase.endsWith('.done')) {
            if (evt.snippets) result.snippets.push(...evt.snippets);
            if (evt.questionFilter) (result.questionFilters ??= []).push(evt.questionFilter);
            result.latencies[evt.source] = evt.latencyMs ?? null;
          } else if (evt.phase.endsWith('.skipped')) {
            result.latencies[evt.source] = null;
            if (evt.error) result.errors[evt.source] = evt.error;
            if (evt.missing) (result.missing ??= []).push(evt.missing);
          }
        },
        complete: () => {
          sub.unsubscribe();
          resolve();
        },
        error: () => {
          sub.unsubscribe();
          resolve();
        },
      });
    });
    return result;
  }

  /**
   * Streaming variant: emits one event per agent as it transitions through
   * fetching → (done | skipped). Completes once all agents have finished.
   *
   * The optional `signal` is forwarded to every agent client so that an
   * upstream client disconnect (SSE unsubscribe) cancels in-flight calls.
   * With `options.project` the project search replaces the agents; `options.incognito` and
   * `options.conversation` are extra tasks.
   */
  fanOutObservable(question: string, options: FanOutOptions = {}): Observable<FanOutEvent> {
    // A requested source without a client (an agent that is not enabled) is not queried.
    const enabled: AgentSource[] = options.sources ?? [...this.agents.keys()];
    // A project question queries no agent.
    const sourcesSet = new Set<AgentSource>(options.project ? [] : enabled);
    // Only a question about every source may leave a slow one out.
    const everySource = options.picked !== true && options.incognito === undefined;

    const tasks: SearchTask[] = [];
    if (options.project) {
      tasks.push({ source: 'project', invoke: snippetsOnly(options.project) });
    }
    if (options.conversation) {
      tasks.push({ source: 'conversation', invoke: snippetsOnly(options.conversation) });
    }
    if (options.incognito) {
      tasks.push({ source: 'incognito', invoke: snippetsOnly(options.incognito) });
    }
    for (const [source, client] of this.agents) {
      if (sourcesSet.has(source)) {
        tasks.push({ source, agent: client });
      }
    }

    return new Observable<FanOutEvent>((subscriber) => {
      const subject = new Subject<FanOutEvent>();
      const sub = subject.subscribe(subscriber);

      const { extraWaitMs } = this.wait;
      const paused = everySource ? this.pausedAgents(tasks) : new Set<RetrievalSource>();
      const cuttable: Cuttable | null = everySource && extraWaitMs > 0 ? new Map() : null;
      let extraWait: NodeJS.Timeout | undefined;
      const startExtraWait = (): void => {
        if (!cuttable?.size || extraWait !== undefined) return;
        extraWait = setTimeout(() => {
          for (const [source, late] of cuttable) {
            late.abort(new AgentLateError(source, extraWaitMs));
          }
        }, extraWaitMs);
      };
      const search = (t: SearchTask): Promise<AgentSearchResult> => {
        if (!t.agent) return t.invoke();
        if (paused.has(t.source)) {
          return Promise.reject(new Error(`${t.source} is paused after repeated timeouts`));
        }
        return this.searchAgent(t.agent, question, options, cuttable);
      };

      // Emit fetching events synchronously, then kick off the calls.
      const starts = new Map<RetrievalSource, number>();
      const promises = tasks.map((t) => {
        starts.set(t.source, Date.now());
        subject.next({ source: t.source, phase: this.phaseFor(t.source, 'fetching') });
        return search(t)
          .then(({ snippets: retrieved, questionFilter }) => {
            const snippets = this.guards.apply(retrieved, { requestId: options.requestId });
            const latencyMs = Date.now() - (starts.get(t.source) ?? Date.now());
            subject.next({
              source: t.source,
              phase: this.phaseFor(t.source, 'done'),
              latencyMs,
              snippets,
              ...(questionFilter && { questionFilter }),
            });
            if (t.agent && snippets.length > 0) startExtraWait();
          })
          .catch((err: unknown) => {
            const message = err instanceof Error ? err.message : String(err);
            const latencyMs = Date.now() - (starts.get(t.source) ?? Date.now());
            // errorSummary: a SyntaxError of the agent's answer quotes that answer (#397).
            // The pause itself is logged once, in record().
            if (!paused.has(t.source)) {
              this.logger.warn(`agent ${t.source} failed: ${errorSummary(err)}`);
            }
            const missing = this.missingSource(t, options.picked === true);
            subject.next({
              source: t.source,
              phase: this.phaseFor(t.source, 'skipped'),
              latencyMs,
              error: message,
              ...(missing && { missing }),
            });
          });
      });

      Promise.allSettled(promises).then(() => {
        clearTimeout(extraWait);
        subject.complete();
      });

      return () => {
        clearTimeout(extraWait);
        sub.unsubscribe();
      };
    });
  }

  /**
   * The paused agents among `tasks`; none unless another agent of the question is not paused and
   * answered its last search, so that a pause never leaves a question without a working source.
   */
  private pausedAgents(tasks: readonly SearchTask[]): ReadonlySet<RetrievalSource> {
    const agents = tasks.flatMap((t) => (t.agent ? [t.agent.id] : []));
    const paused = new Set(agents.filter((id) => this.watch.isPaused(id)));
    const works = agents.some((id) => !paused.has(id) && this.watch.hasAnsweredLast(id));
    return works ? paused : new Set();
  }

  /**
   * One search of an agent, recorded in the source watch. With `cuttable` it can be aborted when
   * the extra wait ends, unless this may be the agent's first search after a start.
   */
  private async searchAgent(
    client: AgentSearchClient,
    question: string,
    options: FanOutOptions,
    cuttable: Cuttable | null,
  ): Promise<AgentSearchResult> {
    const attempt = this.watch.begin(client.id, question);
    const late = cuttable && !attempt.starting ? new AbortController() : undefined;
    if (late) cuttable?.set(client.id, late);
    const callOptions: AgentSearchOptions = {
      topK: options.topK,
      requestId: options.requestId,
      signal: late ? combineSignals(options.signal, late.signal) : options.signal,
    };
    try {
      const result = await untilAborted(client.search(question, callOptions), late?.signal);
      this.record(attempt, 'answered');
      return result;
    } catch (err) {
      this.record(attempt, outcomeOf(err, options.signal));
      throw err;
    } finally {
      cuttable?.delete(client.id);
    }
  }

  private record(attempt: SearchAttempt, outcome: SearchOutcome): void {
    const change = this.watch.end(attempt, outcome);
    if (change === 'paused') {
      this.logger.warn(
        `agent ${attempt.source}: ${this.wait.pauseAfterTimeouts} or more questions in a row timed ` +
          `out; skipped for ${this.wait.pauseMs} ms (api.sources)`,
      );
    } else if (change === 'resumed') {
      this.logger.log(`agent ${attempt.source}: searched again after a pause`);
    }
  }

  /**
   * The skipped source as the answer names it; undefined for an agent that never ran (not set up)
   * and for a project, whose question has no other source.
   */
  private missingSource(task: SearchTask, picked: boolean): MissingSource | undefined {
    const { agent, source } = task;
    if (!agent) return source === 'project' ? undefined : { id: source };
    if (!picked && !this.watch.hasBeenSeen(agent.id)) return undefined;
    return { id: agent.id, ...(agent.displayName && { displayName: agent.displayName }) };
  }

  private phaseFor(source: RetrievalSource, kind: 'fetching' | 'done' | 'skipped'): StreamPhase {
    return `agent.${source}.${kind}` as StreamPhase;
  }
}
