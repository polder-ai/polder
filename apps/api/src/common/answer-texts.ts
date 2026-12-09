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
 *
 * No runtime imports: configuration.ts imports this file, and the TypeORM CLI loads that.
 */

import type { AnswerCode } from '@polder-ai/shared-types';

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
 * `text` without a trailing coverage note of any language (see coverageText). Used where an
 * answer is fed back to the model as history: the note describes the earlier retrieval, and the
 * model would repeat it.
 */
export function stripCoverageNote(text: string): string {
  for (const template of Object.values(COVERAGE_TEXTS)) {
    const pattern = new RegExp(
      `\\n\\n${template
        .replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
        .replace('\\{used\\}', '\\d+')
        .replace('\\{total\\}', '\\d+')}$`,
    );
    if (pattern.test(text)) return text.replace(pattern, '');
  }
  return text;
}

/**
 * True when `text` is an answer that drew on the sources: not empty, and not the fixed "nothing
 * found" sentence, which is also what fusion answers when it finds nothing relevant.
 */
export function isAnswerText(text: string, language: Language): boolean {
  const trimmed = text.trim();
  return trimmed.length > 0 && trimmed !== answerText('no_results', language);
}
