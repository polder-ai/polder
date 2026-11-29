/**
 * Translations for unit tests: the real catalogs from `public/i18n`, merged
 * per language exactly as AreaTranslationLoader merges them, and Transloco
 * providers that serve them synchronously. Every TestBed gets the English
 * catalog through `src/test-providers.ts`, so specs assert English texts.
 */

import { type EnvironmentProviders, inject, provideAppInitializer } from '@angular/core';
import {
  type Translation,
  type TranslocoLoader,
  TranslocoService,
  provideTransloco,
} from '@jsverse/transloco';
import { type Observable, of } from 'rxjs';

import enAdmin from '../../public/i18n/en/admin.json';
import enAuth from '../../public/i18n/en/auth.json';
import enChat from '../../public/i18n/en/chat.json';
import enCommon from '../../public/i18n/en/common.json';
import enErrors from '../../public/i18n/en/errors.json';
import enProjects from '../../public/i18n/en/projects.json';
import enSetup from '../../public/i18n/en/setup.json';
import enShell from '../../public/i18n/en/shell.json';
import nlAdmin from '../../public/i18n/nl/admin.json';
import nlAuth from '../../public/i18n/nl/auth.json';
import nlChat from '../../public/i18n/nl/chat.json';
import nlCommon from '../../public/i18n/nl/common.json';
import nlErrors from '../../public/i18n/nl/errors.json';
import nlProjects from '../../public/i18n/nl/projects.json';
import nlSetup from '../../public/i18n/nl/setup.json';
import nlShell from '../../public/i18n/nl/shell.json';
import {
  type AppLang,
  AVAILABLE_LANGS,
  DEFAULT_LANG,
  type I18nArea,
} from '../app/i18n/i18n.config';
import { mergeAreas } from '../app/i18n/translation-loader';

/** The catalog files per language and area, as they are on disk. */
export const CATALOG_FILES: Readonly<Record<AppLang, Readonly<Record<I18nArea, Translation>>>> = {
  en: {
    common: enCommon,
    shell: enShell,
    chat: enChat,
    admin: enAdmin,
    auth: enAuth,
    errors: enErrors,
    setup: enSetup,
    projects: enProjects,
  },
  nl: {
    common: nlCommon,
    shell: nlShell,
    chat: nlChat,
    admin: nlAdmin,
    auth: nlAuth,
    errors: nlErrors,
    setup: nlSetup,
    projects: nlProjects,
  },
};

export const TRANSLATIONS: Readonly<Record<AppLang, Translation>> = {
  en: mergeAreas(CATALOG_FILES.en),
  nl: mergeAreas(CATALOG_FILES.nl),
};

class SyncCatalogLoader implements TranslocoLoader {
  getTranslation(lang: string): Observable<Translation> {
    return of(TRANSLATIONS[lang as AppLang] ?? {});
  }
}

/**
 * Transloco with the real catalogs, served synchronously; English active and
 * loaded up front, as the app's own initializer does (provideI18n), so code
 * that translates outside a template finds the texts.
 */
export function provideI18nTesting(lang: AppLang = DEFAULT_LANG): EnvironmentProviders[] {
  return [
    ...provideTranslocoForTests(lang),
    provideAppInitializer(() => {
      inject(TranslocoService).load(lang).subscribe();
    }),
  ];
}

function provideTranslocoForTests(lang: AppLang): EnvironmentProviders[] {
  return provideTransloco({
    config: {
      availableLangs: [...AVAILABLE_LANGS],
      defaultLang: lang,
      fallbackLang: DEFAULT_LANG,
      reRenderOnLangChange: true,
      prodMode: true,
      missingHandler: { useFallbackTranslation: true, logMissingKey: false },
    },
    loader: SyncCatalogLoader,
  });
}
