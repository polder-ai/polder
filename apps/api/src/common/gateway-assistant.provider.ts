/**
 * Provides `GATEWAY_ASSISTANT`: the validated `assistant` section of the config, for the
 * services that answer identity questions (ask, chat stream), send the persona to fusion, and
 * tell the web app the assistant's name (capabilities).
 */

import type { Provider } from '@nestjs/common';
import { ConfigService } from '@nestjs/config';

import type { PolderConfig } from '../config/configuration';
import { GATEWAY_ASSISTANT } from './assistant';

export const gatewayAssistantProvider: Provider = {
  provide: GATEWAY_ASSISTANT,
  inject: [ConfigService],
  useFactory: (cfg: ConfigService) => cfg.getOrThrow<PolderConfig['assistant']>('assistant'),
};
