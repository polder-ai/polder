/**
 * ProjectsModule — private, user-uploaded document collections (ADR 0017):
 *   - PROJECTS_CONFIG: the `projects` section; PROJECTS_AGENT_CONFIG: the one enabled agent
 *     that declares the `projects` capability (ADR 0025), which stores and indexes the uploads
 *     and serves the /uploads and /ephemeral routes too; null when none or several do (fail
 *     closed: the project, upload and incognito routes answer 503);
 *   - PROJECTS_AGENT_AUTH: the bearer token for the agent's /projects routes, from
 *     POLDER_FILESYSTEM_PROJECTS_TOKEN (set by run-all for the agent and the gateway only).
 *     Null when absent or unusable; that is logged once at boot, without the value. The
 *     variable is removed from the process environment once read, so no child process the
 *     gateway starts inherits it;
 *   - PROJECT_MAX_FILE_SIZE_MB: a reader of the runtime setting `projects.maxFileSizeMb`
 *     (SettingsService, from the global SettingsModule), so the largest upload follows
 *     Administration → Settings without a restart;
 *   - ProjectsAgentClient, ProjectsService, ProjectsController (/api/projects/**), and
 *     ProjectUploadLimitInterceptor, which hands the upload's size cap to multer;
 *   - UploadMemoryBudget and UploadMemoryInterceptor (#386): the one memory budget of the
 *     uploads in flight on the project, chat-file and incognito routes
 *     (`projects.maxUploadMemoryMb`), exported so those modules share this instance.
 *
 * ProjectsService is exported for the capabilities route and for chat and ask
 * (`requireProject`, `searchProject`); ProjectsAgentClient, PROJECTS_CONFIG, ProjectsEnabledGuard
 * and ProjectUploadLimitInterceptor for UploadsModule (ADR 0020). The repositories come from the global
 * PersistenceModule, AccessPolicyService (for `@RequireFeature`) from the global AccessModule.
 */

import { Logger, Module } from '@nestjs/common';
import { ConfigModule, ConfigService } from '@nestjs/config';

import type { SettingSource } from '../common/setting-source';
import { agentWithCapability } from '../config/agent-registry';
import type { AgentConfig, PolderConfig } from '../config/configuration';
import { SettingsService } from '../settings/settings.service';
import { ThreadsModule } from '../threads/threads.module';

import { ProjectsAgentClient } from './projects.client';
import { ProjectsController } from './projects.controller';
import {
  ProjectOwnerGuard,
  ProjectsEnabledGuard,
  ProjectUploadLimitInterceptor,
} from './projects.guards';
import { ProjectsService } from './projects.service';
import { UploadMemoryBudget, UploadMemoryInterceptor } from './upload-budget';
import {
  PROJECT_MAX_FILE_SIZE_MB,
  PROJECTS_AGENT_AUTH,
  PROJECTS_AGENT_CONFIG,
  PROJECTS_CONFIG,
  type ProjectsAgentAuth,
} from './projects.tokens';

/** The per-run token run-all hands to the gateway and the filesystem agent. */
export const PROJECTS_TOKEN_ENV = 'POLDER_FILESYSTEM_PROJECTS_TOKEN';

/** The agent's token format (as POLDER_DOCUMENT_TOOLS_TOKEN): always a valid header value. */
const TOKEN_PATTERN = /^[A-Za-z0-9._~+/=-]{16,512}$/;

const logger = new Logger('ProjectsModule');

/**
 * The credential for the agent's /projects routes, or null (no usable token: the project
 * routes then answer 503 and the capability says unavailable). Takes
 * POLDER_FILESYSTEM_PROJECTS_TOKEN out of `env` in any case. `enabled` false (projects turned
 * off) skips the warning about a missing token.
 */
export function projectsAuthFactory(
  env: NodeJS.ProcessEnv = process.env,
  enabled = true,
): ProjectsAgentAuth | null {
  const token = (env[PROJECTS_TOKEN_ENV] ?? '').trim();
  delete env[PROJECTS_TOKEN_ENV];
  if (!TOKEN_PATTERN.test(token)) {
    if (!enabled) return null;
    const problem = token === '' ? 'is not set' : 'is not a valid token';
    logger.warn(
      `${PROJECTS_TOKEN_ENV} ${problem}: projects are unavailable (start Polder with run-all, ` +
        'which sets it)',
    );
    return null;
  }
  const value = `Bearer ${token}`;
  return Object.freeze({ header: (): string => value });
}

/**
 * The agent of the projects, uploads and incognito routes: the one enabled agent that declares
 * the `projects` capability, or null when none or several do. Its manifest must also name
 * POLDER_FILESYSTEM_PROJECTS_TOKEN as `auth.token_env`, the one variable this module reads: an
 * agent that names another would never receive the credential, so it is not used. The cause is
 * logged once, unless projects are turned off (`enabled` false).
 */
export function projectsAgentFactory(
  agents: PolderConfig['agents'] | undefined,
  enabled = true,
): AgentConfig | null {
  const agent = agentWithCapability(
    agents,
    'projects',
    enabled ? (message) => logger.warn(`projects: ${message}`) : undefined,
  );
  if (agent !== null && agent.authTokenEnv !== PROJECTS_TOKEN_ENV) {
    if (enabled) {
      logger.warn(
        `projects: the ${agent.id} agent declares the projects capability, but its manifest ` +
          `names ${agent.authTokenEnv ?? 'no token variable'} as auth.token_env instead of ` +
          `${PROJECTS_TOKEN_ENV}: projects are unavailable`,
      );
    }
    return null;
  }
  return agent;
}

@Module({
  imports: [ConfigModule, ThreadsModule],
  providers: [
    {
      provide: PROJECTS_CONFIG,
      inject: [ConfigService],
      useFactory: (cfg: ConfigService) => cfg.getOrThrow<PolderConfig['projects']>('projects'),
    },
    {
      provide: PROJECTS_AGENT_CONFIG,
      inject: [ConfigService],
      useFactory: (cfg: ConfigService) =>
        projectsAgentFactory(
          cfg.getOrThrow<PolderConfig['agents']>('agents'),
          cfg.get<PolderConfig['projects']>('projects')?.enabled,
        ),
    },
    {
      provide: PROJECTS_AGENT_AUTH,
      inject: [ConfigService],
      useFactory: (cfg: ConfigService) =>
        projectsAuthFactory(process.env, cfg.get<PolderConfig['projects']>('projects')?.enabled),
    },
    {
      provide: PROJECT_MAX_FILE_SIZE_MB,
      inject: [SettingsService],
      useFactory:
        (settings: SettingsService): SettingSource<number> =>
        () =>
          settings.effective().projects.maxFileSizeMb,
    },
    ProjectsAgentClient,
    ProjectsService,
    ProjectsEnabledGuard,
    ProjectOwnerGuard,
    ProjectUploadLimitInterceptor,
    UploadMemoryBudget,
    UploadMemoryInterceptor,
  ],
  controllers: [ProjectsController],
  exports: [
    ProjectsService,
    // For UploadsModule (ADR 0020): the agent's /uploads routes and the upload size cap.
    ProjectsAgentClient,
    PROJECTS_CONFIG,
    ProjectsEnabledGuard,
    ProjectUploadLimitInterceptor,
    // For IncognitoModule (ADR 0020): the size cap without ProjectsService.
    PROJECT_MAX_FILE_SIZE_MB,
    // For UploadsModule and IncognitoModule: one memory budget for every upload route (#386).
    UploadMemoryBudget,
    UploadMemoryInterceptor,
  ],
})
export class ProjectsModule {}
