/**
 * Redaction of BSN, IBAN, email address and phone number (#284, ADR 0028), for
 * `guards.pii.redact`. Rules and check digits only, so it is quick and local, and it misses
 * things: this is not anonymization (docs/security.md).
 *
 * Business documents are full of long numbers, so every rule needs more than "enough digits":
 *
 *   - IBAN: the length of its country and the mod-97 check.
 *   - BSN: nine digits, the 11-test, and a label (BSN, burgerservicenummer, sofinummer) at most
 *     40 characters before it. One in eleven order numbers passes the 11-test by chance.
 *   - Email address: a local part, `@`, and a domain with a top-level domain.
 *   - Phone number: `+` or `00` and 8 to 15 digits, or a Dutch number of 10 digits that is a
 *     mobile number, is written with an area code apart, or follows a phone label. An amount
 *     (`+1.234.567`), a coordinate, a date, a zero-padded article number (`0012345678`) and a
 *     commodity code (`0406 90 01 00`) are not phone numbers.
 *
 * The rules look at a copy of the text: without the characters that no font shows (a soft hyphen,
 * a zero-width space), and with a plain hyphen for U+2010 and the non-breaking U+2011. Only a value
 * that is found changes in the text itself.
 *
 * polder_sdk/redact.py serves another purpose (reports that leave the machine) and masks far more.
 */

import type { PiiKind } from './guards.config';

/** No square brackets: `[IBAN-1]` could be read as a citation. */
export const PLACEHOLDERS: Readonly<Record<PiiKind, string>> = {
  bsn: 'BSN-REMOVED',
  iban: 'IBAN-REMOVED',
  email: 'EMAIL-REMOVED',
  phone: 'PHONE-REMOVED',
};

interface Span {
  start: number;
  end: number;
  kind: PiiKind;
}

export interface RedactOptions {
  /**
   * The exact decimal a calculation read from this text ("0.214"). A number with the same digits
   * stays: it is the figure the user asked for, and the answer shows it anyway.
   */
  figure?: string;
}

/** `text` with every value of `kinds` replaced; the same string when there is none. */
export function redactPii(
  text: string,
  kinds: ReadonlySet<PiiKind>,
  options: RedactOptions = {},
): string {
  if (kinds.size === 0 || text.length === 0) return text;
  const taken: Span[] = [];
  const claim = (spans: Span[]): void => {
    for (const s of spans) {
      if (!taken.some((t) => s.start < t.end && t.start < s.end)) taken.push(s);
    }
  };
  const plain = text.replace(HYPHENS, '-');
  const visible = withoutInvisible(plain);
  if (visible !== null) claim(findPii(visible.text, kinds).map(visible.inOriginal));
  // Also as it is: an invisible space can be all that keeps a value apart from the next word.
  claim(findPii(plain, kinds));

  const figure = options.figure === undefined ? '' : significant(options.figure);
  let out = '';
  let at = 0;
  for (const { start, end, kind } of taken.sort((a, b) => a.start - b.start)) {
    if (!kinds.has(kind)) continue;
    if (kind !== 'email' && figure && significant(text.slice(start, end)) === figure) continue;
    out += text.slice(at, start) + PLACEHOLDERS[kind];
    at = end;
  }
  return at === 0 ? text : out + text.slice(at);
}

/** The values in `text`; two of them can overlap, and the first one then counts. */
function findPii(text: string, kinds: ReadonlySet<PiiKind>): Span[] {
  return [
    // An IBAN is always looked for: part of one must not pass for a phone number.
    ...ibans(text),
    ...(kinds.has('email') ? emails(text) : []),
    ...(kinds.has('bsn') ? bsns(text) : []),
    ...(kinds.has('phone') ? phones(text) : []),
  ];
}

const HYPHENS = /[\u2010\u2011]/g;
const INVISIBLE = /\p{Default_Ignorable_Code_Point}+/gu;

/** `text` without invisible characters, and where a span of that is in `text`; null for none. */
function withoutInvisible(text: string): { text: string; inOriginal: (s: Span) => Span } | null {
  let visible = '';
  let from = 0;
  /** Per character of `visible`, where it is in `text`. */
  const at: number[] = [];
  const keep = (to: number): void => {
    visible += text.slice(from, to);
    for (let i = from; i < to; i += 1) at.push(i);
  };
  for (const m of text.matchAll(INVISIBLE)) {
    keep(m.index);
    from = m.index + m[0].length;
  }
  if (from === 0) return null;
  keep(text.length);
  return {
    text: visible,
    inOriginal: (s) => ({ ...s, start: at[s.start], end: at[s.end - 1] + 1 }),
  };
}

/** The digits of a number without the zeros around them: "1.234,50" and "1234.5" are equal. */
function significant(text: string): string {
  return text.replace(/\D/g, '').replace(/^0+|0+$/g, '');
}

const digitsOf = (text: string): string => text.replace(/\D/g, '');

/* ---- IBAN --------------------------------------------------------------------------------- */

/** IBAN length per country (the IBAN registry). */
const IBAN_LENGTHS: ReadonlyMap<string, number> = new Map(
  (
    'AD24 AE23 AL28 AT20 AZ28 BA20 BE16 BG22 BH22 BR29 BY28 CH21 CR22 CY28 CZ24 DE22 DK18 DO28 ' +
    'EE20 EG29 ES24 FI18 FO18 FR27 GB22 GE22 GI23 GL18 GR27 GT28 HR21 HU28 IE22 IL23 IQ23 IS26 ' +
    'IT27 JO30 KW30 KZ20 LB28 LC32 LI21 LT20 LU20 LV21 MC27 MD24 ME22 MK19 MR27 MT31 MU30 NL18 ' +
    'NO15 PK24 PL28 PS29 PT25 QA29 RO24 RS22 SA24 SC31 SE24 SI19 SK24 SM27 ST25 SV28 TL23 TN24 ' +
    'TR26 UA29 VA22 VG24 XK20'
  )
    .split(' ')
    .map((entry) => [entry.slice(0, 2), Number(entry.slice(2))]),
);

/** Text extraction can glue the label to the number: "IBANNL91…". */
const IBAN_START = /(?:(?<![\p{L}\p{N}])|(?<=IBAN))[A-Z]{2}\d{2}/giu;
const IBAN_SEPARATOR = /[ \u00a0\u2009\u202f.\-\r\n]/;

function ibans(text: string): Span[] {
  const spans: Span[] = [];
  for (const m of text.matchAll(IBAN_START)) {
    const length = IBAN_LENGTHS.get(m[0].slice(0, 2).toUpperCase());
    if (length === undefined) continue;
    let compact = '';
    let end = m.index;
    // Groups may be apart by at most two separators (a line break of a PDF is one or two).
    for (let i = m.index, gap = 0; i < text.length && compact.length < length && gap <= 2; i += 1) {
      if (/[A-Za-z0-9]/.test(text[i])) {
        compact += text[i];
        end = i + 1;
        gap = 0;
      } else if (IBAN_SEPARATOR.test(text[i])) {
        gap += 1;
      } else {
        break;
      }
    }
    if (compact.length !== length || /^[\p{L}\p{N}]/u.test(text.slice(end, end + 2))) continue;
    if (validIban(compact.toUpperCase())) spans.push({ start: m.index, end, kind: 'iban' });
  }
  return spans;
}

/** ISO 13616: the first four characters to the end, letters as 10 to 35, remainder 1 by 97. */
function validIban(iban: string): boolean {
  // The account of a Dutch IBAN has a bank code, so a Dutch VAT number is never the start of one.
  if (iban.startsWith('NL') && !/^NL\d{2}[A-Z]{4}\d{10}$/.test(iban)) return false;
  let rest = 0;
  for (const ch of iban.slice(4) + iban.slice(0, 4)) {
    const value = parseInt(ch, 36);
    rest = (rest * (value > 9 ? 100 : 10) + value) % 97;
  }
  return rest === 1;
}

/* ---- email address ------------------------------------------------------------------------ */

/** The local part, read backward from the `@`; `\_` is an underscore that Markdown escaped. */
const LOCAL_PART = /(?:\\_|[\p{L}\p{N}._%+'-]){1,64}$/u;
const DOMAIN =
  /(?:[\p{L}\p{N}](?:[\p{L}\p{N}-]{0,61}[\p{L}\p{N}])?\.){1,8}\p{L}(?:[\p{L}\p{N}-]{0,61}[\p{L}\p{N}])/uy;
/** A file name such as logo, `@`, 2x.png: an image for a sharper screen. */
const IMAGE_SCALE = /^\dx\./i;
/** The file extension after an address in a file name; it stays, and tells the file type. */
const FILE_EXTENSION = /(?<=\..+)\.(?:msg|eml|pdf|docx?|xlsx?|txt|md|html?|csv|png|jpe?g|tiff?)$/i;

function emails(text: string): Span[] {
  const spans: Span[] = [];
  for (let at = text.indexOf('@'); at >= 0; at = text.indexOf('@', at + 1)) {
    const local = LOCAL_PART.exec(text.slice(Math.max(0, at - 64), at))?.[0].replace(/^['.-]+/, '');
    if (!local) continue;
    DOMAIN.lastIndex = at + 1;
    const domain = DOMAIN.exec(text)?.[0].replace(FILE_EXTENSION, '');
    if (domain === undefined || IMAGE_SCALE.test(domain)) continue;
    spans.push({ start: at - local.length, end: at + 1 + domain.length, kind: 'email' });
  }
  return spans;
}

/* ---- BSN ---------------------------------------------------------------------------------- */

const BSN = /(?<![\p{L}\p{N}]|\d[.,])\d(?:[ \u00a0.-]?\d){8}(?![\p{L}\p{N}]|[.,]\d)/gu;
const BSN_LABEL =
  /(?<![\p{L}\p{N}])(?:bsn|burger[ -]?service[ -]?(?:nummer|nr)|sofi[ -]?(?:nummer|nr))/giu;
/** Longest distance between the end of the label and the number. */
const BSN_LABEL_DISTANCE = 40;

function bsns(text: string): Span[] {
  const labelEnds = [...text.matchAll(BSN_LABEL)].map((m) => m.index + m[0].length);
  if (labelEnds.length === 0) return [];
  return [...text.matchAll(BSN)]
    .filter(
      (m) =>
        elevenTest(digitsOf(m[0])) &&
        labelEnds.some((end) => end <= m.index && m.index - end <= BSN_LABEL_DISTANCE),
    )
    .map((m) => ({ start: m.index, end: m.index + m[0].length, kind: 'bsn' }));
}

/** 9×d1 + 8×d2 + … + 2×d8 − d9 is a multiple of 11. */
function elevenTest(digits: string): boolean {
  const d = [...digits].map(Number);
  const sum = d.slice(0, 8).reduce((total, digit, i) => total + digit * (9 - i), 0) - d[8];
  return sum !== 0 && sum % 11 === 0;
}

/* ---- phone number ------------------------------------------------------------------------- */

const SEP = String.raw`[ \u00a0\u202f./()\u2010-\u2013-]`;
/** Not inside a longer number or word, and not the decimals of one. */
const START = String.raw`(?<![\p{L}\p{N}+]|\d[.,])`;
const END = String.raw`(?![\p{L}\p{N}]|[.,]\d)`;

const NL_INTERNATIONAL = new RegExp(
  String.raw`${START}(?:\+ ?|00[ -]?)31${SEP}{0,3}(?:0${SEP}{0,3})?[1-9](?:${SEP}{0,3}\d){8}${END}`,
  'gu',
);
const INTERNATIONAL = new RegExp(
  String.raw`${START}(?:\+ ?|00[ -]?)[1-9](?:${SEP}{0,2}\d){7,14}${END}`,
  'gu',
);
const NL_NATIONAL = new RegExp(String.raw`${START}\(?0[1-9](?:${SEP}{0,3}\d){8}${END}`, 'gu');

/** A phone label right before the number, with at most one word in between ("Tel. work: "). */
const PHONE_LABEL =
  /(?<![\p{L}\p{N}])(?:(?:tel(?:efoon|ephone)?|phone|fax|gsm)[ .-]?(?:nummer|nr|number|no)?|mobiel|mobile|mob|bel|call|[tmf](?=[.:]))[^\p{L}\p{N}]{1,10}(?:\p{L}{1,20}[^\p{L}\p{N}]{1,3})?$/iu;
/** Dutch area codes and 085/088 by their first digits; none starts like a commodity code. */
const AREA_CODE =
  /^0(?:1[035]|2[0346]|3[03568]|4[0356]|5[0358]|7\d|8[4578]|(?:1[1678]|2[259]|3[1-4]|4[1789]|5[1-79])\d)$/;
/** Dutch mobile numbers start with 061 to 065 or 068. */
const MOBILE = /^06[1-58]/;
/** `06-12-2026`, with whatever follows it. */
const DATE_FIRST = /^\d{2}([-./ ])(?:0[1-9]|1[0-2])\1(?:19|20)\d{2}(?!\d)/;

function phones(text: string): Span[] {
  const spans: Span[] = [];
  const add = (pattern: RegExp, isPhone: (raw: string, start: number) => boolean): void => {
    for (const m of text.matchAll(pattern)) {
      const end = m.index + m[0].length;
      if (spans.some((s) => m.index < s.end && s.start < end)) continue;
      if (isLabeled(text, m.index) || (!inCode(text, m.index) && isPhone(m[0], m.index))) {
        // The bracket of "(call 0612345678)" stays; the one of "(020) 123 45 67" goes along.
        const bracket = m[0].startsWith('(') && !m[0].includes(')') ? 1 : 0;
        spans.push({ start: m.index + bracket, end, kind: 'phone' });
      }
    }
  };
  add(NL_INTERNATIONAL, () => true);
  add(INTERNATIONAL, isInternational);
  add(NL_NATIONAL, (raw, start) => isDutch(raw, text, start));
  return spans;
}

function isLabeled(text: string, start: number): boolean {
  return PHONE_LABEL.test(text.slice(Math.max(0, start - 50), start));
}

/** Part of a code such as `INV-0612345678`. */
function inCode(text: string, start: number): boolean {
  return /[\p{L}\p{N}]-$/u.test(text.slice(Math.max(0, start - 3), start));
}

function isInternational(raw: string): boolean {
  if (raw.startsWith('00')) {
    // Written apart after the country code; else it is a zero-padded number or a GTIN.
    return /^00[ -]?[1-9]\d{0,2}[ (-]/.test(raw);
  }
  const number = raw.slice(1).trim();
  if (/^\d+$/.test(number)) return number.length >= 10;
  // Amounts: 1.234.567 and 12 500 000. A single dot is a decimal point, as in a coordinate.
  if (/^\d{1,3}(?:\.\d{3})+$/.test(number) || /^\d{1,3}(?:[ \u00a0\u202f]\d{3}){2}$/.test(number)) {
    return false;
  }
  return !/^\d+\.\d+$/.test(number);
}

function isDutch(raw: string, text: string, start: number): boolean {
  const number = raw.replace(/^\(/, '');
  const digits = digitsOf(number);
  if (number === digits) return MOBILE.test(digits);
  if (number.includes('/') || DATE_FIRST.test(number)) return false;
  if (/^\d\d(?: \d\d){4}$/.test(number)) {
    // Five pairs in a longer row of numbers: a calendar or a table.
    const after = text.slice(start + raw.length, start + raw.length + 2);
    if (/\d $/.test(text.slice(Math.max(0, start - 2), start)) || /^ \d/.test(after)) return false;
  }
  if (digits.startsWith('06')) return MOBILE.test(digits);
  return AREA_CODE.test(/^\d+/.exec(number)?.[0] ?? '');
}
