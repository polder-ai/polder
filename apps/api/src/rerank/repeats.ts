/**
 * Repeated snippets (#531): the same passage in a Word file and its PDF, in two copies of a
 * file, or in a wiki page and its export must not take several of the places rerank keeps.
 *
 * A snippet repeats a better-ranked one only when both its full text and its title without a
 * document extension are equal after Unicode NFC and collapsed white space; the title also in
 * lower case (not the text: 5 mW is not 5 MW). There is no fuzzy match: invoices and contracts
 * look alike on purpose, and a number, a date or a name that differs is the answer. The
 * best-ranked copy stays.
 *
 * Both stay when something else sets them apart: a modification or creation day that both have
 * and that differs, another number in the folder path (2024/Contract.docx and
 * 2025/Contract.docx), or an image that only the lower-ranked one has.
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

/**
 * A document's file extension at the end of a title. A list, because other endings are part of
 * the name: "Contract J.Jansen", "Release 1.2b", "Invoice 2025.Q1".
 */
const EXTENSION =
  /\.(?:pdf|docx?|docm|xlsx?|xlsm|pptx?|odt|ods|odp|rtf|txt|md|markdown|html?|csv|json|xml)$/;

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
  const keptByKey = new Map<string, Snippet[]>();
  const kept: Snippet[] = [];
  const repeats: DropRepeatsResult['repeats'] = [];
  for (const s of ranked) {
    if (UNCOMPARED_SOURCES.has(s.source)) {
      kept.push(s);
      continue;
    }
    const key = repeatKey(s);
    const alike = keptByKey.get(key) ?? [];
    const copy = alike.find((other) => !differs(s, other));
    if (copy === undefined) {
      keptByKey.set(key, [...alike, s]);
      kept.push(s);
    } else {
      repeats.push({ id: s.id, keptId: copy.id });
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

/** Equal for two snippets with the same title and text; see differs() for the rest. */
function repeatKey(s: Snippet): string {
  // normalize() leaves no line break, so the separator cannot occur in either part.
  return `${normalize(s.title).toLowerCase().replace(EXTENSION, '')}\n${normalize(s.text)}`;
}

function normalize(text: string): string {
  return text.normalize('NFC').replace(/\s+/g, ' ').trim();
}

/** Whether `s` has something its equal `kept` lacks, or comes from another document version. */
function differs(s: Snippet, kept: Snippet): boolean {
  for (const key of ['modified_at', 'created_at']) {
    const [day, keptDay] = [s.metadata[key], kept.metadata[key]];
    if (day != null && keptDay != null && day !== keptDay) return true;
  }
  const [numbers, keptNumbers] = [folderNumbers(s), folderNumbers(kept)];
  if (numbers !== null && keptNumbers !== null && numbers !== keptNumbers) return true;
  const keptImages = new Set(kept.images?.map((image) => image.id));
  return s.images?.some((image) => !keptImages.has(image.id)) ?? false;
}

/** The numbers in the folders above the document, in order; null when the path is not known. */
function folderNumbers(s: Snippet): string | null {
  const path = s.metadata['path'];
  if (typeof path !== 'string') return null;
  const folders = path.split(/[\\/]/).slice(0, -1);
  return (folders.join('/').match(/\d+/g) ?? []).join(' ');
}
