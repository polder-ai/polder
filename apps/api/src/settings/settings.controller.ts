/**
 * Runtime settings over HTTP (ADR 0011).
 *
 *   - GET /api/branding: public, no sign-in. Product name, brand colors, the assistant's
 *     name and whether the mascot shows: what the web app needs before anyone signs in. Nothing
 *     else (no gender, no language, no override bookkeeping).
 *   - GET /api/settings: admin only; the effective values, the overridden keys, `locked`.
 *   - PUT /api/settings: admin only; a partial update by key (AppSettingsUpdate), 400
 *     `invalid` with `fieldErrors`, 409 `locked`. Audited (SettingsService).
 *
 * The admin routes sit behind TrustedRequestGuard (loopback Host, trusted Origin; 403
 * `untrusted_request`), JsonBodyGuard (a body must be JSON; 415) and RoleGuard +
 * @RequireAdmin(): the admin group with sign-in on, the
 * `polder_admin` cookie in single-user mode. Answers are `Cache-Control: no-store`.
 */

import { Body, Controller, Get, Header, Put, Req, UseGuards } from '@nestjs/common';
import { SkipThrottle } from '@nestjs/throttler';
import type { AppSettingsResponse, BrandingResponse } from '@polder-ai/shared-types';
import type { Request } from 'express';

import { accessActorFrom } from '../access/access.types';
import { JsonBodyGuard } from '../admin/json-body.guard';
import { TrustedRequestGuard } from '../admin/trusted-request.guard';
import { Public } from '../auth/public.decorator';
import { RequireAdmin } from '../auth/required-group.decorator';
import { RoleGuard } from '../auth/role.guard';

import { SettingsService } from './settings.service';

@Controller('api')
export class SettingsController {
  constructor(private readonly settings: SettingsService) {}

  @Public()
  @SkipThrottle()
  @Get('branding')
  @Header('Cache-Control', 'no-cache')
  branding(): BrandingResponse {
    return this.settings.branding();
  }

  @Get('settings')
  @UseGuards(TrustedRequestGuard, RoleGuard, JsonBodyGuard)
  @RequireAdmin()
  @Header('Cache-Control', 'no-store')
  get(): AppSettingsResponse {
    return this.settings.snapshot();
  }

  @Put('settings')
  @UseGuards(TrustedRequestGuard, RoleGuard, JsonBodyGuard)
  @RequireAdmin()
  @Header('Cache-Control', 'no-store')
  update(@Body() body: unknown, @Req() req: Request): Promise<AppSettingsResponse> {
    return this.settings.update(body, accessActorFrom(req));
  }
}
