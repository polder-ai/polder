/**
 * GET /api/commands: the commands of the chat box for this user (CommandsResponse, #480, ADR
 * 0030), each with its names in every language, an example, and why it cannot be used now.
 *
 * A user without an access role gets the 403 `no_access_role` of the question routes. Any other
 * user gets every command: the names of sources a role does not grant are no secret (GET
 * /api/config/capabilities lists the enabled agents), and `/help` says why one cannot be used.
 *
 * Sign-in and the rate limit are the global guards. The answer is per user: `Cache-Control:
 * no-store`, on the 403 too.
 */

import { Controller, Get, Header, Req } from '@nestjs/common';
import type { CommandsResponse } from '@polder-ai/shared-types';
import type { Request } from 'express';

import { AccessPolicyService } from '../access/access-policy.service';

import { CommandsService } from './commands.service';

@Controller('api/commands')
export class CommandsController {
  constructor(
    private readonly commands: CommandsService,
    private readonly policy: AccessPolicyService,
  ) {}

  @Get()
  @Header('Cache-Control', 'no-store')
  async get(@Req() req: Request): Promise<CommandsResponse> {
    const access = await this.policy.forRequest(req);
    this.policy.assertAdmitted(access, req);
    return this.commands.commands(access, req);
  }
}
