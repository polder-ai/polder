/**
 * What the gateway remembers of each agent between questions (#537), so that a source whose
 * searches hang does not hold up every answer:
 *
 *   - whether its next search may be the first after a start (`starting`): that one loads the
 *     embedding model, so the fan-out gives it the full `agents.<id>.timeoutMs`;
 *   - how many searches in a row timed out. At `pauseAfterTimeouts` the source is paused for
 *     `pauseMs`: questions about every source skip it. After that one question searches it again
 *     (the probe) while the others still skip it. An answer ends the pause, a timeout starts it
 *     again. A passing `/healthz` is no answer and changes nothing;
 *   - whether it answered anything since the gateway started (`seen`). Only such a source counts
 *     as missing from an answer: an agent that was never set up is skipped at every question.
 *
 * A cancelled search says nothing about the source: it is no timeout, and a cancelled probe
 * leaves the probe to the next question. Searches that ran at the same time as a counted timeout
 * are not counted again: three users who wait at once are one hang, not three.
 *
 * In memory and per gateway process: a restart forgets it. The clock is monotonic, so a changed
 * system time neither ends nor prolongs a pause.
 *
 * No runtime imports: configuration.ts imports this file, and the TypeORM CLI loads that.
 */

import type { AgentSource } from '@polder-ai/shared-types';

/** `api.sources` in polder.yaml: how long a question about every source waits for one of them. */
export interface SourceWaitConfig {
  /** Milliseconds the other sources get once one has returned hits; 0: until their own timeout. */
  extraWaitMs: number;
  /** Timeouts in a row after which a source is paused; 0: never. */
  pauseAfterTimeouts: number;
  /** Milliseconds a paused source is skipped before one question tries it again. */
  pauseMs: number;
}

export const DEFAULT_SOURCE_WAIT: Readonly<SourceWaitConfig> = {
  extraWaitMs: 30_000,
  pauseAfterTimeouts: 3,
  pauseMs: 300_000,
};

/** Every question waits for every source, as before 0.2.0. */
export const SOURCE_WAIT_OFF: Readonly<SourceWaitConfig> = {
  extraWaitMs: 0,
  pauseAfterTimeouts: 0,
  pauseMs: DEFAULT_SOURCE_WAIT.pauseMs,
};

/**
 * How a search ended: `answered`; `timeout` (the extra wait, the agent's own timeout, or a health
 * check without an answer); `down` (nothing usable at its address); `failed` (it answered with an
 * error); `cancelled` (the caller left).
 */
export type SearchOutcome = 'answered' | 'timeout' | 'down' | 'failed' | 'cancelled';

/** One search between begin() and end(). */
export interface SearchAttempt {
  readonly source: AgentSource;
  readonly startedAt: number;
  /** True for the one search that tries a paused source again. */
  readonly probe: boolean;
  /** True while the source may still have to load its model: the extra wait does not apply. */
  readonly starting: boolean;
}

interface SourceState {
  seen: boolean;
  starting: boolean;
  timeouts: number;
  lastTimeoutAt: number;
  /** When the probe may run; null while the source is not paused. */
  pausedUntil: number | null;
  probing: boolean;
}

export class SourceWatch {
  private readonly states = new Map<AgentSource, SourceState>();

  constructor(
    private readonly config: Readonly<SourceWaitConfig>,
    private readonly now: () => number = () => performance.now(),
  ) {}

  /** True while a question about every source skips this one; false for the probe. */
  isPaused(source: AgentSource): boolean {
    const { pausedUntil, probing } = this.state(source);
    return pausedUntil !== null && (probing || this.now() < pausedUntil);
  }

  /** True once the source answered, failed or timed out: something runs at its address. */
  hasBeenSeen(source: AgentSource): boolean {
    return this.state(source).seen;
  }

  begin(source: AgentSource): SearchAttempt {
    const state = this.state(source);
    const probe = state.pausedUntil !== null && !this.isPaused(source);
    if (probe) state.probing = true;
    return { source, startedAt: this.now(), probe, starting: state.starting };
  }

  /** Records how the search ended; returns `paused` or `resumed` when that changed the pause. */
  end(attempt: SearchAttempt, outcome: SearchOutcome): 'paused' | 'resumed' | null {
    const state = this.state(attempt.source);
    if (attempt.probe) state.probing = false;
    if (outcome === 'cancelled') return null;
    if (outcome !== 'down') state.seen = true;
    if (outcome === 'timeout') return this.timedOut(state, attempt);

    // It answered in time, or it is gone and starts afresh: neither is a hanging search.
    const wasPaused = state.pausedUntil !== null;
    state.timeouts = 0;
    state.pausedUntil = null;
    if (outcome === 'answered') state.starting = false;
    if (outcome === 'down') state.starting = true;
    return wasPaused ? 'resumed' : null;
  }

  private timedOut(state: SourceState, attempt: SearchAttempt): 'paused' | null {
    state.starting = false;
    if (attempt.startedAt < state.lastTimeoutAt) return null;
    state.timeouts += 1;
    state.lastTimeoutAt = this.now();
    const { pauseAfterTimeouts, pauseMs } = this.config;
    if (pauseAfterTimeouts === 0 || state.timeouts < pauseAfterTimeouts) return null;
    state.pausedUntil = this.now() + pauseMs;
    return 'paused';
  }

  private state(source: AgentSource): SourceState {
    let state = this.states.get(source);
    if (!state) {
      state = {
        seen: false,
        starting: true,
        timeouts: 0,
        lastTimeoutAt: -Infinity,
        pausedUntil: null,
        probing: false,
      };
      this.states.set(source, state);
    }
    return state;
  }
}
