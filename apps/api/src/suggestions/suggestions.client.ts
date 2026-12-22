/**
 * Client of an agent's loopback `GET /v1/topics` (contract v1, ADR 0025, "Topics"), for the
 * example questions on the start screen. The base URL is the agent's `agents.<id>.endpoint`. The
 * route takes no credential, so none is sent; redirects are refused (`redirect: 'error'`).
 *
 * The timeout is that agent's `timeoutMs`, capped at TOPICS_TIMEOUT_CAP_MS, and covers the body
 * too: that setting is sized for a search, and the start screen must not wait for a slow agent.
 * A body above TOPICS_MAX_BYTES is refused while it streams in.
 *
 * Returns the raw entries of `topics` as `unknown`; SuggestionsService checks each one. Every
 * failure is a TopicsAgentError, whose message holds a status code at most, never text from the
 * agent.
 */

import { Injectable } from '@nestjs/common';

import { withRequestId } from '../common/request-context';
import type { AgentConfig } from '../config/configuration';

/** Longest wait for `GET /v1/topics`, body included. */
export const TOPICS_TIMEOUT_CAP_MS = 3_000;

/** Largest `GET /v1/topics` body the gateway reads: room for thousands of topics. */
export const TOPICS_MAX_BYTES = 1024 * 1024;

/** The agent gave no topics: unreachable, too slow, not a 2xx, or not the contract's body. */
export class TopicsAgentError extends Error {
  constructor(reason: string) {
    super(reason);
    this.name = 'TopicsAgentError';
  }
}

async function discard(res: Response): Promise<void> {
  try {
    await res.body?.cancel();
  } catch {
    // Nothing to release.
  }
}

/** The body as text; TopicsAgentError above `maxBytes`, which also cancels the download. */
async function readCapped(res: Response, maxBytes: number): Promise<string> {
  if (res.body === null) return '';
  const reader = res.body.getReader();
  const chunks: Uint8Array[] = [];
  let size = 0;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    size += value.byteLength;
    if (size > maxBytes) {
      await reader.cancel().catch(() => undefined);
      throw new TopicsAgentError('the body is too large');
    }
    chunks.push(value);
  }
  return Buffer.concat(chunks).toString('utf8');
}

@Injectable()
export class SuggestionsClient {
  /** `GET /v1/topics`: the unchecked entries of `topics`. */
  async topics(agent: AgentConfig, options: { requestId?: string } = {}): Promise<unknown[]> {
    let res: Response;
    try {
      res = await fetch(`${agent.endpoint}/v1/topics`, {
        method: 'GET',
        headers: withRequestId({ accept: 'application/json' }, options.requestId),
        signal: AbortSignal.timeout(Math.min(agent.timeoutMs, TOPICS_TIMEOUT_CAP_MS)),
        redirect: 'error',
      });
    } catch {
      throw new TopicsAgentError('unreachable');
    }
    if (!res.ok) {
      await discard(res);
      throw new TopicsAgentError(`HTTP ${res.status}`);
    }
    let text: string;
    try {
      text = await readCapped(res, TOPICS_MAX_BYTES);
    } catch (err) {
      // A timeout or a lost connection while the body streams in is still "unreachable".
      throw err instanceof TopicsAgentError ? err : new TopicsAgentError('unreachable');
    }
    let body: unknown;
    try {
      body = JSON.parse(text);
    } catch {
      // The SyntaxError quotes the body, so it goes no further.
      throw new TopicsAgentError('the body is not JSON');
    }
    const topics = (body as { topics?: unknown } | null)?.topics;
    if (!Array.isArray(topics)) throw new TopicsAgentError('the body has no list of topics');
    return topics;
  }
}
