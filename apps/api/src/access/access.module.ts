/**
 * AccessModule — roles and permissions.
 *
 * Global, like PersistenceModule: chat, ask, media, documents, capabilities
 * and auth inject AccessPolicyService, and `@RequireFeature` /
 * `@RequireSource` attach the FeatureGuard, without importing this module. A
 * leaf: it imports nothing from gateway/ or fusion/.
 *
 *   - ACCESS_SETTINGS: the config side (access, groups, agents)
 *   - AccessAuditService: the append-only change log
 *   - AccessPolicyService: resolution, enforcement, admission, admin reads and writes
 *   - AccessSeedService: the two system roles at boot
 *
 * The admin HTTP API (/api/access-admin/**) is AccessAdminController, behind
 * TrustedRequestGuard, RoleGuard + @RequireAdmin() and JsonBodyGuard (provided
 * here so @UseGuards can resolve them).
 */

import { Global, Module } from '@nestjs/common';
import { ConfigService } from '@nestjs/config';

import { JsonBodyGuard } from '../admin/json-body.guard';
import { TrustedRequestGuard } from '../admin/trusted-request.guard';
import { RoleGuard } from '../auth/role.guard';
import type { PolderConfig } from '../config/configuration';

import { AccessAdminController } from './access-admin.controller';
import { AccessAuditService } from './access-audit.service';
import { AccessPolicyService } from './access-policy.service';
import { AccessSeedService } from './access-seed.service';
import { ACCESS_SETTINGS, accessSettingsFrom } from './access.settings';

@Global()
@Module({
  controllers: [AccessAdminController],
  providers: [
    {
      provide: ACCESS_SETTINGS,
      inject: [ConfigService],
      useFactory: (cfg: ConfigService) =>
        accessSettingsFrom({
          access: cfg.getOrThrow<PolderConfig['access']>('access'),
          identity: cfg.getOrThrow<PolderConfig['identity']>('identity'),
          agents: cfg.getOrThrow<PolderConfig['agents']>('agents'),
        }),
    },
    AccessAuditService,
    AccessPolicyService,
    AccessSeedService,
    RoleGuard,
    TrustedRequestGuard,
    JsonBodyGuard,
  ],
  exports: [ACCESS_SETTINGS, AccessAuditService, AccessPolicyService],
})
export class AccessModule {}
