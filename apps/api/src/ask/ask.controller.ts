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
 * Picked sources (`picks`, #480, ADR 0030) pass the same check and are then
 * the only sources searched. This route does not search the files of a chat,
 * so the pick `conversation` is a 400.
 *
 * A question about a project (`projectId`, ADR 0017) skips the source
 * resolution: it searches only the user's own project, whatever sources the
 * role grants. Instead it needs the `documents` feature and a project of the
 * caller (assertProjectAccess: 404 `projects_disabled`, 403, 404
 * `project_not_found`), checked here before anything is stored.
 *
 * A fusion service that cannot answer yet (still starting, restarting, or its
 * inference server not ready) is a 503 `fusion_unavailable` with fixed text,
 * never the upstream error. A model that gave no answer is a 502 with fixed
 * text, never an empty answer (#318): `fusion_context_overflow` when the
 * question draws on more text than its context holds, else `fusion_failed`.
 * A model that is busy with other questions is a 429 `fusion_busy` with
 * fusion's `Retry-After` (#300).
 */

import {
  BadGatewayException,
  BadRequestException,
  Body,
  Controller,
  HttpException,
  HttpStatus,
  Logger,
  Post,
  Req,
  ServiceUnavailableException,
} from '@nestjs/common';
import type { Request } from 'express';
import type { AgentSource, ApiErrorBody, AskResponse } from '@polder-ai/shared-types';

import { AccessPolicyService } from '../access/access-policy.service';
import { requestIdFromHeaders } from '../common/request-context';
import { setRetryAfter } from '../common/retry-after';
import {
  FUSION_BUSY_MESSAGE,
  FUSION_CONTEXT_OVERFLOW_MESSAGE,
  FusionBusyError,
  FusionFailedError,
  FusionUnavailableError,
} from '../fusion/fusion.client';
import { ProjectsService } from '../projects/projects.service';

import { AskRequestValidationError, invalidRequestBody, parseAskRequest } from './ask.dto';
import { AskService } from './ask.service';
import { assertProjectAccess } from './project-retrieval';

/** What POST /api/ask answers while fusion cannot answer. */
const FUSION_UNAVAILABLE_BODY: ApiErrorBody = {
  statusCode: 503,
  code: 'fusion_unavailable',
  message: 'Polder is still starting, or the answer model is not running. Try again in a moment.',
};

/** What POST /api/ask answers, with `Retry-After`, while the model is busy. */
const FUSION_BUSY_BODY: ApiErrorBody = {
  statusCode: 429,
  code: 'fusion_busy',
  message: FUSION_BUSY_MESSAGE,
};

/** What POST /api/ask answers when the question draws on more text than the model can read. */
const FUSION_CONTEXT_OVERFLOW_BODY: ApiErrorBody = {
  statusCode: 502,
  code: 'fusion_context_overflow',
  message: FUSION_CONTEXT_OVERFLOW_MESSAGE,
};

/** What POST /api/ask answers when the answer model failed or timed out. */
const FUSION_FAILED_BODY: ApiErrorBody = {
  statusCode: 502,
  code: 'fusion_failed',
  message: 'The answer model could not answer this question. Try again.',
};

@Controller('api')
export class AskController {
  private readonly logger = new Logger(AskController.name);

  constructor(
    private readonly ask: AskService,
    private readonly policy: AccessPolicyService,
    private readonly projects: ProjectsService,
  ) {}

  @Post('ask')
  async post(@Body() body: unknown, @Req() req: Request): Promise<AskResponse> {
    const access = await this.policy.forRequest(req);
    this.policy.assertFeature(access, 'localChat', req);

    let parsed;
    try {
      parsed = parseAskRequest(body, { knownSources: this.policy.agentIds() });
    } catch (err) {
      if (err instanceof AskRequestValidationError) {
        throw new BadRequestException(invalidRequestBody(err));
      }
      throw err;
    }
    let sources: AgentSource[] | undefined;
    if (parsed.projectId !== undefined) {
      await assertProjectAccess(this.projects, this.policy, access, req, parsed.projectId);
    } else {
      sources = this.policy.resolveSources(access, parsed.picks ?? parsed.sources, req);
    }

    const requestId = requestIdFromHeaders(req);
    const userId = (req as Request & { userId?: string }).userId;
    try {
      // `sources` is always filled in from here on; whether the caller chose them is not in it.
      const picked = parsed.picks !== undefined || parsed.sources !== undefined;
      return await this.ask.ask({ ...parsed, sources }, requestId, {
        userId,
        ...(picked && { picked }),
      });
    } catch (err) {
      if (err instanceof FusionUnavailableError) {
        this.logger.warn(`POST /api/ask: ${err.message}`);
        throw new ServiceUnavailableException(FUSION_UNAVAILABLE_BODY);
      }
      if (err instanceof FusionBusyError) {
        this.logger.warn(`POST /api/ask: ${err.message}`);
        setRetryAfter(req.res, err.retryAfterS);
        throw new HttpException(FUSION_BUSY_BODY, HttpStatus.TOO_MANY_REQUESTS);
      }
      if (err instanceof FusionFailedError) {
        this.logger.warn(`POST /api/ask: ${err.message}`);
        throw new BadGatewayException(
          err.code === 'context_overflow' ? FUSION_CONTEXT_OVERFLOW_BODY : FUSION_FAILED_BODY,
        );
      }
      throw err;
    }
  }
}
