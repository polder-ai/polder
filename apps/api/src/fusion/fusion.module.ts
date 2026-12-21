/**
 * Fusion module — exposes FusionService backed by FusionClient, and FollowupRewriteService
 * (fusion's `/rewrite`, #433).
 */

import { Module } from '@nestjs/common';
import { ConfigModule, ConfigService } from '@nestjs/config';

import { gatewayAssistantProvider } from '../common/gateway-assistant.provider';
import { savedLanguageProvider } from '../common/gateway-language.provider';
import type { PolderConfig } from '../config/configuration';

import { FollowupRewriteService } from './followup-rewrite.service';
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
    FollowupRewriteService,
  ],
  exports: [FusionService, FusionClient, FollowupRewriteService],
})
export class FusionModule {}
