/**
 * Ask controller — exposes POST /api/ask.
 *
 * Validation is performed manually via parseAskRequest so we don't pull
 * an extra runtime dependency in just for one DTO. The throttler applies
 * through ThrottlerModule.forRootAsync at the AppModule level.
 *
 * Roles and permissions: the user
 * needs `localChat`, and the question fans out only to granted sources —
 * omitted `sources` means every granted source, an explicit one that is not
 * granted is a 403 AccessDeniedBody. Checked here, before AskService creates
 * a thread or stores the question; the resolved list is passed on
 * explicitly. With access.enabled false the policy grants everything, so
 * the checks are no-ops.
 *
 * A fusion service that cannot answer yet (still starting, restarting, or its
 * inference server not ready) is a 503 `fusion_unavailable` with fixed text,
 * never the upstream error.
 */

import {
  BadRequestException,
  Body,
  Controller,
  Logger,
  Post,
  Req,
  ServiceUnavailableException,
} from '@nestjs/common';
import type { Request } from 'express';
import type { ApiErrorBody, AskResponse } from '@polder-ai/shared-types';

import { AccessPolicyService } from '../access/access-policy.service';
import { requestIdFromHeaders } from '../common/request-context';
import { FusionUnavailableError } from '../fusion/fusion.client';

import { AskRequestValidationError, invalidRequestBody, parseAskRequest } from './ask.dto';
import { AskService } from './ask.service';

/** What POST /api/ask answers while fusion cannot answer. */
const FUSION_UNAVAILABLE_BODY: ApiErrorBody = {
  statusCode: 503,
  code: 'fusion_unavailable',
  message: 'Polder is still starting, or the answer service is not running. Try again in a moment.',
};

@Controller('api')
export class AskController {
  private readonly logger = new Logger(AskController.name);

  constructor(
    private readonly ask: AskService,
    private readonly policy: AccessPolicyService,
  ) {}

  @Post('ask')
  async post(@Body() body: unknown, @Req() req: Request): Promise<AskResponse> {
    const access = await this.policy.forRequest(req);
    this.policy.assertFeature(access, 'localChat', req);

    let parsed;
    try {
      parsed = parseAskRequest(body);
    } catch (err) {
      if (err instanceof AskRequestValidationError) {
        throw new BadRequestException(invalidRequestBody(err));
      }
      throw err;
    }
    const sources = this.policy.resolveSources(access, parsed.sources, req);

    const requestId = requestIdFromHeaders(req);
    const userId = (req as Request & { userId?: string }).userId;
    try {
      return await this.ask.ask({ ...parsed, sources }, requestId, { userId });
    } catch (err) {
      if (err instanceof FusionUnavailableError) {
        this.logger.warn(`POST /api/ask: ${err.message}`);
        throw new ServiceUnavailableException(FUSION_UNAVAILABLE_BODY);
      }
      throw err;
    }
  }
}
