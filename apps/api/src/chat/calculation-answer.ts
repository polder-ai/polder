/**
 * The Markdown answer of a calculation over a project's documents (#319, ADR 0023), built from
 * the agent's result without a model: the gateway writes every figure and every name itself.
 *
 *   1. The figures, always written here from the computed values: a heading with a list,
 *      naming where the lowest and highest value are and "from X to Y" for the change. A model
 *      can confuse an average with a highest value or a rise with a fall even when every
 *      number in its text is one of the figures, so its text never stands in for this list.
 *      Directly under it, in bold, when some documents gave no value: "This result is
 *      incomplete: 1 of 13 documents is not counted (see below)."
 *   2. The agent's explanation, when it sent one (`projects.calculation.explain`, off by
 *      default): only an addition after the list, with its placeholders (`{lowest_document}`,
 *      `{highest_document}`, `{first_document}`, `{last_document}`) replaced by display names,
 *      which the agent never knows (ADR 0017). Left out when a placeholder does not fit.
 *      Then a sentence per operation left out (the change without a clear order of periods).
 *   3. A table `| Document | Value | Source |`: one row per document that gave a value, in the
 *      order of the documents' display names, with a citation marker in the project-snippet form
 *      (`[prj-<n>-0]`) whose snippet holds the excerpt the value was read from. The excerpt is
 *      only in the snippet, never in the table.
 *   4. "Used 12 of 13 documents. Not used: name (reason)."
 *
 * A question about some periods (#353, the agent's `documentsSelected`) adds, under the figures,
 * "Calculated over the periods the question names: 3 of the 13 documents in this project (…)".
 * The documents outside those periods (`not_selected`) are then left out of the incomplete
 * warning, the coverage line and the "Not used" list; a document whose period its name does
 * not tell (`period_unknown`) stays in all three, since it may belong to the periods.
 *
 * A refusal (mixed currencies, no values, an unclear question …) is one sentence instead, with
 * no figures and no table. When no document gave a value (or too few for a change), the sentence
 * is followed by "Not used: name (reason)." for the documents that had a figure the agent could
 * not use; documents that do not mention the item are not listed. A question that may be about
 * only some of the periods (`period_unsupported`, also when the model missed the limit, #460)
 * names the documents a calculation uses and asks to name the periods more plainly or to ask
 * without the limit; one whose periods hold no document (`period_no_match`) names the documents
 * and, after it, those whose name does not tell their period.
 *
 * Every answer, a refusal too, ends with an italic note that calculations are a first version.
 *
 * Everything from a document or a model is data: display names, the item, units, currencies,
 * the agent's `display` strings and its explanation are escaped for Markdown (see markdownText),
 * so a name like `a|b [prj-0-0]` can neither break the table nor fake a citation, and the
 * explanation loses anything shaped like a citation marker and any raw HTML.
 */

import {
  type CalculationOperation,
  type CalculationResult,
  type CalculationRefusal,
  type CalculationRow,
  type CalculationSummary,
  type CalculationUnitKind,
  type Citation,
  type Snippet,
  isSnippetId,
} from '@polder-ai/shared-types';

import { CALCULATION_TEXTS, fillText, type Language } from '../common/answer-texts';
import type {
  AgentCalculationFigure,
  AgentCalculationResult,
  AgentCalculationRow,
} from '../projects/projects.client';
import type { CalculationTarget } from '../projects/projects.service';

/** Longest explanation kept from the agent, in characters. */
const MAX_EXPLANATION = 2_000;

/** Longest item, unit or currency shown, in characters. */
const MAX_LABEL = 120;

/** Currency codes shown as their sign. Others are shown as written. */
const CURRENCY_SIGNS: Readonly<Record<string, string>> = { EUR: '€', USD: '$', GBP: '£' };

/** The word before a unit the values are given per: "2.40 per kg". The same in en and nl. */
const PER = 'per';

/** Display names a line names at most; the rest is "and N more". */
const MAX_NAMES = 3;

/** The explanation's placeholders, and the figure whose documents each stands for. */
const PLACEHOLDERS: ReadonlyArray<
  [string, CalculationOperation, (f: AgentCalculationFigure) => string[]]
> = [
  ['{lowest_document}', 'min', (f) => f.documentIds ?? []],
  ['{highest_document}', 'max', (f) => f.documentIds ?? []],
  ['{first_document}', 'change', (f) => (f.fromDocumentId ? [f.fromDocumentId] : [])],
  ['{last_document}', 'change', (f) => (f.toDocumentId ? [f.toDocumentId] : [])],
];

/** What buildCalculationAnswer gives: the answer and what the done event and the thread need. */
export interface CalculationAnswer {
  /** The Markdown answer. */
  text: string;
  /** One `project` snippet per used row, cited in the table. */
  snippets: Snippet[];
  citations: Citation[];
  summary: CalculationSummary;
}

/**
 * `text` as literal Markdown inline text on one line: control characters and line breaks become
 * spaces, the characters that start Markdown syntax are backslash-escaped (`\ | [ ] ` * _ ~`),
 * `<` and `&` become entities (no raw HTML, no entity tricks), and `://` and `www.` lose their
 * autolink. Long text is cut to `max` characters first.
 */
export function markdownText(text: string, max = MAX_LABEL): string {
  const flat = text
    .replace(/[\u0000-\u001f\u007f-\u009f\u2028\u2029]+/g, ' ')
    .replace(/[\u202a-\u202e\u2066-\u2069]/g, '')
    .trim();
  const cut = flat.length > max ? `${flat.slice(0, max - 1)}…` : flat;
  return cut
    .replace(/[\\`*_~[\]|]/g, (ch) => `\\${ch}`)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/:\/\//g, '\\://')
    .replace(/\bwww\./gi, (m) => `${m.slice(0, 3)}\\.`);
}

/**
 * The agent's explanation as Markdown the answer can carry: emphasis stays, but raw HTML is
 * escaped, anything shaped like a citation marker (`[prj-0-0]`, `[3]`) is removed, so only the
 * table cites, control characters go, and it is cut to MAX_EXPLANATION characters.
 */
export function explanationText(text: string): string {
  return text
    .replace(/[\u0000-\u0009\u000b-\u001f\u007f-\u009f\u202a-\u202e\u2066-\u2069]/g, '')
    .replace(/\[([^[\]\s]{1,200})\]/g, (marker, token: string) =>
      isSnippetId(token) || /^\d+$/.test(token) ? '' : marker,
    )
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/[ \t]+\n/g, '\n')
    .replace(/\n{3,}/g, '\n\n')
    .trim()
    .slice(0, MAX_EXPLANATION);
}

/**
 * An exact decimal string ("1234.5", "-0.205") with the language's separators: en `1,234.5`,
 * nl `1.234,5`. Digits are never changed, so the figure stays exact.
 */
export function formatDecimal(value: string, language: Language): string {
  const negative = value.startsWith('-');
  const [whole, fraction] = (negative ? value.slice(1) : value).split('.');
  const group = language === 'nl' ? '.' : ',';
  const point = language === 'nl' ? ',' : '.';
  const grouped = whole.replace(/\B(?=(\d{3})+(?!\d))/g, group);
  return `${negative ? '-' : ''}${grouped}${fraction === undefined ? '' : `${point}${fraction}`}`;
}

/**
 * A number and its unit without a currency: "2.40 per kg" when the values are given per the unit
 * (`unitKind` `per`, #452), else "12.5 kg" (a quantity, or an agent that sent no kind).
 */
function withUnit(amount: string, unit: string, unitKind: CalculationUnitKind | undefined): string {
  return unitKind === 'per' && unit !== '%' ? `${amount} ${PER} ${unit}` : `${amount} ${unit}`;
}

/**
 * A row's value as the table shows it: "€ 0.205", "€ 0.205 / kg", "2.40 per kg", "12.5 kg".
 * With `markdown` false the currency and unit stay as written (for a snippet's plain text). A row
 * without a kind of its own shows the `outcomeKind` of the result it was counted in.
 */
export function formatRowValue(
  row: AgentCalculationRow,
  language: Language,
  markdown = true,
  outcomeKind?: CalculationUnitKind,
): string {
  const label = (text: string): string =>
    markdown ? markdownText(text) : text.slice(0, MAX_LABEL);
  const number = formatDecimal(row.value ?? '', language);
  const currency = row.currency ? (CURRENCY_SIGNS[row.currency.toUpperCase()] ?? row.currency) : '';
  const unit = row.unit ?? '';
  const amount = currency ? `${label(currency)} ${number}` : number;
  if (!unit) return amount;
  const kind = row.unitKind ?? outcomeKind;
  return currency ? `${amount} / ${label(unit)}` : withUnit(amount, label(unit), kind);
}

/**
 * Currency, sign, unit around a shown number: "€ 0.214 / kg", "+€ 0.007", "2.40 per kg",
 * "12.5 kg".
 */
function formatAmount(
  shown: string,
  currency: string | null,
  unit: string | null,
  unitKind: CalculationUnitKind | undefined,
): string {
  const sign = /^[+-]/.test(shown) ? shown[0] : '';
  const digits = markdownText(sign ? shown.slice(1) : shown);
  const symbol = currency ? markdownText(CURRENCY_SIGNS[currency.toUpperCase()] ?? currency) : '';
  const amount = symbol ? `${sign}${symbol} ${digits}` : `${sign}${digits}`;
  if (!unit) return amount;
  if (unit === '%') return `${amount}%`;
  return currency
    ? `${amount} / ${markdownText(unit)}`
    : withUnit(amount, markdownText(unit), unitKind);
}

/** Display names of `ids`, escaped, at most MAX_NAMES and then "and N more". */
function namesOf(
  ids: readonly string[],
  names: ReadonlyMap<string, string>,
  language: Language,
): string {
  const shown = ids.slice(0, MAX_NAMES).map((id) => markdownText(names.get(id) ?? '', 255));
  const list = shown.join(', ');
  if (ids.length <= MAX_NAMES) return list;
  return fillText(CALCULATION_TEXTS[language].moreDocuments, {
    list,
    count: String(ids.length - MAX_NAMES),
  });
}

/** One line of the template list: "- Lowest: **€ 0.198 / kg** (period 3.xlsx)". */
function figureLine(
  figure: AgentCalculationFigure,
  result: AgentCalculationResult,
  names: ReadonlyMap<string, string>,
  language: Language,
): string {
  const texts = CALCULATION_TEXTS[language];
  const amount = `**${formatAmount(figure.display, result.currency, result.unit, result.unitKind)}**`;
  if (figure.operation === 'change') {
    const label =
      figure.fromDocumentId && figure.toDocumentId
        ? fillText(texts.changeBetween, {
            from: namesOf([figure.fromDocumentId], names, language),
            to: namesOf([figure.toDocumentId], names, language),
          })
        : texts.operations.change;
    const percent = figure.percentDisplay ? ` (${markdownText(figure.percentDisplay)}%)` : '';
    return `- ${label}: ${amount}${percent}`;
  }
  const where = figure.documentIds?.length
    ? ` (${namesOf(figure.documentIds, names, language)})`
    : '';
  return `- ${texts.operations[figure.operation]}: ${amount}${where}`;
}

/** The heading and the list of figures, for an answer without the agent's explanation. */
function templateExplanation(
  item: string,
  result: AgentCalculationResult,
  names: ReadonlyMap<string, string>,
  language: Language,
): string {
  const texts = CALCULATION_TEXTS[language];
  const lines = result.results.map((figure) => figureLine(figure, result, names, language));
  // A list may interrupt a paragraph (CommonMark), so the heading needs no blank line after it.
  return [fillText(texts.heading, { item }), ...lines].join('\n');
}

/**
 * The agent's explanation with its placeholders replaced by escaped display names; null when
 * a placeholder stands for no document of the result (the answer then has no explanation).
 */
function filledExplanation(
  raw: string,
  result: AgentCalculationResult,
  names: ReadonlyMap<string, string>,
  language: Language,
): string | null {
  let text = explanationText(raw);
  for (const [placeholder, operation, idsOf] of PLACEHOLDERS) {
    if (!text.includes(placeholder)) continue;
    const figure = result.results.find((f) => f.operation === operation);
    const ids = figure ? idsOf(figure) : [];
    if (ids.length === 0) return null;
    text = text.split(placeholder).join(namesOf(ids, names, language));
  }
  return /\{\w+\}/.test(text) ? null : text;
}

/**
 * The answer to `result` for the documents `targets` (the order the agent was given). A row the
 * agent left out counts as `unreadable`; a row for a document the gateway did not send is
 * ignored. `projectId` goes into each snippet's metadata, so deleting the document or the
 * project later removes the snippet from the stored thread (ProjectsService.persistLiveSnippets,
 * ThreadsService.purgeProjectSnippets).
 */
export function buildCalculationAnswer(
  result: AgentCalculationResult,
  targets: readonly CalculationTarget[],
  projectId: string,
  language: Language,
): CalculationAnswer {
  const texts = CALCULATION_TEXTS[language];
  const byId = new Map(result.rows.map((row) => [row.documentId, row]));
  const rows: AgentCalculationRow[] = targets.map(
    (t) =>
      byId.get(t.id) ?? {
        documentId: t.id,
        status: 'unreadable',
        value: null,
        unit: null,
        currency: null,
        excerpt: null,
      },
  );
  const names = new Map(targets.map((t) => [t.id, t.name]));
  const used = rows.filter((row) => row.status === 'used' && row.value !== null);
  const total = targets.length;
  // A question about some periods (#353): the documents outside them do not count.
  const selected = result.documentsSelected ?? null;
  const considered = rows.filter((row) => row.status !== 'not_selected');
  const rawItem = result.request?.item?.trim();
  const item = rawItem ? markdownText(rawItem) : texts.unnamedItem;
  const operations: CalculationOperation[] = result.request?.operations ?? [];

  const summary: CalculationSummary = {
    item: rawItem ? rawItem : null,
    operations,
    results: result.refusal === null ? result.results.map(summaryResult) : [],
    currency: result.currency,
    unit: result.unit,
    documentsUsed: result.refusal === null ? used.length : 0,
    documentsTotal: total,
    rows: rows.map((row) => summaryRow(row)),
    notes: [...result.notes],
  };
  if (result.unit !== null && result.unitKind !== undefined) summary.unitKind = result.unitKind;
  if (selected !== null) summary.documentsSelected = selected;

  if (result.refusal !== null) {
    summary.refusal = result.refusal;
    const documents = namesOf(
      targets.map((t) => t.id),
      names,
      language,
    );
    const refusal = fillText(texts.refusals[result.refusal], {
      item,
      // With a selection of periods only its documents were read ("None of the 3 documents").
      total: String(selected ? considered.length : total),
      documents,
    });
    const lead = selected ? `${selectionLine(considered, names, total, language)}\n\n` : '';
    const text = `${lead}${refusal}${leftOutAfterRefusal(result.refusal, rows, names, language)}\n\n${firstVersionNote(language)}`;
    return { text, snippets: [], citations: [], summary };
  }

  const snippets: Snippet[] = [];
  const tableRows: string[] = [];
  for (const row of used) {
    const id = `prj-${snippets.length}-0`;
    const name = names.get(row.documentId) ?? '';
    const value = formatRowValue(row, language, true, result.unitKind);
    snippets.push({
      id,
      source: 'project',
      title: name,
      url: '',
      score: 1,
      // The excerpt is document text: it goes to the snippet only, which the web app shows as
      // text. Without one, the snippet shows the value.
      text: row.excerpt ?? formatRowValue(row, language, false, result.unitKind),
      metadata: { projectId, documentId: row.documentId },
    });
    const summaryEntry = summary.rows.find((r) => r.documentId === row.documentId);
    if (summaryEntry) summaryEntry.snippetId = id;
    tableRows.push(`| ${markdownText(name, 255)} | ${value} | [${id}] |`);
  }

  const filled =
    result.explanation !== null
      ? filledExplanation(result.explanation, result, names, language)
      : null;
  const parts = [templateExplanation(item, result, names, language)];
  if (selected !== null) parts.push(selectionLine(considered, names, total, language));
  const notCounted = considered.length - used.length;
  if (notCounted > 0) parts.push(incompleteLine(notCounted, considered.length, language));
  if (filled !== null && filled.length > 0) parts.push(filled);
  const notes = result.notes.map((note) => texts.notes[note]);
  if (notes.length > 0) parts.push(notes.join(' '));
  if (tableRows.length > 0) {
    parts.push(
      [
        `| ${texts.table.document} | ${texts.table.value} | ${texts.table.source} |`,
        '|---|---|---|',
        ...tableRows,
      ].join('\n'),
    );
  }
  parts.push(coverageLine(considered, names, used.length, considered.length, language));
  parts.push(firstVersionNote(language));
  const text = parts.join('\n\n');

  const citations: Citation[] = snippets.map((s) => ({
    snippetId: s.id,
    positions: positionsOf(text, `[${s.id}]`),
  }));
  return { text, snippets, citations, summary };
}

/**
 * "Calculated over the periods the question names: 3 of the 13 documents in this project (…)":
 * the documents of those periods, without those whose period their name does not tell.
 */
function selectionLine(
  considered: readonly AgentCalculationRow[],
  names: ReadonlyMap<string, string>,
  total: number,
  language: Language,
): string {
  const ids = considered.filter((row) => row.status !== 'period_unknown').map((r) => r.documentId);
  return fillText(CALCULATION_TEXTS[language].selection, {
    n: String(ids.length),
    total: String(total),
    documents: namesOf(ids, names, language),
  });
}

/** The bold warning that `notCounted` of the `total` documents are not in the figures. */
function incompleteLine(notCounted: number, total: number, language: Language): string {
  const { one, many } = CALCULATION_TEXTS[language].incomplete;
  const line = fillText(notCounted === 1 ? one : many, {
    n: String(notCounted),
    total: String(total),
  });
  return `**${line}**`;
}

/** The italic note that ends every calculation answer. */
function firstVersionNote(language: Language): string {
  return `*${CALCULATION_TEXTS[language].firstVersion}*`;
}

/** "Used 12 of 13 documents. Not used: name (reason)." */
function coverageLine(
  rows: readonly AgentCalculationRow[],
  names: ReadonlyMap<string, string>,
  used: number,
  total: number,
  language: Language,
): string {
  const texts = CALCULATION_TEXTS[language];
  const coverage = fillText(texts.coverage, { used: String(used), total: String(total) });
  const notUsed = notUsedEntries(
    rows.filter((row) => !(row.status === 'used' && row.value !== null)),
    names,
    language,
  );
  if (notUsed.length === 0) return coverage;
  return `${coverage} ${fillText(texts.notUsed, { list: notUsed.join(', ') })}`;
}

/** "name (reason)" for each of `rows`, which are the rows that gave no value. */
function notUsedEntries(
  rows: readonly AgentCalculationRow[],
  names: ReadonlyMap<string, string>,
  language: Language,
): string[] {
  const texts = CALCULATION_TEXTS[language];
  return rows.map((row) => {
    const reason = row.status === 'used' ? texts.reasons.unreadable : texts.reasons[row.status];
    return `${markdownText(names.get(row.documentId) ?? '', 255)} (${reason})`;
  });
}

/**
 * After a refusal for lack of values, " Not used: name (reason)." for the documents that had a
 * figure Polder could not use, so "no document gives a value" is not the whole story; after
 * `period_no_match`, the documents whose name does not tell their period. A document
 * that does not mention the item (`not_found`) is left out: it has nothing to explain. Empty
 * for other refusals and when every document simply lacks the item.
 */
function leftOutAfterRefusal(
  refusal: CalculationRefusal,
  rows: readonly AgentCalculationRow[],
  names: ReadonlyMap<string, string>,
  language: Language,
): string {
  if (
    refusal !== 'no_values' &&
    refusal !== 'change_needs_two_values' &&
    refusal !== 'period_no_match'
  ) {
    return '';
  }
  // Outside the periods asked is no reason to explain; a period the name does not tell is.
  const list = notUsedEntries(
    rows.filter(
      (row) => row.status !== 'used' && row.status !== 'not_found' && row.status !== 'not_selected',
    ),
    names,
    language,
  );
  if (list.length === 0) return '';
  return ` ${fillText(CALCULATION_TEXTS[language].notUsed, { list: list.join(', ') })}`;
}

function summaryResult(figure: AgentCalculationFigure): CalculationResult {
  const out: CalculationResult = {
    operation: figure.operation,
    value: figure.value,
    display: figure.display,
  };
  if (figure.documentIds) out.documentIds = [...figure.documentIds];
  if (figure.fromDocumentId) out.fromDocumentId = figure.fromDocumentId;
  if (figure.toDocumentId) out.toDocumentId = figure.toDocumentId;
  if (figure.percent !== undefined) out.percent = figure.percent;
  return out;
}

function summaryRow(row: AgentCalculationRow): CalculationRow {
  const out: CalculationRow = { documentId: row.documentId, status: row.status };
  if (row.status === 'used' && row.value !== null) out.value = row.value;
  return out;
}

/** Every offset of `needle` in `text`. */
function positionsOf(text: string, needle: string): number[] {
  const out: number[] = [];
  for (let at = text.indexOf(needle); at >= 0; at = text.indexOf(needle, at + needle.length)) {
    out.push(at);
  }
  return out;
}
