/**
 * Provides `GATEWAY_ASSISTANT`: a reader of the effective assistant persona (runtime setting ??
 * the `assistant` section of polder.yaml ?? default, see settings/settings.service.ts), for the
 * services that answer identity questions (ask, chat stream), send the persona to fusion, and
 * tell the web app the assistant's name (capabilities). They call it per request
 * (`readSetting`), so a change in the settings applies without a restart.
 */

import type { Provider } from '@nestjs/common';

import { SettingsService } from '../settings/settings.service';

import { type AssistantConfig, GATEWAY_ASSISTANT } from './assistant';
import type { SettingSource } from './setting-source';

export const gatewayAssistantProvider: Provider = {
  provide: GATEWAY_ASSISTANT,
  inject: [SettingsService],
  useFactory:
    (settings: SettingsService): SettingSource<AssistantConfig> =>
    () =>
      settings.effective().assistant,
};
