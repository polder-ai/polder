/**
 * Languages and translation areas of the web app (Transloco).
 *
 * Translations live in `public/i18n/<lang>/<area>.json`, one file per area,
 * so work on different parts of the app never edits the same file. The
 * loader (translation-loader.ts) puts every file under its area name, so a
 * key always starts with its area: `shell.header.openSidebar` lives in
 * `public/i18n/<lang>/shell.json` as `{ "header": { "openSidebar": … } }`.
 * See "Adding translations" in apps/web/README.md.
 */

/** Languages the app ships, English first (the default and the fallback). */
export const AVAILABLE_LANGS = ['en', 'nl'] as const;
export type AppLang = (typeof AVAILABLE_LANGS)[number];

export const DEFAULT_LANG: AppLang = 'en';

/** One translation file per area and language. */
export const I18N_AREAS = [
  'common',
  'shell',
  'chat',
  'admin',
  'auth',
  'errors',
  'setup',
  'projects',
] as const;
export type I18nArea = (typeof I18N_AREAS)[number];

/** Where the user's explicit choice is kept; public/theme-init.js reads it too. */
export const LANG_STORAGE_KEY = 'polder.lang';

/** Each language named in itself, so a reader always finds their own. Never translated. */
export const LANGUAGE_NAMES: Readonly<Record<AppLang, string>> = {
  en: 'English',
  nl: 'Nederlands',
};

export function isAppLang(value: unknown): value is AppLang {
  return typeof value === 'string' && (AVAILABLE_LANGS as readonly string[]).includes(value);
}

/**
 * The language to start in: the stored choice, else the first browser
 * language the app ships (`nl-BE` counts as `nl`), else English.
 */
export function resolveLang(stored: string | null, browserLangs: readonly string[]): AppLang {
  if (isAppLang(stored)) {
    return stored;
  }
  for (const tag of browserLangs) {
    const base = tag.toLowerCase().split('-')[0];
    if (isAppLang(base)) {
      return base;
    }
  }
  return DEFAULT_LANG;
}

/** The stored choice; null when there is none or storage is unavailable. */
export function readStoredLang(): string | null {
  try {
    return localStorage.getItem(LANG_STORAGE_KEY);
  } catch {
    return null;
  }
}

/** Keeps the user's choice; storage may be unavailable (private mode, sandbox), which is fine. */
export function storeLang(lang: AppLang): void {
  try {
    localStorage.setItem(LANG_STORAGE_KEY, lang);
  } catch {
    // Non-fatal: the choice then lasts for this page load only.
  }
}

/** The browser's preferred languages, most preferred first. */
export function browserLangs(): readonly string[] {
  if (typeof navigator === 'undefined') {
    return [];
  }
  if (Array.isArray(navigator.languages) && navigator.languages.length > 0) {
    return navigator.languages;
  }
  return navigator.language ? [navigator.language] : [];
}

/** The language the app starts in. */
export function initialLang(): AppLang {
  return resolveLang(readStoredLang(), browserLangs());
}
