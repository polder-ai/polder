/**
 * Translates `key` with `values` filled in exactly as they are.
 *
 * Transloco keeps interpolating its own result, so a parameter that holds
 * `{{ x }}` would be read as a placeholder again, and one that holds its own
 * placeholder never ends. Text that is not ours (a topic label from a source,
 * a name from the identity provider) therefore goes in here: Transloco only
 * sees private-use marks, and one single pass swaps those for the values.
 *
 * The result is plain text for `{{ }}` or a form field, never for innerHTML.
 * It does not follow a language switch by itself: call it in a `computed()`
 * that reads `LanguageService.lang()`.
 */

import type { TranslocoService } from '@jsverse/transloco';

const MARK = /\uE000(\d+)\uE001/g;

export function translateLiteral(
  i18n: TranslocoService,
  key: string,
  values: Readonly<Record<string, string>>,
): string {
  const names = Object.keys(values);
  const marks = Object.fromEntries(names.map((name, i) => [name, `\uE000${i}\uE001`]));
  return i18n
    .translate(key, marks)
    .replace(MARK, (_mark, i: string) => values[names[Number(i)] ?? ''] ?? '');
}
