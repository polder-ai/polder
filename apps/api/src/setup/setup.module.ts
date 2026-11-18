/**
 * SetupModule: the setup wizard's gateway routes (issue #48).
 *
 *   - CONTROL_CHANNEL_CLIENT: a ControlChannelClient for run-all's control channel, from
 *     POLDER_CONTROL_URL and POLDER_CONTROL_TOKEN (set by run-all for the gateway only). Null
 *     under OIDC and when they are absent or unusable; a problem is logged once at boot,
 *     without the token. Both variables are removed from the process environment once read,
 *     in every mode, so no child process the gateway starts inherits the token.
 *   - SetupService, SetupController: /api/setup/*.
 *
 * AdminSessionService (the mode and the admin cookie) comes from the global SettingsModule.
 */

import { Logger, Module } from '@nestjs/common';
import { ConfigService } from '@nestjs/config';

import { JsonBodyGuard } from '../admin/json-body.guard';
import { TrustedRequestGuard } from '../admin/trusted-request.guard';
import { RoleGuard } from '../auth/role.guard';
import type { PolderConfig } from '../config/configuration';

import {
  CONTROL_TOKEN_ENV,
  CONTROL_URL_ENV,
  ControlChannelClient,
  controlChannelFromEnv,
} from './control-channel.client';
import { SetupController } from './setup.controller';
import { CONTROL_CHANNEL_CLIENT, SetupService } from './setup.service';
import { SingleUserGuard } from './single-user.guard';

const logger = new Logger('SetupModule');

/**
 * The client of run-all's control channel, or null (OIDC mode, or no usable channel). Takes
 * POLDER_CONTROL_URL and POLDER_CONTROL_TOKEN out of `env` in any case.
 */
export function controlChannelClientFactory(
  cfg: ConfigService,
  env: NodeJS.ProcessEnv = process.env,
): ControlChannelClient | null {
  const lookup = controlChannelFromEnv(env);
  delete env[CONTROL_URL_ENV];
  delete env[CONTROL_TOKEN_ENV];
  if (cfg.get<PolderConfig['identity']>('identity')?.keycloak?.enabled) return null;
  if (lookup.endpoint === null) {
    if (lookup.problem !== null) logger.warn(`setup wizard unavailable: ${lookup.problem}`);
    return null;
  }
  return new ControlChannelClient(lookup.endpoint);
}

@Module({
  controllers: [SetupController],
  providers: [
    {
      provide: CONTROL_CHANNEL_CLIENT,
      inject: [ConfigService],
      useFactory: (cfg: ConfigService) => controlChannelClientFactory(cfg),
    },
    SetupService,
    SingleUserGuard,
    TrustedRequestGuard,
    JsonBodyGuard,
    RoleGuard,
  ],
})
export class SetupModule {}
