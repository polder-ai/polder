/**
 * Repeated snippets (#531): the same passage in a Word file and its PDF, in two copies of a
 * file, or in a wiki page and its export must not take several of the places rerank keeps.
 *
 * A snippet repeats a better-ranked one only when both its full text and its title without a
 * file extension are equal after Unicode NFC, lower case and collapsed white space. There is no
 * fuzzy match: invoices and contracts look alike on purpose, and a number, a date or a name that
 * differs is the answer. The best-ranked copy stays.
 *
 * Never compared or dropped: the snippets of a project question (`project`), the chat's own
 * files (`conversation`) and the uploads of an incognito session (`incognito`).
 *
 * The dropped snippets are remembered (rememberRepeat, keptCopyId), so the All sources coverage
 * note does not report a document as left out when the model read a copy of its snippet.
 *
 * tools/eval_citations.py counts repeats with the same rule; keep the two in step.
 */

import type { Snippet } from '@polder-ai/shared-types';

/** Sources whose snippets are never compared: the user's own files. */
const UNCOMPARED_SOURCES: ReadonlySet<string> = new Set(['project', 'conversation', 'incognito']);

/** A file extension at the end of a title; it needs a letter, so "release 1.2" keeps its number. */
const EXTENSION = /\.(?=[a-z0-9]*[a-z])[a-z0-9]{1,10}$/;

/**
 * The id of the copy that stayed, per dropped snippet. Keyed by the object the caller passed to
 * rerank, so nothing is added to a snippet that is sent or stored.
 */
const keptCopies = new WeakMap<Snippet, string>();

export interface DropRepeatsResult {
  /** The snippets that go on, in the order of `ranked`. */
  kept: Snippet[];
  /** Each dropped snippet with the id of the better-ranked copy that stays. */
  repeats: { id: string; keptId: string }[];
}

/** Drops from `ranked`, the snippets in rerank order, those that repeat an earlier one. */
export function dropRepeats(ranked: Snippet[]): DropRepeatsResult {
  const firstIds = new Map<string, string>();
  const kept: Snippet[] = [];
  const repeats: DropRepeatsResult['repeats'] = [];
  for (const s of ranked) {
    if (UNCOMPARED_SOURCES.has(s.source)) {
      kept.push(s);
      continue;
    }
    const key = repeatKey(s);
    const keptId = firstIds.get(key);
    if (keptId === undefined) {
      firstIds.set(key, s.id);
      kept.push(s);
    } else {
      repeats.push({ id: s.id, keptId });
    }
  }
  return { kept, repeats };
}

/** Records that `snippet` was dropped as a repeat of the snippet `keptId`. */
export function rememberRepeat(snippet: Snippet, keptId: string): void {
  keptCopies.set(snippet, keptId);
}

/** The id of the copy that stayed when `snippet` was dropped as a repeat, else undefined. */
export function keptCopyId(snippet: Snippet): string | undefined {
  return keptCopies.get(snippet);
}

/** Equal for two snippets exactly when one repeats the other. */
function repeatKey(s: Snippet): string {
  // normalize() leaves no line break, so the separator cannot occur in either part.
  return `${normalize(s.title).replace(EXTENSION, '')}\n${normalize(s.text)}`;
}

function normalize(text: string): string {
  return text.normalize('NFC').toLowerCase().replace(/\s+/g, ' ').trim();
}
