/**
 * SettingsModule: runtime settings and the single-user admin (ADR 0011).
 *
 * Global, like PersistenceModule and AccessModule: the language and assistant providers
 * (common/gateway-*.provider.ts) read SettingsService in the ask, chat, fusion and capabilities
 * modules, and RoleGuard reads AdminSessionService, without importing this module.
 *
 *   - SettingsService: effective values (override ?? polder.yaml ?? default), PUT, audit
 *   - ADMIN_TOKEN: the admin token, loaded or created at boot in single-user mode only
 *   - AdminSessionService: the claim check and the `polder_admin` cookie
 *   - SettingsController: GET /api/branding, GET/PUT /api/settings
 *   - AdminController: GET /admin/claim, POST /admin/logout
 */

import { Global, Logger, Module } from '@nestjs/common';
import { ConfigService } from '@nestjs/config';

import { AdminController } from '../admin/admin.controller';
import { ADMIN_TOKEN, AdminSessionService } from '../admin/admin-session.service';
import { type AdminToken, loadOrCreateAdminToken } from '../admin/admin-token';
import { JsonBodyGuard } from '../admin/json-body.guard';
import { TrustedRequestGuard } from '../admin/trusted-request.guard';
import { RoleGuard } from '../auth/role.guard';
import type { PolderConfig } from '../config/configuration';

import { SettingsController } from './settings.controller';
import { SettingsService } from './settings.service';

const logger = new Logger('AdminToken');

@Global()
@Module({
  controllers: [SettingsController, AdminController],
  providers: [
    {
      provide: ADMIN_TOKEN,
      inject: [ConfigService],
      useFactory: (cfg: ConfigService): AdminToken | null => {
        // With sign-in on the admin group decides: no token, no file.
        if (cfg.get<PolderConfig['identity']>('identity')?.keycloak?.enabled) return null;
        return loadOrCreateAdminToken({
          env: process.env,
          databasePath: cfg.getOrThrow<PolderConfig['threads']>('threads').databasePath,
          warn: (message) => logger.warn(message),
        });
      },
    },
    AdminSessionService,
    SettingsService,
    TrustedRequestGuard,
    JsonBodyGuard,
    RoleGuard,
  ],
  exports: [SettingsService, AdminSessionService],
})
export class SettingsModule {}
