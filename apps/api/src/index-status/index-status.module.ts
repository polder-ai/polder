/**
 * IndexStatusModule: GET /api/index/status (issue #225).
 *
 *   - INDEX_STATUS_AGENT_CONFIG: the one enabled agent that declares the `index-status`
 *     capability (ADR 0025), whose `GET /v1/status` holds the index block; null when none or
 *     several do, which IndexStatusClient answers with IndexAgentUnavailableError;
 *   - IndexStatusClient (exported for UploadsModule), IndexStatusService, IndexStatusController.
 *
 * AdminSessionService (the mode and the admin cookie, for RoleGuard) comes from the global
 * SettingsModule, as for SetupModule.
 */

import { Logger, Module } from '@nestjs/common';
import { ConfigService } from '@nestjs/config';

import { JsonBodyGuard } from '../admin/json-body.guard';
import { TrustedRequestGuard } from '../admin/trusted-request.guard';
import { RoleGuard } from '../auth/role.guard';
import { agentWithCapability } from '../config/agent-registry';
import type { PolderConfig } from '../config/configuration';

import { INDEX_STATUS_AGENT_CONFIG, IndexStatusClient } from './index-status.client';
import { IndexStatusController } from './index-status.controller';
import { IndexStatusService } from './index-status.service';

@Module({
  controllers: [IndexStatusController],
  providers: [
    {
      provide: INDEX_STATUS_AGENT_CONFIG,
      inject: [ConfigService],
      useFactory: (cfg: ConfigService) =>
        agentWithCapability(cfg.get<PolderConfig['agents']>('agents'), 'index-status', (m) =>
          new Logger('IndexStatusModule').warn(`index status: ${m}`),
        ),
    },
    IndexStatusClient,
    IndexStatusService,
    TrustedRequestGuard,
    JsonBodyGuard,
    RoleGuard,
  ],
  // For UploadsModule: whether the agent reports a writable documents folder (ADR 0020).
  exports: [IndexStatusClient],
})
export class IndexStatusModule {}
