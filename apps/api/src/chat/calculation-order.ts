/**
 * The order of a calculation's documents (#319, ADR 0023): by the period or date in their
 * display names, so `change` can go from the first period to the last.
 *
 * Each name is read for one key, the first of these that it holds:
 *
 *   1. a date: `2026-01-28` (also with `.`, `_` or `/`), `28-01-2026`, `2026-01`, or a month
 *      name with a year (`January 2026`, `jan 2026`, `maart 2026`). A date with the day first
 *      whose day and month could be swapped (`03-04-2026`: 3 April or 4 March) gives no key;
 *   2. a period word with a number, and a year when the name holds one: `P3`, `periode 03`,
 *      `week 12`, `Q2 2026`.
 *
 * A number without a period word (`Supplier 3`, `price-list-07`) is no period: it may count
 * suppliers or versions as well as periods.
 *
 * The order is **unambiguous** only when every name gives a key, all keys are of the same kind
 * (all dates, all weeks, all with a year or all without), and no two keys are equal. Then the
 * documents are sorted by key and `ordered` is true. Otherwise they keep the natural order of
 * their names ("period 2" before "period 10") and `ordered` is false: the agent then leaves
 * `change` out rather than guess which document came first.
 */

/** A document a calculation reads: its id and display name. */
export interface OrderedTarget {
  id: string;
  name: string;
}

/**
 * Natural order of display names: digits compare as numbers ("period 2" before "period 10"),
 * case and accents do not count. A fixed locale, so every machine sorts the same.
 */
const NATURAL_ORDER = new Intl.Collator('en', { numeric: true, sensitivity: 'base' });

const MONTHS: Readonly<Record<string, number>> = {
  jan: 1,
  januari: 1,
  january: 1,
  feb: 2,
  februari: 2,
  february: 2,
  mrt: 3,
  mar: 3,
  maart: 3,
  march: 3,
  apr: 4,
  april: 4,
  mei: 5,
  may: 5,
  jun: 6,
  juni: 6,
  june: 6,
  jul: 7,
  juli: 7,
  july: 7,
  aug: 8,
  augustus: 8,
  august: 8,
  sep: 9,
  sept: 9,
  september: 9,
  okt: 10,
  oct: 10,
  oktober: 10,
  october: 10,
  nov: 11,
  november: 11,
  dec: 12,
  december: 12,
};

const PERIOD_WORDS: Readonly<Record<string, string>> = {
  p: 'period',
  per: 'period',
  period: 'period',
  periode: 'period',
  w: 'week',
  wk: 'week',
  week: 'week',
  q: 'quarter',
  kw: 'quarter',
  quarter: 'quarter',
  kwartaal: 'quarter',
  m: 'month',
  month: 'month',
  maand: 'month',
};

const YMD = /(?<!\d)((?:19|20)\d{2})[-_./ ](\d{1,2})[-_./ ](\d{1,2})(?!\d)/;
const DMY = /(?<!\d)(\d{1,2})[-_./ ](\d{1,2})[-_./ ]((?:19|20)\d{2})(?!\d)/;
const YM = /(?<!\d)((?:19|20)\d{2})[-_./](\d{1,2})(?![\d.])/;
const MONTH_YEAR = /(?<![a-z])([a-z]{3,9})\.?[\s_-]*((?:19|20)\d{2})(?!\d)/;
const YEAR = /(?<!\d)((?:19|20)\d{2})(?!\d)/;
const PERIOD =
  /(?<![a-z\d])(periode|period|per|kwartaal|quarter|kw|week|wk|maand|month|p|w|q|m)[\s_.-]*(\d{1,3})(?!\d)/;

interface Key {
  kind: string;
  parts: number[];
}

function plain(name: string): string {
  return name
    .replace(/\.[a-z0-9]{1,5}$/i, '')
    .normalize('NFKD')
    .replace(/[\u0300-\u036f]/g, '')
    .toLowerCase();
}

function validDate(month: number, day: number): boolean {
  return month >= 1 && month <= 12 && day >= 0 && day <= 31;
}

/** The period or date key of one display name; null when it holds none. */
export function periodKey(name: string): Key | null {
  const text = plain(name);
  let match = YMD.exec(text);
  if (match) {
    const [y, m, d] = [Number(match[1]), Number(match[2]), Number(match[3])];
    return validDate(m, d) ? { kind: 'date', parts: [y, m, d] } : null;
  }
  match = DMY.exec(text);
  if (match) {
    const [d, m, y] = [Number(match[1]), Number(match[2]), Number(match[3])];
    // Day first or month first: only a day above 12, or day and month equal, settles it.
    if (d <= 12 && d !== m) return null;
    return validDate(m, d) ? { kind: 'date', parts: [y, m, d] } : null;
  }
  match = YM.exec(text);
  if (match) {
    const [y, m] = [Number(match[1]), Number(match[2])];
    return validDate(m, 0) ? { kind: 'date', parts: [y, m, 0] } : null;
  }
  match = MONTH_YEAR.exec(text);
  if (match && MONTHS[match[1]] !== undefined) {
    return { kind: 'date', parts: [Number(match[2]), MONTHS[match[1]], 0] };
  }
  const year = YEAR.exec(text);
  const yearValue = year ? Number(year[1]) : 0;
  const withoutYear = year ? text.replace(year[0], ' ') : text;
  match = PERIOD.exec(withoutYear);
  if (match) {
    const word = PERIOD_WORDS[match[1]];
    return { kind: `${word}:${year ? 'year' : 'none'}`, parts: [yearValue, Number(match[2])] };
  }
  return null;
}

function compareKeys(a: Key, b: Key): number {
  for (let i = 0; i < Math.max(a.parts.length, b.parts.length); i++) {
    const diff = (a.parts[i] ?? 0) - (b.parts[i] ?? 0);
    if (diff !== 0) return diff;
  }
  return 0;
}

/**
 * `targets` sorted by the period or date in their names, with `ordered` true; or, when that
 * order is not unambiguous, in natural name order with `ordered` false (see the file comment).
 */
export function orderByPeriod<T extends OrderedTarget>(
  targets: readonly T[],
): { targets: T[]; ordered: boolean } {
  const natural = [...targets].sort((a, b) => NATURAL_ORDER.compare(a.name, b.name));
  const keyed = natural.map((target) => ({ target, key: periodKey(target.name) }));
  const keys = keyed.map((k) => k.key);
  if (keys.length === 0 || keys.some((k) => k === null))
    return { targets: natural, ordered: false };
  const kinds = new Set(keys.map((k) => (k as Key).kind));
  if (kinds.size !== 1) return { targets: natural, ordered: false };
  const sorted = [...keyed].sort((a, b) => compareKeys(a.key as Key, b.key as Key));
  for (let i = 1; i < sorted.length; i++) {
    if (compareKeys(sorted[i - 1].key as Key, sorted[i].key as Key) === 0) {
      return { targets: natural, ordered: false };
    }
  }
  return { targets: sorted.map((k) => k.target), ordered: true };
}
