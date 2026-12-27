/**
 * What an administrator may see of a rated answer, and whether they may see it at all (#299,
 * ADR 0031).
 *
 * `feedbackSnapshot` is the one place that decides what may be shared. It fails closed: null
 * unless the stored rows show that the answer came from shared sources only. Private are:
 *
 *   - an answer to a question asked of a project, a calculation (always over a project) or the
 *     chat's own files, or whose options are not recorded (migration 000017) or do not parse;
 *   - an answer with a snippet of anything but an agent (`project`, `conversation`), or with a
 *     citation whose snippet is gone (the snippets of a deleted project are purged);
 *   - an answer given after its chat got files, whatever it cites: the question may be about them.
 *
 * Incognito answers are never stored, so they cannot be rated.
 */

import {
  type AgentSource,
  type Citation,
  RESERVED_SOURCE_IDS,
  type Snippet,
  type StoredAsk,
} from '@polder-ai/shared-types';

import type { MessageEntity } from '../persistence/entities/message.entity';

/** The columns the decision reads. */
export type RatedRow = Pick<
  MessageEntity,
  'id' | 'role' | 'content' | 'ask' | 'citations' | 'snippets' | 'createdAt'
>;

/** Stored with a shared rating: all an administrator gets to see besides the rating. */
export interface FeedbackSnapshot {
  question: string;
  /** Titles of the cited documents, each once. */
  citedTitles: string[];
  /** The agents they came from. */
  sources: AgentSource[];
  /** The agents the user picked for the question; empty when none were. */
  picks: AgentSource[];
}

/**
 * The snapshot of the answer `answerId` among `rows` (its thread, oldest first), or null when it
 * is private. `filesSince`: when the chat got its own files (epoch ms), null when it has none.
 */
export function feedbackSnapshot(
  rows: readonly RatedRow[],
  answerId: string,
  filesSince: number | null,
): FeedbackSnapshot | null {
  const at = rows.findIndex((row) => row.id === answerId);
  const answer = rows[at];
  if (answer?.role !== 'assistant') return null;
  if (filesSince !== null && filesSince <= answer.createdAt) return null;

  // Two questions in a row (one was stopped, or two tabs asked at once): the answer is taken to
  // be of the last one, and all of them must be free to share.
  const questions: { content: string; ask: StoredAsk }[] = [];
  for (let i = at - 1; i >= 0 && rows[i].role === 'user'; i--) {
    const ask = sharedAsk(rows[i].ask);
    if (ask === null) return null;
    questions.push({ content: rows[i].content, ask });
  }
  const [question] = questions;
  if (question === undefined) return null;

  const snippets = parseList<Snippet>(answer.snippets);
  const citations = parseList<Citation>(answer.citations);
  if (snippets === null || citations === null) return null;
  if (!snippets.every((s) => typeof s?.source === 'string' && isAgent(s.source))) return null;

  const byId = new Map(snippets.map((s) => [s.id, s]));
  const cited: Snippet[] = [];
  for (const citation of citations) {
    const snippet = byId.get(citation?.snippetId);
    if (snippet === undefined) return null;
    cited.push(snippet);
  }
  return {
    question: question.content,
    citedTitles: unique(cited.map((s) => s.title)),
    sources: unique(cited.map((s) => s.source)),
    picks: unique(question.ask.picks ?? []),
  };
}

/** The snapshot a row holds, or null when it holds none. */
export function parseSnapshot(raw: string): FeedbackSnapshot | null {
  try {
    const value = JSON.parse(raw) as FeedbackSnapshot | null;
    return typeof value?.question === 'string' &&
      [value.citedTitles, value.sources, value.picks].every(Array.isArray)
      ? value
      : null;
  } catch {
    return null;
  }
}

/** The options of a question that searched shared sources only, else null. */
function sharedAsk(raw: string): StoredAsk | null {
  if (raw === '') return {};
  let value: unknown;
  try {
    value = JSON.parse(raw);
  } catch {
    return null;
  }
  if (typeof value !== 'object' || value === null) return null;
  // Picks are the only option an answer from shared sources can have; anything else, also one a
  // later version adds, is private.
  if (Object.keys(value).some((key) => key !== 'picks')) return null;
  const picks = (value as StoredAsk).picks ?? [];
  if (!Array.isArray(picks) || !picks.every((p) => typeof p === 'string' && isAgent(p))) {
    return null;
  }
  return { picks };
}

function isAgent(source: string): boolean {
  return !(RESERVED_SOURCE_IDS as readonly string[]).includes(source);
}

/** The list a JSON column holds ('' is empty), or null when it is corrupt. */
function parseList<T>(raw: string): T[] | null {
  if (raw === '') return [];
  try {
    const value: unknown = JSON.parse(raw);
    return Array.isArray(value) ? (value as T[]) : null;
  } catch {
    return null;
  }
}

function unique(values: readonly string[]): string[] {
  return [...new Set(values)];
}
