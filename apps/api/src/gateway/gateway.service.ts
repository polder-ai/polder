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
 * Every retrieval passes the guards (#284, ADR 0028) before its `done` event, so what follows
 * (rerank, the model, the source panel, the stored thread) only ever holds the guarded snippets.
 * When the redaction of personal data fails, the source is skipped like one that did not answer.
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

import { GuardsService } from '../guards/guards.service';
import { errorSummary } from '../media/error-summary';

import { AGENT_CLIENTS } from './gateway.tokens';
import type { AgentSearchClient, AgentSearchResult } from './v1-agent.client';

export interface FanOutResult {
  snippets: Snippet[];
  latencies: Partial<Record<RetrievalSource, number | null>>;
  errors: Partial<Record<RetrievalSource, string>>;
  /** The question filters the agents searched with (#479); absent when none did. */
  questionFilters?: QuestionFilter[];
}

interface FanOutOptions {
  topK?: number;
  sources?: AgentSource[];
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
}

interface AgentTask {
  source: RetrievalSource;
  invoke: () => Promise<AgentSearchResult>;
}

/** A project, chat or session search as a task: snippets only, those read no question filter. */
function snippetsOnly(search: () => Promise<Snippet[]>): () => Promise<AgentSearchResult> {
  return () => search().then((snippets) => ({ snippets }));
}

@Injectable()
export class GatewayService {
  private readonly logger = new Logger(GatewayService.name);

  constructor(
    @Inject(AGENT_CLIENTS)
    private readonly agents: ReadonlyMap<AgentSource, AgentSearchClient>,
    /** The default (the default guards) serves hand-built specs. */
    @Inject(GuardsService) private readonly guards: GuardsService = new GuardsService(),
  ) {}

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
    const callOptions = {
      topK: options.topK,
      requestId: options.requestId,
      signal: options.signal,
    };

    const tasks: AgentTask[] = [];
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
        tasks.push({ source, invoke: () => client.search(question, callOptions) });
      }
    }

    return new Observable<FanOutEvent>((subscriber) => {
      const subject = new Subject<FanOutEvent>();
      const sub = subject.subscribe(subscriber);

      // Emit fetching events synchronously, then kick off the calls.
      const starts = new Map<RetrievalSource, number>();
      const promises = tasks.map((t) => {
        starts.set(t.source, Date.now());
        subject.next({ source: t.source, phase: this.phaseFor(t.source, 'fetching') });
        return t
          .invoke()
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
          })
          .catch((err: unknown) => {
            const message = err instanceof Error ? err.message : String(err);
            const latencyMs = Date.now() - (starts.get(t.source) ?? Date.now());
            // errorSummary: a SyntaxError of the agent's answer quotes that answer (#397).
            this.logger.warn(`agent ${t.source} failed: ${errorSummary(err)}`);
            subject.next({
              source: t.source,
              phase: this.phaseFor(t.source, 'skipped'),
              latencyMs,
              error: message,
            });
          });
      });

      Promise.allSettled(promises).then(() => {
        subject.complete();
      });

      return () => {
        sub.unsubscribe();
      };
    });
  }

  private phaseFor(source: RetrievalSource, kind: 'fetching' | 'done' | 'skipped'): StreamPhase {
    return `agent.${source}.${kind}` as StreamPhase;
  }
}
