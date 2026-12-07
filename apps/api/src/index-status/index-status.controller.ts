/**
 * GET /api/index/status (issue #225): how far the filesystem agent's indexing run is, and which
 * folders the shared index covers (IndexStatusResponse). Admins only, in both modes.
 *
 * Guards as GET /api/settings: TrustedRequestGuard (loopback Host, trusted Origin; 403
 * `untrusted_request`), RoleGuard + @RequireAdmin() (the `polder_admin` cookie in single-user
 * mode, 403 `admin_required`; the admin group with sign-in on, 403 `group_required`) and
 * JsonBodyGuard. Not SingleUserGuard: an OIDC admin gets the status too.
 *
 * The web app polls this route every two seconds, so it gets the setup wizard's POLL_THROTTLE
 * instead of the global limit. An agent that cannot be reached, or answers something else,
 * still gets a 200 (`agent: 'unavailable'` or `'error'`, `status: null`). Answers are
 * `Cache-Control: no-store`.
 */

import { Controller, Get, Header, Req, UseGuards } from '@nestjs/common';
import { Throttle } from '@nestjs/throttler';
import type { IndexStatusResponse } from '@polder-ai/shared-types';
import type { Request } from 'express';

import { JsonBodyGuard } from '../admin/json-body.guard';
import { TrustedRequestGuard } from '../admin/trusted-request.guard';
import { RequireAdmin } from '../auth/required-group.decorator';
import { RoleGuard } from '../auth/role.guard';
import { requestIdFromHeaders } from '../common/request-context';
import { POLL_THROTTLE } from '../setup/setup.controller';

import { IndexStatusService } from './index-status.service';

@Controller('api/index')
export class IndexStatusController {
  constructor(private readonly index: IndexStatusService) {}

  @Get('status')
  @UseGuards(TrustedRequestGuard, RoleGuard, JsonBodyGuard)
  @RequireAdmin()
  @Throttle(POLL_THROTTLE)
  @Header('Cache-Control', 'no-store')
  status(@Req() req: Request): Promise<IndexStatusResponse> {
    return this.index.status({ requestId: requestIdFromHeaders(req) });
  }
}
