/**
 * SuggestionsModule: GET /api/suggestions, the topics for the example questions on the start
 * screen.
 *
 *   - TOPICS_AGENTS: the enabled agents that declare the `topics` capability (ADR 0025);
 *   - SuggestionsClient, SuggestionsService, SuggestionsController.
 *
 * The AccessPolicyService comes from the global AccessModule.
 */

import { Module } from '@nestjs/common';
import { ConfigService } from '@nestjs/config';

import { agentsWithCapability } from '../config/agent-registry';
import type { PolderConfig } from '../config/configuration';

import { SuggestionsClient } from './suggestions.client';
import { SuggestionsController } from './suggestions.controller';
import { SuggestionsService, TOPICS_AGENTS } from './suggestions.service';

@Module({
  controllers: [SuggestionsController],
  providers: [
    {
      provide: TOPICS_AGENTS,
      inject: [ConfigService],
      useFactory: (cfg: ConfigService) =>
        agentsWithCapability(cfg.get<PolderConfig['agents']>('agents'), 'topics'),
    },
    SuggestionsClient,
    SuggestionsService,
  ],
})
export class SuggestionsModule {}
