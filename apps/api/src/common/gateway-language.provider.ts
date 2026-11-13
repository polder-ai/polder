/**
 * Provides `GATEWAY_LANGUAGE`: the platform-wide `language` from the validated config, for the
 * services that write fixed answers (ask, chat stream).
 */

import type { Provider } from '@nestjs/common';
import { ConfigService } from '@nestjs/config';

import type { PolderConfig } from '../config/configuration';
import { GATEWAY_LANGUAGE } from './answer-texts';

export const gatewayLanguageProvider: Provider = {
  provide: GATEWAY_LANGUAGE,
  inject: [ConfigService],
  useFactory: (cfg: ConfigService) => cfg.getOrThrow<PolderConfig['language']>('language'),
};
