/**
 * Provides `GATEWAY_LANGUAGE`: a reader of the effective platform `language` (runtime setting ??
 * polder.yaml ?? `en`, see settings/settings.service.ts), for the services that write fixed
 * answers (ask, chat stream). They call it per request (`readSetting`), so a change in the
 * settings applies without a restart.
 */

import type { Provider } from '@nestjs/common';

import { SettingsService } from '../settings/settings.service';

import { GATEWAY_LANGUAGE, type Language } from './answer-texts';
import type { SettingSource } from './setting-source';

export const gatewayLanguageProvider: Provider = {
  provide: GATEWAY_LANGUAGE,
  inject: [SettingsService],
  useFactory:
    (settings: SettingsService): SettingSource<Language> =>
    () =>
      settings.effective().language,
};
