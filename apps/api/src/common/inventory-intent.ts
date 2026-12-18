/**
 * Recognizes a question about the documents themselves rather than their content ("geef een
 * lijst van alle documenten", "summarize each document in one sentence"), so a project question
 * can ask fusion to skip its relevance gate (`FusionRequest.inventory`, #455). Such a question
 * scores low against every chunk (no chunk is about "all documents"), so the gate would answer
 * "no information found" although the project holds the documents.
 *
 * Deliberately conservative, because a match lets a question past the gate:
 *
 * - On their own, only phrasings that can only ask about the documents match: "list/overview/
 *   summary of (all) the documents", "lijst/overzicht van (alle) bestanden", "which documents
 *   are there / are in this project / do I have", "welke documenten zitten/staan/heb ik", and
 *   "all (the) documents" / "alle documenten" when no preposition stands before it ("list all
 *   documents", not "what is the deadline in all documents?").
 * - "each/every/elk(e)/ieder(e) document" and "per document" also ask about content ("does each
 *   file mention GDPR?", "wat is de opzegtermijn per document?"), so they match only together
 *   with an overview verb (list, summarize, describe, overview; geef, vat ... samen, beschrijf,
 *   noem, lijst, overzicht) or a unit ("one sentence", "in a line", "één zin").
 *
 * Count questions ("how many documents") are not overviews and keep the gate. A question that
 * merely names a document ("what is the name of the document?", "wat staat er in het
 * contract?") is a content question and keeps it too. Both English and Dutch are recognized
 * whatever the platform `language`, after the same normalization as `assistant-intent.ts` (any
 * case and spacing, typographic apostrophes).
 */

/** A document noun, singular or plural, in English or Dutch. */
const DOCUMENT = String.raw`(?:documents?|files?|documenten|bestand(?:en)?)`;
/** The plural document nouns: "list of the document" is no overview. */
const DOCUMENTS = String.raw`(?:documents|files|documenten|bestanden)`;

/** Word boundaries that also hold next to accented letters (`\b` is ASCII-only). */
const START = String.raw`(?<![\p{L}\p{N}])`;
const END = String.raw`(?![\p{L}\p{N}])`;

/** A whole-word, Unicode-aware, case-sensitive regex (the input is lowercased first). */
function words(alternatives: readonly string[]): RegExp {
  return new RegExp(`${START}(?:${alternatives.join('|')})${END}`, 'u');
}

/** A preposition that turns "all documents" into the scope of a content question. */
const PREPOSITION = String.raw`(?:in|across|from|through|throughout|within|of|over|about|on|for|with|to|among|between|uit|door|van|op|voor|met|naar|bij|onder|tussen|binnen)`;

/** Phrasings that ask about the documents on their own. */
const OVERVIEW_PHRASE = words([
  // English
  String.raw`(?:list|overview|summary|summaries|inventory) of(?: (?:the|all|all the|all of the|my|our|these|those))? ${DOCUMENTS}`,
  String.raw`(?:which|what) ${DOCUMENTS} (?:are (?:there|in)|do (?:i|we) have|have (?:i|we)|does (?:this|the) project (?:have|contain|hold))`,
  // Dutch
  String.raw`(?:lijst|lijstje|overzicht|samenvatting|opsomming) van(?: (?:de|alle|al de|mijn|onze|deze))? ${DOCUMENTS}`,
  String.raw`welke ${DOCUMENTS} (?:zitten|staan|heb ik|hebben we|zijn er|bevat)`,
  // "all (the) documents", unless a preposition makes it the scope of another question.
  String.raw`(?<!${START}${PREPOSITION} )(?:all(?: of)?(?: (?:the|my|our|these|those))?|alle(?: (?:mijn|onze|deze))?|al de) ${DOCUMENTS}`,
]);

/** "each document", "per document": an overview only with an overview verb or a unit. */
const PER_DOCUMENT = words([
  String.raw`(?:every|each)(?: of)?(?: (?:the|my|our|these|those))? ${DOCUMENT}`,
  String.raw`(?:per|for each|for every) ${DOCUMENT}`,
  String.raw`(?:elk|elke|ieder|iedere)(?: van)?(?: (?:de|mijn|onze|deze|die))? ${DOCUMENT}`,
]);

/** A verb or noun that asks for an overview. */
const OVERVIEW_VERB = words([
  String.raw`list|summari[sz]e|describe|overview|summary|summaries`,
  String.raw`geef|beschrijf|noem|lijst|lijstje|overzicht|samenvatting|samenvatten|opsomming`,
  // "vat elk document samen"
  String.raw`vat(?: \S+)* samen`,
]);

/** The size of an answer per document: "in one sentence", "één regel". */
const UNIT = words([
  String.raw`(?:one|a single|1) (?:sentence|line)s?`,
  String.raw`in a (?:sentence|line)`,
  String.raw`(?:één|1) (?:zin|zinnen|regel|regels)`,
  String.raw`(?:in|met) (?:een|één) (?:zin|regel)`,
]);

/** True when `question` asks about the documents as a whole (see the header for what counts). */
export function isInventoryQuestion(question: string): boolean {
  const normalized = question
    .normalize('NFC')
    .toLowerCase()
    .replace(/[\u2018\u2019\u02bc]/gu, "'")
    .replace(/\s+/gu, ' ')
    .trim();
  if (OVERVIEW_PHRASE.test(normalized)) return true;
  return PER_DOCUMENT.test(normalized) && (OVERVIEW_VERB.test(normalized) || UNIT.test(normalized));
}
