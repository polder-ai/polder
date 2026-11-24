/**
 * Fusion module — exposes FusionService backed by FusionClient.
 */

import { Module } from '@nestjs/common';
import { ConfigModule, ConfigService } from '@nestjs/config';

import { gatewayAssistantProvider } from '../common/gateway-assistant.provider';
import { savedLanguageProvider } from '../common/gateway-language.provider';
import type { PolderConfig } from '../config/configuration';

import { FusionClient } from './fusion.client';
import { FusionService } from './fusion.service';
import { FUSION_CONFIG } from './fusion.tokens';

@Module({
  imports: [ConfigModule],
  providers: [
    {
      provide: FUSION_CONFIG,
      inject: [ConfigService],
      useFactory: (cfg: ConfigService) => cfg.getOrThrow<PolderConfig['fusion']>('fusion'),
    },
    gatewayAssistantProvider,
    savedLanguageProvider,
    FusionClient,
    FusionService,
  ],
  exports: [FusionService, FusionClient],
})
export class FusionModule {}
