/**
 * What an administrator may see of a rated answer, and whether they may see it at all (#299,
 * ADR 0031).
 *
 * `feedbackSnapshots` is the one place that decides what may be shared. It fails closed: none
 * unless the stored rows show that the answer came from shared sources only. Private are:
 *
 *   - an answer to a question asked of a project, a calculation (always over a project) or the
 *     chat's own files, or whose options are not recorded (migration 000017) or do not parse;
 *   - an answer with a snippet of anything but an agent (`project`, `conversation`), or with a
 *     citation whose snippet is gone (the snippets of a deleted project are purged);
 *   - an answer given after its chat got files, whatever it cites: the question may be about them;
 *   - every answer after a private one or a private question in the same chat, for the same reason.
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
 * Per answer that may be shared its snapshot, by message id; an answer without one is private.
 * `rows` is the whole chat, oldest first. `filesSince`: when the chat got its own files (epoch ms),
 * null when it has none.
 *
 * The first private turn ends it: a follow-up question can repeat what a private answer said.
 */
export function feedbackSnapshots(
  rows: readonly RatedRow[],
  filesSince: number | null,
): ReadonlyMap<string, FeedbackSnapshot> {
  const snapshots = new Map<string, FeedbackSnapshot>();
  // Two questions in a row (one was stopped, or two tabs asked at once): the answer is taken to
  // be of the last one.
  let question: { content: string; picks: AgentSource[] } | null = null;
  for (const row of rows) {
    if (row.role === 'user') {
      const ask = sharedAsk(row.ask);
      if (ask === null) break;
      question = { content: row.content, picks: unique(ask.picks ?? []) };
      continue;
    }
    if (row.role === 'assistant') {
      if (filesSince !== null && filesSince <= row.createdAt) break;
      const cited = sharedCitations(row);
      if (cited === null) break;
      if (question !== null) {
        snapshots.set(row.id, {
          question: question.content,
          citedTitles: unique(cited.map((s) => s.title)),
          sources: unique(cited.map((s) => s.source)),
          picks: question.picks,
        });
      }
    }
    question = null;
  }
  return snapshots;
}

/** The snippets an answer cites, or null when one of its snippets is private or unknown. */
function sharedCitations(answer: RatedRow): Snippet[] | null {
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
  return cited;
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
