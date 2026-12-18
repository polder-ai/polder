/**
 * Client of an agent's loopback `GET /v1/status` (issue #225; contract v1, ADR 0025), for the
 * index status. The agent is the one enabled agent that declares the `index-status` capability
 * (index-status.module.ts); the base URL is its `agents.<id>.endpoint`. The route takes no
 * credential, so none is sent; redirects are refused (`redirect: 'error'`).
 *
 * The timeout is that agent's `timeoutMs`, capped at STATUS_TIMEOUT_CAP_MS: that setting is
 * sized for a search, and the web app polls this route every two seconds.
 *
 * Returns the parsed JSON body as `unknown`; IndexStatusService checks its shape. Errors:
 *   - connection refused, timeout, abort, or HTTP 503: IndexAgentUnavailableError;
 *   - any other non-2xx, or a body that is not JSON: IndexAgentResponseError.
 * The error messages hold a status code at most, never a path or text from the agent.
 */

import { Inject, Injectable } from '@nestjs/common';

import { withRequestId } from '../common/request-context';
import type { AgentEndpointConfig } from '../config/configuration';

/**
 * DI token: the agent with the `index-status` capability (AgentEndpointConfig), or null when no
 * enabled agent, or more than one, declares it.
 */
export const INDEX_STATUS_AGENT_CONFIG = Symbol('INDEX_STATUS_AGENT_CONFIG');

/**
 * Longest wait for `GET /v1/status`, as for the projects status (projects.client.ts): a poll must
 * not wait out a search-sized timeout.
 */
export const STATUS_TIMEOUT_CAP_MS = 5_000;

/** The agent cannot be reached, or answered 503. */
export class IndexAgentUnavailableError extends Error {
  constructor(reason: string) {
    super(`filesystem agent status unavailable: ${reason}`);
    this.name = 'IndexAgentUnavailableError';
  }
}

/** The agent answered, but not with a 2xx JSON body. */
export class IndexAgentResponseError extends Error {
  constructor(reason: string) {
    super(`filesystem agent status: ${reason}`);
    this.name = 'IndexAgentResponseError';
  }
}

function isNetworkError(err: unknown): boolean {
  // As projects.client.ts: connection refused/DNS is `TypeError: fetch failed`; timeouts and
  // aborts a DOMException named TimeoutError or AbortError. Checked by name across realms.
  if (typeof err !== 'object' || err === null) return false;
  const { name, message } = err as { name?: unknown; message?: unknown };
  if (name === 'AbortError' || name === 'TimeoutError') return true;
  return name === 'TypeError' && typeof message === 'string' && /fetch failed/i.test(message);
}

async function discard(res: Response): Promise<void> {
  try {
    await res.body?.cancel();
  } catch {
    // Nothing to release.
  }
}

@Injectable()
export class IndexStatusClient {
  constructor(
    @Inject(INDEX_STATUS_AGENT_CONFIG) private readonly config: AgentEndpointConfig | null,
  ) {}

  /** `GET /v1/status`: the parsed JSON body. */
  async status(options: { requestId?: string } = {}): Promise<unknown> {
    if (this.config === null) throw new IndexAgentUnavailableError('not enabled');
    const agent = this.config;
    let res: Response;
    try {
      res = await fetch(`${agent.endpoint}/v1/status`, {
        method: 'GET',
        headers: withRequestId({ accept: 'application/json' }, options.requestId),
        signal: AbortSignal.timeout(Math.min(agent.timeoutMs, STATUS_TIMEOUT_CAP_MS)),
        redirect: 'error',
      });
    } catch (err) {
      if (isNetworkError(err)) throw new IndexAgentUnavailableError('unreachable');
      throw err;
    }
    if (res.status === 503) {
      await discard(res);
      throw new IndexAgentUnavailableError('HTTP 503');
    }
    if (!res.ok) {
      await discard(res);
      throw new IndexAgentResponseError(`HTTP ${res.status}`);
    }
    try {
      return await res.json();
    } catch (err) {
      // A timeout while the body streams in is still "unreachable".
      if (isNetworkError(err)) throw new IndexAgentUnavailableError('unreachable');
      throw new IndexAgentResponseError('the body is not JSON');
    }
  }
}
