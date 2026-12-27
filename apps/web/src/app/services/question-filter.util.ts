/**
 * The line above the sources of an answer that says which period and file types a source read
 * from the question (#479): "Documents: only PDF files from 2024". When nothing matched, the
 * source searched everything instead (`applied: false`), and the line says so.
 *
 * Texts are translation keys (`chat.filter.*`); the dates are written in the language of the page.
 * The gateway checked the filter (real days, short plain extensions).
 */

import type { QuestionFilter, SourcePick } from '@polder-ai/shared-types';

import type { AppLang } from '../i18n/i18n.config';
import { type I18nParam, type I18nText, i18nText } from '../i18n/i18n-text';
import { type AgentRegistry, sourceName } from './access.util';

/** A source as the line names it: the shared documents by the name they have after `@`. */
export function searchedSourceName(source: SourcePick, agents: AgentRegistry): I18nParam {
  return source === 'filesystem' ? i18nText('chat.filter.documents') : sourceName(source, agents);
}

export function questionFilterText(
  filter: QuestionFilter,
  lang: AppLang,
  agents: AgentRegistry,
): I18nText {
  const source = searchedSourceName(filter.source, agents);
  const files = filter.fileTypes.length
    ? i18nText('chat.filter.types', { types: typeList(filter.fileTypes, lang) })
    : i18nText('chat.filter.anyType');
  const period = periodText(filter.dateFrom, filter.dateTo, lang);
  const what = period ? i18nText('chat.filter.filesFrom', { files, period }) : files;
  return i18nText(filter.applied ? 'chat.filter.applied' : 'chat.filter.nothingMatched', {
    source,
    what,
  });
}

/** `PDF and DOCX`; in Dutch each is the first half of a compound: `PDF- en DOCX-`(bestanden). */
function typeList(types: readonly string[], lang: AppLang): string {
  const names = types.map((t) => t.toUpperCase() + (lang === 'nl' ? '-' : ''));
  return new Intl.ListFormat(lang, { type: 'conjunction' }).format(names);
}

/** `2024`, `March 2024`, a single day, or the two ends of the period; both days are included. */
function periodText(from: string | null, to: string | null, lang: AppLang): I18nText | null {
  const day = (value: string): string =>
    format(value, lang, { day: 'numeric', month: 'long', year: 'numeric' });
  if (from === null) {
    return to === null ? null : i18nText('chat.filter.until', { to: day(to) });
  }
  if (to === null) {
    return i18nText('chat.filter.since', { from: day(from) });
  }
  const year = from.slice(0, 4);
  const month = from.slice(0, 7);
  if (from === `${year}-01-01` && to.endsWith('-12-31')) {
    const last = to.slice(0, 4);
    return last === year
      ? i18nText('chat.filter.in', { period: year })
      : i18nText('chat.filter.between', { from: year, to: last });
  }
  if (from === `${month}-01` && to.startsWith(month) && isMonthEnd(to)) {
    return i18nText('chat.filter.in', {
      period: format(from, lang, { month: 'long', year: 'numeric' }),
    });
  }
  return from === to
    ? i18nText('chat.filter.in', { period: day(from) })
    : i18nText('chat.filter.between', { from: day(from), to: day(to) });
}

function isMonthEnd(day: string): boolean {
  const next = new Date(`${day}T00:00:00Z`);
  next.setUTCDate(next.getUTCDate() + 1);
  return next.getUTCDate() === 1;
}

function format(day: string, lang: AppLang, options: Intl.DateTimeFormatOptions): string {
  return new Intl.DateTimeFormat(lang, { ...options, timeZone: 'UTC' }).format(
    new Date(`${day}T00:00:00Z`),
  );
}
