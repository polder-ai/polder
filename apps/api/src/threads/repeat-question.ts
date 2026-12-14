/**
 * Whether a question repeats the previous question of the chat (#420).
 *
 * The previous answer goes to fusion as history (`threadSummary`) so a follow-up can be
 * understood. When the user asks the same question again, they want a fresh answer: a small
 * model given its own earlier answer repeats or contradicts it ("it was named in the earlier
 * version of the answer"), so the summary builders leave the history out for a repeat.
 *
 * A repeat is a question whose words are (almost) the same as the previous question's: the
 * Jaccard overlap of the two word sets, after Unicode normalization and lower-casing, is at least
 * REPEAT_QUESTION_MIN_OVERLAP. Word order, punctuation and case do not count. A question of fewer
 * than REPEAT_QUESTION_MIN_WORDS words is never a repeat: short questions ("and in 2020?") lean
 * on the history, and losing it costs more than an answer that repeats itself.
 *
 * Deterministic, local and cheap: no model, no network.
 */

/**
 * Least share of shared words (Jaccard: shared / all distinct words of both) for a repeat. 0.8
 * takes "How many invoices are there in 2023" asked again with "?" or another word order, and one
 * changed word in a question of nine or more words; it leaves "... in 2023" against "... in 2024"
 * in a shorter question alone. A false repeat only drops the history of a question that is
 * nearly the previous one, which then stands on its own.
 */
export const REPEAT_QUESTION_MIN_OVERLAP = 0.8;

/** Questions with fewer words than this are never a repeat (see the module comment). */
export const REPEAT_QUESTION_MIN_WORDS = 4;

/** The distinct words of `text`: letters and digits, Unicode-normalized and lower-cased. */
function words(text: string): Set<string> {
  return new Set(
    text
      .normalize('NFKC')
      .toLowerCase()
      .match(/[\p{L}\p{N}]+/gu) ?? [],
  );
}

/** True when `question` repeats `previous` (see the module comment); false without `previous`. */
export function isRepeatQuestion(question: string, previous: string | undefined): boolean {
  if (previous === undefined) return false;
  const current = words(question);
  const before = words(previous);
  if (current.size < REPEAT_QUESTION_MIN_WORDS || before.size === 0) return false;
  let shared = 0;
  for (const word of current) if (before.has(word)) shared++;
  return shared / (current.size + before.size - shared) >= REPEAT_QUESTION_MIN_OVERLAP;
}
