/**
 * Helpers for the document-tools flow. The wire types (DocumentTool, the
 * generic result and its description) live in `@polder-ai/shared-types`.
 */

import type { DocumentToolResultColumn, DocumentToolResultField } from '@polder-ai/shared-types';

export type { DocumentTool } from '@polder-ai/shared-types';

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

/**
 * A result description for a payload that came without one (a tool the
 * registry no longer lists, or a service older than the description): one
 * field per key, labelled with the key, its kind guessed from the value.
 */
export function inferResultFields(payload: Record<string, unknown>): DocumentToolResultField[] {
  return Object.entries(payload).map(([key, value]): DocumentToolResultField => {
    if (typeof value === 'number') return { key, label: key, kind: 'number' };
    if (typeof value === 'boolean') return { key, label: key, kind: 'boolean' };
    if (Array.isArray(value) && value.length > 0 && value.every(isPlainObject)) {
      const keys = [...new Set(value.flatMap((row) => Object.keys(row)))];
      const columns = keys.map((column): DocumentToolResultColumn => ({
        key: column,
        label: column,
        kind: 'text',
      }));
      return { key, label: key, kind: 'table', columns };
    }
    if (Array.isArray(value)) return { key, label: key, kind: 'list' };
    return { key, label: key, kind: 'text' };
  });
}

/** True for a value a tool did not find: null, missing, an empty string or list. */
export function isEmptyResultValue(value: unknown): boolean {
  return (
    value === null ||
    value === undefined ||
    (typeof value === 'string' && value.trim() === '') ||
    (Array.isArray(value) && value.length === 0)
  );
}

/** A value as plain text: strings as they are, anything else as JSON. */
export function resultValueText(value: unknown): string {
  if (typeof value === 'string') return value;
  if (typeof value === 'number' || typeof value === 'boolean') return String(value);
  if (value === null || value === undefined) return '';
  return JSON.stringify(value);
}

const DATE_ONLY = /^\d{4}-\d{2}-\d{2}$/;

/**
 * An ISO 8601 date or date-time in `locale`, e.g. "2 Jan 2024, 03:04"; a
 * date without a time stays a date. Anything that does not parse is
 * returned as it is.
 */
export function formatResultDate(value: string, locale: string): string {
  const dateOnly = DATE_ONLY.test(value);
  const millis = Date.parse(dateOnly ? `${value}T00:00:00Z` : value);
  if (Number.isNaN(millis)) {
    return value;
  }
  try {
    return new Intl.DateTimeFormat(
      locale,
      dateOnly
        ? { dateStyle: 'medium', timeZone: 'UTC' }
        : { dateStyle: 'medium', timeStyle: 'short' },
    ).format(millis);
  } catch {
    return value;
  }
}

/** A number in `locale`, e.g. 12345 becomes "12,345" in `en` and "12.345" in `nl`. */
export function formatResultNumber(value: number, locale: string): string {
  try {
    return new Intl.NumberFormat(locale).format(value);
  } catch {
    return String(value);
  }
}

const REGIONAL_INDICATOR_A = 0x1f1e6;

/** Flag emoji for an ISO 3166-1 alpha-2 code; '' for anything else. */
export function iso2ToFlag(code: string): string {
  const upper = code.trim().toUpperCase();
  if (!/^[A-Z]{2}$/.test(upper)) {
    return '';
  }
  return String.fromCodePoint(
    ...[...upper].map((ch) => REGIONAL_INDICATOR_A + ch.charCodeAt(0) - 65),
  );
}

/**
 * Country name of an ISO 3166-1 alpha-2 code in `locale` (for example "de"
 * becomes "Germany" in `en` and "Duitsland" in `nl`), via the browser's own
 * `Intl.DisplayNames`. Falls back to the code itself.
 */
export function iso2ToLabel(code: string, locale: string): string {
  const upper = code.trim().toUpperCase();
  if (!/^[A-Z]{2}$/.test(upper)) {
    return code;
  }
  try {
    return new Intl.DisplayNames([locale], { type: 'region' }).of(upper) ?? upper;
  } catch {
    return upper;
  }
}

/** Human-readable size: "512 B", "2.0 kB", "3.4 MB". */
export function formatFileSize(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes < 0) {
    return '';
  }
  if (bytes < 1024) {
    return `${bytes} B`;
  }
  if (bytes < 1024 * 1024) {
    return `${(bytes / 1024).toFixed(1)} kB`;
  }
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}
