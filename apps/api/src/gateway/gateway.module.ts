/**
 * Gateway module — wires the agent search clients and the fan-out service.
 *
 * AGENT_CLIENTS holds one V1AgentClient per enabled agent (ADR 0025), built from the `agents`
 * section of the configuration, which lists the enabled agents only, in registry order. The
 * access policy never grants a source that is not enabled, so the fan-out does not ask.
 *
 * GuardsModule is exported too: a calculation makes its own snippets, outside the fan-out.
 */

import { Module } from '@nestjs/common';
import { ConfigModule, ConfigService } from '@nestjs/config';

import type { ApiConfig, PolderConfig } from '../config/configuration';
import { GuardsModule } from '../guards/guards.module';

import { GatewayService } from './gateway.service';
import { AGENT_CLIENTS, SOURCE_WAIT } from './gateway.tokens';
import { DEFAULT_SOURCE_WAIT } from './source-watch';
import { createAgentClients } from './v1-agent.client';

@Module({
  imports: [ConfigModule, GuardsModule],
  providers: [
    {
      provide: AGENT_CLIENTS,
      inject: [ConfigService],
      useFactory: (cfg: ConfigService) =>
        createAgentClients(cfg.get<PolderConfig['agents']>('agents') ?? {}),
    },
    {
      provide: SOURCE_WAIT,
      inject: [ConfigService],
      // The default serves specs whose hand-built configuration has no `api.sources`.
      useFactory: (cfg: ConfigService) => cfg.get<ApiConfig>('api')?.sources ?? DEFAULT_SOURCE_WAIT,
    },
    GatewayService,
  ],
  exports: [GatewayService, GuardsModule],
})
export class GatewayModule {}
