/**
 * What the command list needs to know about the services behind it: does an agent answer
 * (`GET /healthz` of the agent contract, ADR 0025, with the manifest's id and contract), and is
 * the answer model loaded (`modelLoaded` in fusion's `GET /healthz`).
 *
 * Each answer is cached per service, never per user, for HEALTH_TTL_MS; a "no" only for
 * HEALTH_FAILURE_TTL_MS, so a service that has just started shows up soon. Callers share one
 * request in flight. A probe waits HEALTH_PROBE_TIMEOUT_MS at most, body included, sends no
 * credential, follows no redirect, and never throws: any failure is a "no". Nothing is logged,
 * because a "no" is only a hint in the menu; a failed question logs its own cause.
 */

import { Inject, Injectable } from '@nestjs/common';
import { isAgentHealth } from '@polder-ai/shared-types';

import { withRequestId } from '../common/request-context';
import type { AgentConfig, FusionConfig } from '../config/configuration';

/** DI token: the `fusion` configuration section. */
export const COMMANDS_FUSION = Symbol('COMMANDS_FUSION');

/** How long a service that answered counts as up, in milliseconds. */
export const HEALTH_TTL_MS = 15_000;
/** How long a failed probe is remembered. */
export const HEALTH_FAILURE_TTL_MS = 5_000;
/** Longest wait for a probe: the menu waits for it. */
export const HEALTH_PROBE_TIMEOUT_MS = 2_000;

@Injectable()
export class CommandHealthService {
  private readonly cache = new Map<string, { up: boolean; expiresAt: number }>();
  private readonly inFlight = new Map<string, Promise<boolean>>();

  constructor(@Inject(COMMANDS_FUSION) private readonly fusion: Pick<FusionConfig, 'endpoint'>) {}

  /** True while `agent` answers and is the agent its manifest describes. */
  agentUp(agent: AgentConfig, requestId?: string): Promise<boolean> {
    return this.cached(`agent:${agent.id}`, async () => {
      const body = await this.probe(agent.endpoint, agent.timeoutMs, requestId);
      return isAgentHealth(body) && body.agent === agent.id && body.contract === agent.contract;
    });
  }

  /** True while fusion answers and its model is loaded. */
  modelLoaded(requestId?: string): Promise<boolean> {
    return this.cached('fusion', async () => {
      const body = await this.probe(this.fusion.endpoint, HEALTH_PROBE_TIMEOUT_MS, requestId);
      return (body as { modelLoaded?: unknown } | null)?.modelLoaded === true;
    });
  }

  private cached(key: string, check: () => Promise<boolean>): Promise<boolean> {
    const known = this.cache.get(key);
    if (known && Date.now() < known.expiresAt) return Promise.resolve(known.up);
    const running = this.inFlight.get(key);
    if (running) return running;
    const request = check()
      .catch(() => false)
      .then((up) => {
        const ttl = up ? HEALTH_TTL_MS : HEALTH_FAILURE_TTL_MS;
        this.cache.set(key, { up, expiresAt: Date.now() + ttl });
        return up;
      })
      .finally(() => this.inFlight.delete(key));
    this.inFlight.set(key, request);
    return request;
  }

  private async probe(
    endpoint: string,
    timeoutMs: number,
    requestId: string | undefined,
  ): Promise<unknown> {
    const res = await fetch(`${endpoint}/healthz`, {
      method: 'GET',
      headers: withRequestId({ accept: 'application/json' }, requestId),
      signal: AbortSignal.timeout(Math.min(timeoutMs, HEALTH_PROBE_TIMEOUT_MS)),
      redirect: 'error',
    });
    if (!res.ok) {
      await res.body?.cancel().catch(() => undefined);
      return null;
    }
    return res.json();
  }
}
