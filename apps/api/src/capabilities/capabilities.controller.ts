/**
 * Capabilities controller — exposes GET /api/config/capabilities.
 *
 * `assistantName`: the configured `assistant.name`, always present, so the
 * web app can name the assistant in its own texts.
 *
 * `access`: the effective access of
 * THIS user — exactly what enforcement resolves for the session — and only
 * while access.enabled is true; without it the web app keeps its pre-RBAC
 * behavior. A user whose resolution is basis 'none' gets the 403
 * `no_access_role` every enforced route answers, which
 * the web app shows as "blocked". The response is per user, so it is never
 * cached: `Cache-Control: no-store`, on the 403 too.
 */

import { Controller, Get, Header, Inject, Logger, Req } from '@nestjs/common';
import type { CapabilitiesResponse } from '@polder-ai/shared-types';
import type { Request } from 'express';

import { AccessPolicyService } from '../access/access-policy.service';
import { AccessDeniedException } from '../access/access.errors';
import type { AccessRequest } from '../access/access.types';
import { type AssistantConfig, DEFAULT_ASSISTANT, GATEWAY_ASSISTANT } from '../common/assistant';

@Controller('api/config')
export class CapabilitiesController {
  private readonly logger = new Logger(CapabilitiesController.name);

  constructor(
    private readonly policy: AccessPolicyService,
    /** The validated `assistant` section; the default serves specs that build the controller by hand. */
    @Inject(GATEWAY_ASSISTANT) private readonly assistant: AssistantConfig = DEFAULT_ASSISTANT,
  ) {}

  @Get('capabilities')
  @Header('Cache-Control', 'no-store')
  async capabilities(@Req() req: Request): Promise<CapabilitiesResponse> {
    const response: CapabilitiesResponse = { assistantName: this.assistant.name };
    if (!this.policy.enabled) return response;

    const access = await this.policy.forRequest(req);
    if (access.basis === 'none') {
      // The same log line as a denial in AccessPolicyService: sub, route, code.
      const r = req as AccessRequest;
      this.logger.warn(
        `access denied: sub=${r.session?.sub ?? r.userId ?? '-'} route=GET /api/config/capabilities code=no_access_role`,
      );
      throw AccessDeniedException.noAccessRole();
    }
    return { ...response, access };
  }
}
