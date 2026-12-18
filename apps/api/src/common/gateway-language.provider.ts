/**
 * Provides `GATEWAY_LANGUAGE`: a reader of the effective platform `language` (runtime setting ??
 * polder.yaml ?? `en`, see settings/settings.service.ts), for the services that write fixed
 * answers (ask, chat stream). They call it per request (`readSetting`), so a change in the
 * settings applies without a restart.
 *
 * Provides `SAVED_LANGUAGE`: a reader of the runtime setting alone, undefined while polder.yaml
 * applies, for FusionService. Fusion resolves polder.yaml itself (`fusion.language` wins over
 * the top-level key there), so the gateway sends a language only while an admin has saved one.
 * CalculationStreamService reads it too: a saved language wins over the page's (#319).
 */

import type { Provider } from '@nestjs/common';

import { SettingsService } from '../settings/settings.service';

import { GATEWAY_LANGUAGE, type Language, SAVED_LANGUAGE } from './answer-texts';
import type { SettingSource } from './setting-source';

export const gatewayLanguageProvider: Provider = {
  provide: GATEWAY_LANGUAGE,
  inject: [SettingsService],
  useFactory:
    (settings: SettingsService): SettingSource<Language> =>
    () =>
      settings.effective().language,
};

export const savedLanguageProvider: Provider = {
  provide: SAVED_LANGUAGE,
  inject: [SettingsService],
  useFactory:
    (settings: SettingsService): (() => Language | undefined) =>
    () =>
      settings.isOverridden('language') ? settings.effective().language : undefined,
};
