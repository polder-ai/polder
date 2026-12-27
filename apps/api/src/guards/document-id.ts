/**
 * Which document a snippet came from, for a log line of the guards (#284): an id that names no
 * title and no path. An administrator finds the document with it (docs/security.md).
 */

import { createHash } from 'node:crypto';
import type { Snippet } from '@polder-ai/shared-types';

/**
 * `document.id` of the agent contract, per snippet of an agent. Kept next to the snippet: the hash
 * of a path would let a reader of the answer check a guess at a name that was redacted.
 */
const agentIds = new WeakMap<Snippet, string>();

/** The form the agents of Polder use: a prefix and a sha256. */
const OPAQUE_ID = /^[a-z][a-z0-9_-]{0,31}:[0-9a-f]{64}$/;

export function rememberDocumentId(snippet: Snippet, id: string): void {
  agentIds.set(snippet, id);
}

/**
 * The id to log, or undefined when there is none. Another agent may use a path as its id, so an id
 * of another form is hashed. A file of an incognito chat has none: nothing of it is kept that an
 * administrator could look up.
 */
export function loggedDocumentId(snippet: Snippet): string | undefined {
  const agentId = agentIds.get(snippet);
  if (agentId !== undefined) {
    return OPAQUE_ID.test(agentId)
      ? agentId
      : `sha256:${createHash('sha256').update(agentId, 'utf8').digest('hex')}`;
  }
  const own = snippet.metadata['documentId'];
  return typeof own === 'string' ? own : undefined;
}
