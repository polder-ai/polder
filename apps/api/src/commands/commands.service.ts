/**
 * The commands of the chat box for one user (GET /api/commands, #480, ADR 0030): the registry
 * (command-registry.ts) with, per command, whether this user can use it now and why not.
 *
 * Every command is listed, also one the user cannot use, so that `/help` can say why. The first
 * reason that applies is given:
 *
 *   1. switched off, or not on this installation: `projects_off`, `calculation_off`,
 *      `incognito_off`, `single_user_only`. No role changes these;
 *   2. `role`: the user's role does not grant it;
 *   3. `agent_unavailable`, `model_unavailable`: a service does not answer now. Only a warning:
 *      the user may still use the command.
 *
 * It is a hint for the menu, not access control: the question routes and the action's own route
 * check every request again. A service is asked only for a command the role grants.
 */

import { Inject, Injectable, Logger, type OnModuleInit } from '@nestjs/common';
import type {
  CommandInfo,
  CommandsResponse,
  CommandUnavailableReason,
  EffectiveAccess,
} from '@polder-ai/shared-types';
import type { Request } from 'express';

import { AccessPolicyService } from '../access/access-policy.service';
import { AdminSessionService } from '../admin/admin-session.service';
import { requestIdFromHeaders } from '../common/request-context';
import { agentWithCapability } from '../config/agent-registry';
import type { PolderConfig } from '../config/configuration';
import { IncognitoService } from '../incognito/incognito.service';
import { ProjectsService } from '../projects/projects.service';

import { CommandHealthService } from './command-health.service';
import {
  ACTION_COMMANDS,
  type ActionId,
  type CommandDefinition,
  sourceCommands,
} from './command-registry';
import { CONVERSATION_PICK } from './source-picks';

/** DI token: the `agents` configuration section, the enabled agents. */
export const COMMANDS_AGENTS = Symbol('COMMANDS_AGENTS');

/** Undefined: the command can be used. */
type Reason = CommandUnavailableReason | undefined;

@Injectable()
export class CommandsService implements OnModuleInit {
  private readonly logger = new Logger(CommandsService.name);
  private readonly sources: readonly CommandDefinition[];
  private readonly renamed: readonly { id: string; name: string }[];

  constructor(
    @Inject(COMMANDS_AGENTS) private readonly agents: PolderConfig['agents'],
    policy: AccessPolicyService,
    private readonly health: CommandHealthService,
    private readonly projects: ProjectsService,
    private readonly incognito: IncognitoService,
    private readonly adminSessions: AdminSessionService,
  ) {
    const { commands, renamed } = sourceCommands(policy.agentInfo());
    this.sources = commands;
    this.renamed = renamed;
  }

  onModuleInit(): void {
    for (const { id, name } of this.renamed) {
      this.logger.warn(
        `commands: the id of the agent ${id} is a name of a built-in source, so users type ` +
          `@${name} to pick it`,
      );
    }
  }

  async commands(access: EffectiveAccess, req: Request): Promise<CommandsResponse> {
    const requestId = requestIdFromHeaders(req);
    const chat = access.features.localChat === true;
    // Started together: a service that does not answer costs one timeout, not one after another.
    const filesReason = this.filesReason(access, requestId);
    const [files, calculate, model, agents] = await Promise.all([
      filesReason,
      this.calculateReason(filesReason),
      this.modelReason(chat, requestId),
      Promise.all(
        this.sources.map((command) =>
          command.id === CONVERSATION_PICK
            ? filesReason
            : this.agentReason(command.id, chat, access, requestId),
        ),
      ),
    ]);
    const sources = this.sources.map((command, i) => withReason(command, agents[i] ?? model));
    const actions: Record<ActionId, Reason> = {
      calculate,
      incognito: this.incognitoReason(files) ?? model,
      'retry-failed': this.retryReason(req),
      help: undefined,
    };
    return {
      commands: [...sources, ...ACTION_COMMANDS.map((c) => withReason(c, actions[c.id]))],
    };
  }

  private async agentReason(
    id: string,
    chat: boolean,
    access: EffectiveAccess,
    requestId: string,
  ): Promise<Reason> {
    if (!chat || !access.sources.includes(id)) return 'role';
    const agent = this.agents[id];
    return agent && (await this.health.agentUp(agent, requestId)) ? undefined : 'agent_unavailable';
  }

  /** The files of a chat or an incognito session: the projects of the filesystem agent. */
  private async filesReason(access: EffectiveAccess, requestId: string): Promise<Reason> {
    const granted = access.features.localChat === true && access.features.documents === true;
    const capability = await this.projects.capability(granted);
    if (!capability) return 'projects_off';
    if (!granted) return 'role';
    if (capability.available) return undefined;
    // The agent is down, or it is up and this installation cannot serve projects (no token).
    const agent = agentWithCapability(this.agents, 'projects');
    return agent && !(await this.health.agentUp(agent, requestId))
      ? 'agent_unavailable'
      : 'projects_off';
  }

  /** The agent calculates with its own model, so fusion's does not count. */
  private async calculateReason(filesReason: Promise<Reason>): Promise<Reason> {
    const files = await filesReason;
    if (files !== undefined) return files;
    return (await this.projects.calculationAvailable()) ? undefined : 'calculation_off';
  }

  private incognitoReason(files: Reason): Reason {
    return !this.incognito.enabled || files === 'projects_off' ? 'incognito_off' : files;
  }

  /** The action is POST /api/setup/index, which exists in single-user mode only. */
  private retryReason(req: Request): Reason {
    if (this.adminSessions.mode !== 'single-user') return 'single_user_only';
    return this.adminSessions.isAdmin(req) ? undefined : 'role';
  }

  private async modelReason(chat: boolean, requestId: string): Promise<Reason> {
    if (!chat) return undefined;
    return (await this.health.modelLoaded(requestId)) ? undefined : 'model_unavailable';
  }
}

function withReason(command: CommandDefinition, reason: Reason): CommandInfo {
  return reason === undefined
    ? { ...command, available: true }
    : { ...command, available: false, reason };
}
