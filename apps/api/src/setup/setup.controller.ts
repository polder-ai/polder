/**
 * The setup wizard's routes (issue #48). Single-user mode only: under OIDC every route answers
 * 404 (SingleUserGuard, first), as /admin/claim does. Each route then sits behind
 * TrustedRequestGuard (loopback Host, trusted Origin; 403 `untrusted_request`), RoleGuard +
 * @RequireAdmin() (the `polder_admin` cookie; 403 `admin_required`), JsonBodyGuard (a body must
 * be JSON; 415) and the rate limit. Answers are `Cache-Control: no-store`.
 *
 *   - GET  /api/setup/status            what setup has done (SetupStatus)
 *   - POST /api/setup/hardware          starts or reuses the hardware job (SetupJob); 202
 *   - POST /api/setup/models/download   {profileId, acceptLicenses, confirmNetwork: true}; 202
 *   - POST /api/setup/models/import     {profileId, path}; 202
 *   - POST /api/setup/models/find-packs starts or reuses the search for model packs on this
 *                                       computer (SetupJob, result SetupFindPacksResult); 202
 *   - POST /api/setup/folder            {path}; 202
 *   - POST /api/setup/libreoffice/find  starts or reuses the search for an installed LibreOffice
 *                                       and the stored choice (SetupJob, result
 *                                       SetupFindLibreOfficeResult); 202
 *   - POST /api/setup/libreoffice       {enabled: true, path} or {enabled: false}: switches the
 *                                       installed LibreOffice for .doc and .xls on or off (202;
 *                                       ADR 0021)
 *   - POST /api/setup/ocr               {enabled}: reads scanned documents (OCR) or not (202;
 *                                       issue #472)
 *   - POST /api/setup/benchmark         "Test this computer" (#313): measures the recorded
 *                                       profile's model; takes no body (202)
 *   - GET  /api/setup/jobs/:id          a job's state, progress and result
 *   - POST /api/setup/jobs/:id/cancel   cancels it; answers the job as it is now
 *   - POST /api/setup/finish            run-all reloads (202; follow it in the status)
 *   - POST /api/setup/index             starts indexing (202), or it already runs (200); the
 *                                       optional body {retryFailed: true} also parses the files
 *                                       that failed before (issue #402)
 *
 * The two routes the wizard polls (status, a job) get POLL_THROTTLE instead of the global
 * limit (`rateLimit`, 30 a minute by default), so polling every second or two does not lock the
 * admin out; every route that starts something keeps the global limit.
 */

import {
  Body,
  Controller,
  Get,
  Header,
  HttpCode,
  HttpStatus,
  Param,
  Post,
  Res,
  UseGuards,
} from '@nestjs/common';
import { Throttle } from '@nestjs/throttler';
import type {
  SetupFinishResponse,
  SetupIndexResponse,
  SetupJob,
  SetupJobRef,
  SetupStatus,
} from '@polder-ai/shared-types';
import type { Response } from 'express';

import { JsonBodyGuard } from '../admin/json-body.guard';
import { TrustedRequestGuard } from '../admin/trusted-request.guard';
import { RequireAdmin } from '../auth/required-group.decorator';
import { RoleGuard } from '../auth/role.guard';

import {
  parseDownloadRequest,
  parseFolderRequest,
  parseImportRequest,
  parseIndexRequest,
  parseJobId,
  parseLibreOfficeRequest,
  parseOcrRequest,
} from './setup.dto';
import { SetupService } from './setup.service';
import { SingleUserGuard } from './single-user.guard';

/** Rate limit of the polled routes: two requests a second, per user. */
export const POLL_THROTTLE = { default: { limit: 120, ttl: 60_000 } };

@Controller('api/setup')
@UseGuards(SingleUserGuard, TrustedRequestGuard, RoleGuard, JsonBodyGuard)
@RequireAdmin()
export class SetupController {
  constructor(private readonly setup: SetupService) {}

  @Get('status')
  @Throttle(POLL_THROTTLE)
  @Header('Cache-Control', 'no-store')
  status(): Promise<SetupStatus> {
    return this.setup.status();
  }

  @Post('hardware')
  @HttpCode(HttpStatus.ACCEPTED)
  @Header('Cache-Control', 'no-store')
  hardware(): Promise<SetupJob> {
    return this.setup.hardware();
  }

  @Post('models/download')
  @HttpCode(HttpStatus.ACCEPTED)
  @Header('Cache-Control', 'no-store')
  download(@Body() body: unknown): Promise<SetupJobRef> {
    return this.setup.downloadModels(parseDownloadRequest(body));
  }

  @Post('models/import')
  @HttpCode(HttpStatus.ACCEPTED)
  @Header('Cache-Control', 'no-store')
  importPack(@Body() body: unknown): Promise<SetupJobRef> {
    return this.setup.importPack(parseImportRequest(body));
  }

  @Post('models/find-packs')
  @HttpCode(HttpStatus.ACCEPTED)
  @Header('Cache-Control', 'no-store')
  findPacks(): Promise<SetupJob> {
    return this.setup.findPacks();
  }

  @Post('folder')
  @HttpCode(HttpStatus.ACCEPTED)
  @Header('Cache-Control', 'no-store')
  folder(@Body() body: unknown): Promise<SetupJobRef> {
    return this.setup.setFolder(parseFolderRequest(body));
  }

  @Post('libreoffice/find')
  @HttpCode(HttpStatus.ACCEPTED)
  @Header('Cache-Control', 'no-store')
  findLibreOffice(): Promise<SetupJob> {
    return this.setup.findLibreOffice();
  }

  @Post('libreoffice')
  @HttpCode(HttpStatus.ACCEPTED)
  @Header('Cache-Control', 'no-store')
  libreOffice(@Body() body: unknown): Promise<SetupJobRef> {
    return this.setup.setLibreOffice(parseLibreOfficeRequest(body));
  }

  @Post('ocr')
  @HttpCode(HttpStatus.ACCEPTED)
  @Header('Cache-Control', 'no-store')
  ocr(@Body() body: unknown): Promise<SetupJobRef> {
    return this.setup.setOcr(parseOcrRequest(body));
  }

  /** Adds Polder to the user's Windows Start menu (#234); takes no body. */
  @Post('start-menu-shortcut')
  @HttpCode(HttpStatus.ACCEPTED)
  @Header('Cache-Control', 'no-store')
  startMenuShortcut(): Promise<SetupJobRef> {
    return this.setup.addStartMenuShortcut();
  }

  /** "Test this computer" (#313); takes no body, so nothing from the request reaches run-all. */
  @Post('benchmark')
  @HttpCode(HttpStatus.ACCEPTED)
  @Header('Cache-Control', 'no-store')
  benchmark(): Promise<SetupJobRef> {
    return this.setup.benchmark();
  }

  @Get('jobs/:id')
  @Throttle(POLL_THROTTLE)
  @Header('Cache-Control', 'no-store')
  job(@Param('id') id: string): Promise<SetupJob> {
    return this.setup.job(parseJobId(id));
  }

  @Post('jobs/:id/cancel')
  @HttpCode(HttpStatus.OK)
  @Header('Cache-Control', 'no-store')
  cancel(@Param('id') id: string): Promise<SetupJob> {
    return this.setup.cancel(parseJobId(id));
  }

  @Post('finish')
  @HttpCode(HttpStatus.ACCEPTED)
  @Header('Cache-Control', 'no-store')
  finish(): Promise<SetupFinishResponse> {
    return this.setup.finish();
  }

  @Post('index')
  @Header('Cache-Control', 'no-store')
  async index(
    @Body() body: unknown,
    @Res({ passthrough: true }) res: Response,
  ): Promise<SetupIndexResponse> {
    const answer = await this.setup.index(parseIndexRequest(body));
    res.status(answer.index === 'started' ? HttpStatus.ACCEPTED : HttpStatus.OK);
    return answer;
  }
}
