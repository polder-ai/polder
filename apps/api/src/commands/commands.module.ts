/**
 * CommandsModule: GET /api/commands, the commands of the chat box (#480, ADR 0030).
 *
 *   - COMMANDS_AGENTS, COMMANDS_FUSION: the `agents` and `fusion` configuration sections;
 *   - CommandHealthService, CommandsService, CommandsController.
 *
 * ProjectsService and IncognitoService say what is switched on. AccessPolicyService comes from
 * the global AccessModule, AdminSessionService from the global SettingsModule. The checks of the
 * picks (source-picks.ts) are plain functions the question routes import.
 */

import { Module } from '@nestjs/common';
import { ConfigService } from '@nestjs/config';

import type { PolderConfig } from '../config/configuration';
import { IncognitoModule } from '../incognito/incognito.module';
import { ProjectsModule } from '../projects/projects.module';

import { COMMANDS_FUSION, CommandHealthService } from './command-health.service';
import { CommandsController } from './commands.controller';
import { COMMANDS_AGENTS, CommandsService } from './commands.service';

@Module({
  imports: [ProjectsModule, IncognitoModule],
  controllers: [CommandsController],
  providers: [
    {
      provide: COMMANDS_AGENTS,
      inject: [ConfigService],
      useFactory: (cfg: ConfigService) => cfg.get<PolderConfig['agents']>('agents') ?? {},
    },
    {
      provide: COMMANDS_FUSION,
      inject: [ConfigService],
      useFactory: (cfg: ConfigService) => cfg.getOrThrow<PolderConfig['fusion']>('fusion'),
    },
    CommandHealthService,
    CommandsService,
  ],
})
export class CommandsModule {}
