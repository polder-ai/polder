/**
 * Recognizes a question about the assistant itself ("what is your name?", "wie ben je?"), so the
 * gateway can answer it with the configured name (`answerCode: 'identity'`) before retrieval.
 * With no snippets the gateway would answer `no_results` and never ask the model, so a prompt
 * instruction alone cannot answer it.
 *
 * Deliberately conservative: the WHOLE question must be one of a few English and Dutch
 * phrasings, optionally after a greeting ("hi", "hallo") and with any case, spacing and closing
 * punctuation. A question that merely contains such words ("what is the name of the policy?",
 * "hoe heet het document?", "who are your suppliers?") goes to retrieval as usual; fusion's
 * prompt covers the phrasings missed here. Both languages are recognized whatever the platform
 * `language`; the answer is written in the platform language.
 */

/** Optional greeting before the question: "hi", "hello, ", "hallo!" and the like. */
const GREETING = String.raw`(?:(?:hi|hello|hey|hoi|hallo|dag)[,!.]?\s+)?`;

/** The recognized questions, after normalization (lowercase, single spaces, no end mark). */
const QUESTIONS = [
  // English
  String.raw`what(?: is|'s|s) your name`,
  String.raw`who are you`,
  String.raw`what are you called`,
  // Dutch
  String.raw`hoe heet (?:je|jij|u)`,
  String.raw`wie (?:ben je|ben jij|bent u)`,
  String.raw`wat is (?:je|jouw|uw) naam`,
];

const IDENTITY_QUESTION = new RegExp(`^${GREETING}(?:${QUESTIONS.join('|')})$`, 'u');

/** Longer input is never one of the phrasings above; skip the normalization work. */
const MAX_LENGTH = 64;

/** True when `question` asks who the assistant is (see the header for what counts). */
export function isAssistantIdentityQuestion(question: string): boolean {
  if (question.length > MAX_LENGTH) return false;
  const normalized = question
    .normalize('NFC')
    .toLowerCase()
    .replace(/[\u2018\u2019\u02bc]/gu, "'")
    .replace(/\s+/gu, ' ')
    .trim()
    .replace(/[\s?!.]+$/u, '')
    .trim();
  return IDENTITY_QUESTION.test(normalized);
}
