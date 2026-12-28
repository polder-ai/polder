/**
 * The fixed answers the gateway writes itself instead of a model answer (see `AnswerCode` in
 * shared-types), in the platform-wide `language` of `polder.yaml`.
 *
 * - `answerCode` stays the stable signal: the web app shows its own text for a known code. This
 *   text is what API clients read, what the thread stores, and what later turns pass to fusion
 *   as history, so it follows the configured language like fusion's own answers do.
 * - `no_results` is the same sentence as fusion's `fusion.answers.abstain`
 *   (services/fusion/src/polder_fusion/locales/<language>/fusion.yaml), so a thread reads the
 *   same whichever component found nothing. A spec checks that they stay equal.
 * - `identity` names the assistant (`{name}`: the configured `assistant.name`, see
 *   assistant.ts) and says what it does. It refers to the assistant by name only, never by a
 *   pronoun, so it reads right for every configured gender.
 * - The languages are the ones fusion ships a catalog for.
 * - CALCULATION_TEXTS are the sentences around a calculation's figures (#319, ADR 0023): see
 *   chat/calculation-answer.ts, which fills them in. A calculation picks its language itself
 *   (the saved one, else the page's, see CalculationStreamService).
 *
 * No runtime imports: configuration.ts imports this file, and the TypeORM CLI loads that.
 */

import type {
  AnswerCode,
  CalculationNote,
  CalculationOperation,
  CalculationRefusal,
  CalculationRowStatus,
} from '@polder-ai/shared-types';

export const LANGUAGES = ['en', 'nl'] as const;
export type Language = (typeof LANGUAGES)[number];
export const DEFAULT_LANGUAGE: Language = 'en';

/**
 * DI token holding a reader (SettingSource) of the effective `Language`: the runtime setting,
 * else the top-level `language` key.
 */
export const GATEWAY_LANGUAGE = Symbol('GATEWAY_LANGUAGE');

/**
 * DI token holding a reader of the saved `Language`: the runtime setting an admin saved, or
 * undefined while polder.yaml applies. FusionService sends it to fusion only while one is saved.
 */
export const SAVED_LANGUAGE = Symbol('SAVED_LANGUAGE');

const ANSWER_TEXTS: Readonly<Record<Language, Readonly<Record<AnswerCode, string>>>> = {
  en: {
    no_results: 'No information found in the sources.',
    identity: 'My name is {name}. I answer questions from your documents and cite the source.',
  },
  nl: {
    no_results: 'Geen informatie gevonden in de bronnen.',
    identity: 'Ik heet {name}. Ik beantwoord vragen uit je documenten en noem de bron.',
  },
};

/** True when `value` is a language the gateway (and fusion) has texts for. */
export function isLanguage(value: unknown): value is Language {
  return typeof value === 'string' && (LANGUAGES as readonly string[]).includes(value);
}

/**
 * The text of the fixed answer `code` in `language`, with each `{key}` replaced by `vars[key]`
 * in one pass (a value is never scanned for placeholders itself). A placeholder without a value
 * stays as it is.
 */
export function answerText(
  code: AnswerCode,
  language: Language,
  vars: Readonly<Record<string, string>> = {},
): string {
  return ANSWER_TEXTS[language][code].replace(/\{(\w+)\}/g, (placeholder, key: string) =>
    Object.hasOwn(vars, key) ? vars[key] : placeholder,
  );
}

const COVERAGE_TEXTS: Readonly<Record<Language, string>> = {
  en: 'This answer uses {used} of the {total} documents in this project.',
  nl: 'Dit antwoord gebruikt {used} van de {total} documenten in dit project.',
};

/**
 * The note under a project answer that drew on fewer documents than the project holds (#318),
 * as its own paragraph: it is appended to the answer text, after every citation position.
 */
export function coverageText(language: Language, used: number, total: number): string {
  const text = COVERAGE_TEXTS[language]
    .replace('{used}', String(used))
    .replace('{total}', String(total));
  return `\n\n${text}`;
}

/**
 * The note under an answer from All sources when more documents were found than the answer uses
 * (#418): rerank keeps the best `rerank.topKAfterRerank` snippets, and a count or a total from
 * them may be incomplete. How many documents match in all is not known (each agent returns its
 * own top hits only), so the note says "more", not a number. `one` for a single document.
 */
const SOURCES_COVERAGE_TEXTS: Readonly<Record<Language, Readonly<{ one: string; other: string }>>> =
  {
    en: {
      one: 'This answer uses the best-matching document; more documents were found.',
      other: 'This answer uses the {used} best-matching documents; more documents were found.',
    },
    nl: {
      one: 'Dit antwoord gebruikt het best passende document; er zijn meer documenten gevonden.',
      other:
        'Dit antwoord gebruikt de {used} best passende documenten; er zijn meer documenten gevonden.',
    },
  };

/** The note of SOURCES_COVERAGE_TEXTS for `used` documents, as its own paragraph. */
export function sourcesCoverageText(language: Language, used: number): string {
  const texts = SOURCES_COVERAGE_TEXTS[language];
  const text = used === 1 ? texts.one : texts.other.replace('{used}', String(used));
  return `\n\n${text}`;
}

/**
 * The note under an answer that fusion's model stopped at `fusion.maxTokens` (#447): fusion
 * reports `finishReason: 'length'`, and the answer ends mid-sentence. "Calculate" is the name of
 * the composer's Calculate action in the web app (chat.json `calculate`).
 */
const CUT_OFF_TEXTS: Readonly<Record<Language, string>> = {
  en: 'The answer was cut off at the length limit; ask about fewer documents or use Calculate in a project.',
  nl: 'Het antwoord is afgebroken bij de lengtegrens; vraag naar minder documenten of gebruik Berekenen in een project.',
};

/**
 * The note of CUT_OFF_TEXTS, as its own paragraph. It goes right after the model's text, before
 * a coverage note, so it is read next to the broken last line.
 */
export function cutOffText(language: Language): string {
  return `\n\n${CUT_OFF_TEXTS[language]}`;
}

/**
 * The note under an answer that lacks the hits of a source (#537): it did not answer in time,
 * failed, or answered with text the gateway could not redact (ADR 0028). The words fit each case,
 * and one source as well as several.
 */
const MISSING_SOURCES_TEXTS: Readonly<Record<Language, string>> = {
  en: 'Could not use {sources}; this answer may be incomplete, and a count or total may be too low.',
  nl: 'Kon {sources} niet gebruiken; dit antwoord kan onvolledig zijn, en een aantal of totaal kan te laag zijn.',
};

/**
 * The names of the built-in agents, as the web app shows them (common.json `sources`; a spec
 * checks that they stay equal). Any other agent goes by its manifest's display name.
 */
export const SOURCE_NAMES: Readonly<Record<Language, Readonly<Record<string, string>>>> = {
  en: { confluence: 'Confluence', jira: 'Jira', filesystem: 'Files' },
  nl: { confluence: 'Confluence', jira: 'Jira', filesystem: 'Bestanden' },
};

/** The files of the chat, in or outside an incognito session, within the note. */
const CHAT_FILES: Readonly<Record<Language, string>> = {
  en: 'the files of this chat',
  nl: 'de bestanden van deze chat',
};

/** The note of MISSING_SOURCES_TEXTS, as its own paragraph; '' when no source is missing. */
export function missingSourcesText(
  language: Language,
  missing: readonly { id: string; displayName?: string }[] | undefined,
): string {
  if (!missing?.length) return '';
  const own = SOURCE_NAMES[language];
  const names = missing.map(({ id, displayName }) => {
    // Reserved ids (RESERVED_SOURCE_IDS): no agent has them.
    if (id === 'conversation' || id === 'incognito') return CHAT_FILES[language];
    // One line: NOTE_PATTERNS matches the note as a single paragraph.
    return (Object.hasOwn(own, id) ? own[id] : (displayName ?? id)).replace(/\s+/g, ' ');
  });
  const list = new Intl.ListFormat(language, { type: 'conjunction' }).format(names);
  return `\n\n${MISSING_SOURCES_TEXTS[language].replace('{sources}', () => list)}`;
}

/** Each note the gateway appends to an answer, as a pattern for its trailing paragraph. */
const NOTE_PATTERNS: readonly RegExp[] = [
  ...Object.values(COVERAGE_TEXTS),
  ...Object.values(SOURCES_COVERAGE_TEXTS).flatMap((t) => [t.one, t.other]),
  ...Object.values(CUT_OFF_TEXTS),
  ...Object.values(MISSING_SOURCES_TEXTS),
].map(
  (template) =>
    new RegExp(
      `\\n\\n${template
        .replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
        .replace('\\{used\\}', '\\d+')
        .replace('\\{total\\}', '\\d+')
        .replace('\\{sources\\}', '[^\\n]+')}$`,
    ),
);

/**
 * `text` without the trailing notes the gateway appended, in any language: the coverage note
 * (see coverageText and sourcesCoverageText), the cut-off note (see cutOffText) and the note
 * about missing sources (see missingSourcesText), which can all be there. Used where an answer is
 * fed back to the model as history: the notes describe the earlier answer, and the model would
 * repeat them.
 */
export function stripCoverageNote(text: string): string {
  let stripped = text;
  for (;;) {
    const pattern = NOTE_PATTERNS.find((p) => p.test(stripped));
    if (pattern === undefined) return stripped;
    stripped = stripped.replace(pattern, '');
  }
}

/**
 * `text` for comparison, as fusion's `fold_answer` (services/fusion/src/polder_fusion/prompt.py):
 * whitespace collapsed, emphasis, quotes and periods trimmed from both ends, case folded.
 */
export function foldAnswer(text: string): string {
  return text
    .split(/\s+/)
    .filter((word) => word.length > 0)
    .join(' ')
    .replace(/^[ *_"'.]+|[ *_"'.]+$/g, '')
    .toLowerCase();
}

/**
 * True when `text` is an answer that drew on the sources: not empty, and not the fixed "nothing
 * found" sentence, which is also what fusion answers when it finds nothing relevant. Matched the
 * way fusion's `_is_abstain` matches it (#406): folded (see foldAnswer), in `language` or in
 * English, so a model that wrote the sentence in bold, in quotes or in another case gets no
 * coverage or cut-off note either. A decline in other words is not matched here: fusion recognizes
 * it and sends `declined` (#519).
 */
export function isAnswerText(text: string, language: Language): boolean {
  const folded = foldAnswer(text);
  if (folded.length === 0) return false;
  return ![language, DEFAULT_LANGUAGE].some(
    (lang) => folded === foldAnswer(answerText('no_results', lang)),
  );
}

/** The texts of a calculation answer in one language. `{key}` is filled in by fillText. */
export interface CalculationTexts {
  /** The first line of the answer when the agent gave no explanation of its own. */
  heading: string;
  /** A label per operation, for the list under the heading. */
  operations: Readonly<Record<CalculationOperation, string>>;
  /** The label of `change`, naming the first and the last document with a value. */
  changeBetween: string;
  /** More documents than a line names: "{list} and {count} more". */
  moreDocuments: string;
  /** Column headers of the table of values. */
  table: Readonly<{ document: string; value: string; source: string }>;
  /** How many documents gave a value: "Used 12 of 13 documents." */
  coverage: string;
  /**
   * The documents a question about some periods selected (#353): `{n}` of the `{total}`
   * documents in the project, `{documents}` their display names ("and N more").
   */
  selection: string;
  /** The documents that gave none: `{list}` is "name (reason), name (reason)". */
  notUsed: string;
  /** Why a document gave no value. */
  reasons: Readonly<Record<Exclude<CalculationRowStatus, 'used'>, string>>;
  /** Why an operation was left out, under the figures. */
  notes: Readonly<Record<CalculationNote, string>>;
  /**
   * Why the calculation gave no result; the whole answer then, before `firstVersion`.
   * `{item}`, `{total}` (the number of documents) and `{documents}` (their display names,
   * at most three and then "and N more") are filled in.
   */
  refusals: Readonly<Record<CalculationRefusal, string>>;
  /** Under the figures when `{n}` of the `{total}` documents gave no value; `one` for n = 1. */
  incomplete: Readonly<{ one: string; many: string }>;
  /** The note that ends every calculation answer, refusals included. */
  firstVersion: string;
  /** `item` when the request named none. */
  unnamedItem: string;
}

export const CALCULATION_TEXTS: Readonly<Record<Language, CalculationTexts>> = {
  en: {
    heading: 'Calculated for {item}:',
    operations: {
      average: 'Average',
      sum: 'Total',
      min: 'Lowest',
      max: 'Highest',
      change: 'Change',
    },
    changeBetween: 'Change from {from} to {to}',
    moreDocuments: '{list} and {count} more',
    table: { document: 'Document', value: 'Value', source: 'Source' },
    coverage: 'Used {used} of {total} documents.',
    selection:
      'Calculated over the periods the question names: {n} of the {total} documents in this ' +
      'project ({documents}).',
    notUsed: 'Not used: {list}.',
    reasons: {
      not_found: 'no value found',
      ambiguous: 'more than one possible value',
      ambiguous_number: 'the number can be read in two ways',
      currency_unknown: 'no currency, where the others have one',
      unit_unknown: 'no clear unit: missing, or a price for more than one',
      scaled: 'the value is in thousands or millions',
      unsupported_type: 'this file type is not read for calculations yet',
      unreadable: 'could not be read',
      truncated: 'too large to read in full',
      not_ready: 'not processed yet',
      not_selected: 'not in the periods the question names',
      period_unknown: 'its name does not tell whether it is in the periods the question names',
    },
    notes: {
      change_order_unclear:
        'The change is not calculated: the names of the documents do not put them in one ' +
        'order of periods or dates.',
      change_needs_two_values:
        'The change is not calculated: fewer than two documents give a value.',
    },
    refusals: {
      request_unclear:
        'I could not tell from the question what to calculate. Name the item and the ' +
        'calculation, for example: "What is the average price of item X?"',
      mixed_currency:
        'The documents give {item} in different currencies, so I did not calculate a result.',
      mixed_unit: 'The documents give {item} in different units, so I did not calculate a result.',
      no_values: 'None of the {total} documents in this project gives a value for {item}.',
      measure_missing:
        'The documents give more than one figure for {item}, and the question does not say ' +
        'which one to calculate. Name the figure, for example: "What is the average price of ' +
        '{item}?"',
      period_unsupported:
        'The question may be about only some of the periods, and I could not tell which. Name ' +
        'them as months, quarters, years or periods, for example "in March 2026", "in Q3", ' +
        '"from period 3 to 5" or "in the first six periods", or ask without limiting the ' +
        'periods to use every document in this project: {documents}.',
      period_no_match:
        'None of the documents in this project is from the periods the question names, as far ' +
        'as their names tell: {documents}. A document counts for a period when its name holds ' +
        'that period or date, such as "Period 3" or "2026-03".',
      too_many_documents:
        'This project holds {total} documents, more than one calculation can read. Make a ' +
        'project with fewer documents for the calculation.',
      change_order_unclear:
        'I can calculate the change only when the names of the documents put them in one ' +
        'order of periods or dates, such as "Period 3" or "2026-01". Rename them, or ask for ' +
        'the average, total, lowest or highest instead.',
      change_needs_two_values:
        'Fewer than two documents give a value for {item}, so there is no change to calculate.',
    },
    incomplete: {
      one: 'This result is incomplete: {n} of {total} documents is not counted (see below).',
      many: 'This result is incomplete: {n} of {total} documents are not counted (see below).',
    },
    firstVersion:
      'Calculations are a first version and the result can be incomplete: not every layout can ' +
      'be read yet, and a selection of ' +
      'periods relies on the periods and dates in the document names. Check the figures ' +
      'against the sources.',
    unnamedItem: 'the item',
  },
  nl: {
    heading: 'Berekend voor {item}:',
    operations: {
      average: 'Gemiddelde',
      sum: 'Totaal',
      min: 'Laagste',
      max: 'Hoogste',
      change: 'Verandering',
    },
    changeBetween: 'Verandering van {from} tot {to}',
    moreDocuments: '{list} en nog {count}',
    table: { document: 'Document', value: 'Waarde', source: 'Bron' },
    coverage: '{used} van {total} documenten gebruikt.',
    selection:
      'Berekend over de perioden die de vraag noemt: {n} van de {total} documenten in dit ' +
      'project ({documents}).',
    notUsed: 'Niet gebruikt: {list}.',
    reasons: {
      not_found: 'geen waarde gevonden',
      ambiguous: 'meer dan één mogelijke waarde',
      ambiguous_number: 'het getal is op twee manieren te lezen',
      currency_unknown: 'geen valuta, waar de andere er een hebben',
      unit_unknown: 'geen duidelijke eenheid: ontbreekt, of een prijs voor meer dan één',
      scaled: 'de waarde staat in duizenden of miljoenen',
      unsupported_type: 'dit bestandstype wordt nog niet gelezen voor berekeningen',
      unreadable: 'kon niet worden gelezen',
      truncated: 'te groot om helemaal te lezen',
      not_ready: 'nog niet verwerkt',
      not_selected: 'niet in de perioden die de vraag noemt',
      period_unknown: 'de naam zegt niet of het in de perioden valt die de vraag noemt',
    },
    notes: {
      change_order_unclear:
        'De verandering is niet berekend: de namen van de documenten zetten ze niet in één ' +
        'volgorde van perioden of datums.',
      change_needs_two_values:
        'De verandering is niet berekend: minder dan twee documenten geven een waarde.',
    },
    refusals: {
      request_unclear:
        'Uit de vraag kon ik niet opmaken wat ik moet berekenen. Noem het artikel en de ' +
        'berekening, bijvoorbeeld: "Wat is de gemiddelde prijs van artikel X?"',
      mixed_currency:
        'De documenten geven {item} in verschillende valuta, dus ik heb geen uitkomst berekend.',
      mixed_unit:
        'De documenten geven {item} in verschillende eenheden, dus ik heb geen uitkomst berekend.',
      no_values: 'Geen van de {total} documenten in dit project geeft een waarde voor {item}.',
      measure_missing:
        'De documenten geven meer dan één getal voor {item}, en de vraag zegt niet welk ik moet ' +
        'berekenen. Noem het getal, bijvoorbeeld: "Wat is de gemiddelde prijs van {item}?"',
      period_unsupported:
        'De vraag gaat misschien over een deel van de perioden, en ik kon niet opmaken welke. ' +
        'Noem ze als maanden, kwartalen, jaren of perioden, bijvoorbeeld "in maart 2026", ' +
        '"in Q3", "van periode 3 t/m 5" of "in de eerste zes periodes", of stel de vraag ' +
        'zonder de perioden te beperken om elk document in dit project te gebruiken: ' +
        '{documents}.',
      period_no_match:
        'Geen van de documenten in dit project is uit de perioden die de vraag noemt, voor ' +
        'zover hun namen dat zeggen: {documents}. Een document telt voor een periode als zijn ' +
        'naam die periode of datum bevat, zoals "Periode 3" of "2026-03".',
      too_many_documents:
        'Dit project bevat {total} documenten, meer dan één berekening kan lezen. Maak voor de ' +
        'berekening een project met minder documenten.',
      change_order_unclear:
        'De verandering kan ik alleen berekenen als de namen van de documenten ze in één ' +
        'volgorde van perioden of datums zetten, zoals "Periode 3" of "2026-01". Geef ze ' +
        'zulke namen, of vraag naar het gemiddelde, totaal, laagste of hoogste.',
      change_needs_two_values:
        'Minder dan twee documenten geven een waarde voor {item}, dus er is geen verandering ' +
        'te berekenen.',
    },
    incomplete: {
      one: 'Deze uitkomst is onvolledig: {n} van de {total} documenten telt niet mee (zie hieronder).',
      many: 'Deze uitkomst is onvolledig: {n} van de {total} documenten tellen niet mee (zie hieronder).',
    },
    firstVersion:
      'Rekenen is een eerste versie en de uitkomst kan onvolledig zijn: nog niet elke opmaak ' +
      'kan worden gelezen en ' +
      'een keuze van perioden gaat uit van de perioden en datums in de namen van de ' +
      'documenten. Controleer de getallen in de bronnen.',
    unnamedItem: 'het artikel',
  },
};

/**
 * `template` with each `{key}` replaced by `vars[key]` in one pass (a value is never scanned for
 * placeholders itself); a placeholder without a value stays as it is.
 */
export function fillText(template: string, vars: Readonly<Record<string, string>>): string {
  return template.replace(/\{(\w+)\}/g, (placeholder, key: string) =>
    Object.hasOwn(vars, key) ? vars[key] : placeholder,
  );
}
