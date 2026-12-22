/**
 * GET /api/suggestions: the topics the example questions on the start screen can be about
 * (SuggestionsResponse), per user.
 *
 * Roles and permissions as POST /api/ask: a user without an access role gets the 403
 * `no_access_role`, and only the granted sources count. A user without `localChat` cannot ask, so
 * the answer is an empty list and no agent is called; not a 403, because the start screen asks on
 * its own, not the user. With access.enabled false the policy grants everything.
 *
 * Sign-in and the rate limit are the global guards. An agent that fails still gets a 200 with what
 * the others gave. The answer is per user: `Cache-Control: no-store`, on the 403 too.
 */

import { Controller, Get, Header, Req } from '@nestjs/common';
import type { SuggestionsResponse } from '@polder-ai/shared-types';
import type { Request } from 'express';

import { AccessPolicyService } from '../access/access-policy.service';
import { requestIdFromHeaders } from '../common/request-context';

import { SuggestionsService } from './suggestions.service';

@Controller('api/suggestions')
export class SuggestionsController {
  constructor(
    private readonly suggestions: SuggestionsService,
    private readonly policy: AccessPolicyService,
  ) {}

  @Get()
  @Header('Cache-Control', 'no-store')
  async get(@Req() req: Request): Promise<SuggestionsResponse> {
    const access = await this.policy.forRequest(req);
    this.policy.assertAdmitted(access, req);
    if (access.features.localChat !== true) return { topics: [] };
    return this.suggestions.suggestions(access.sources, { requestId: requestIdFromHeaders(req) });
  }
}
