/**
 * UploadsController — /api/uploads (ADR 0020, #251): files from the chat input into the shared
 * documents folder, behind the global AuthGuard and UserThrottlerGuard:
 *
 *   POST   /api/uploads       (multipart, one file in PROJECT_UPLOAD_FIELD) → 202 CreateUploadResponse
 *   GET    /api/uploads/:id   → GetUploadResponse
 *   DELETE /api/uploads/:id   → DeleteUploadResponse
 *
 * Guards, in order: ProjectsEnabledGuard (404 `projects_disabled`: uploads depend on projects),
 * TrustedRequestGuard (loopback or public Host, trusted Origin; 403 `untrusted_request`: a write
 * into a user folder takes no cross-site request), then UploadsAdminGuard (RoleGuard with
 * `@RequireAdmin()`: the single-user admin or an OIDC admin; 403 `upload_target_forbidden`
 * otherwise). All of them run before the FileInterceptor, so a refused upload is never
 * buffered. ProjectUploadLimitInterceptor then gives multer the size cap that applies now (the
 * runtime setting `projects.maxFileSizeMb`, #307), UploadMemoryInterceptor reserves the body in
 * the memory budget of uploads in flight (#386, 503 `upload_busy`), and
 * ProjectUploadTooLargeFilter gives multer's 413 the `project_file_too_large` code, as for
 * project uploads.
 */

import {
  Controller,
  Delete,
  Get,
  HttpCode,
  Param,
  Post,
  Req,
  UploadedFile,
  UseFilters,
  UseGuards,
  UseInterceptors,
} from '@nestjs/common';
import { FileInterceptor } from '@nestjs/platform-express';
import {
  PROJECT_UPLOAD_FIELD,
  type CreateUploadResponse,
  type DeleteUploadResponse,
  type GetUploadResponse,
} from '@polder-ai/shared-types';
import type { Request } from 'express';

import { TrustedRequestGuard } from '../admin/trusted-request.guard';
import { RequireAdmin } from '../auth/required-group.decorator';
import { requestIdFromHeaders } from '../common/request-context';
import type { UploadFile } from '../documents/documents.controller';
import { CurrentUser } from '../identity/current-user.decorator';
import {
  ProjectsEnabledGuard,
  ProjectUploadLimitInterceptor,
  ProjectUploadTooLargeFilter,
  projectUploadLimits,
} from '../projects/projects.guards';
import { UploadMemoryInterceptor } from '../projects/upload-budget';

import { UploadsAdminGuard } from './uploads.guards';
import { UploadsService } from './uploads.service';

@RequireAdmin()
@UseGuards(ProjectsEnabledGuard, TrustedRequestGuard, UploadsAdminGuard)
@Controller('api/uploads')
export class UploadsController {
  constructor(private readonly uploads: UploadsService) {}

  @Post()
  @HttpCode(202)
  @UseFilters(ProjectUploadTooLargeFilter)
  // In this order: the limit interceptor sets the cap that the FileInterceptor's limits read;
  // the memory budget (#386) reserves the body before multer reads it.
  @UseInterceptors(
    ProjectUploadLimitInterceptor,
    UploadMemoryInterceptor,
    FileInterceptor(PROJECT_UPLOAD_FIELD, {
      limits: projectUploadLimits,
      // Browsers send the file name as raw UTF-8; busboy's default would read it as latin1.
      defParamCharset: 'utf8',
    }),
  )
  async create(
    @CurrentUser() userId: string,
    @UploadedFile() file: UploadFile | undefined,
    @Req() req: Request,
  ): Promise<CreateUploadResponse> {
    return this.uploads.create(
      userId,
      file ? { originalName: file.originalname, buffer: file.buffer } : undefined,
      { requestId: requestIdFromHeaders(req) },
    );
  }

  @Get(':id')
  async get(
    @CurrentUser() userId: string,
    @Param('id') id: string,
    @Req() req: Request,
  ): Promise<GetUploadResponse> {
    return this.uploads.get(userId, id, { requestId: requestIdFromHeaders(req) });
  }

  @Delete(':id')
  async remove(
    @CurrentUser() userId: string,
    @Param('id') id: string,
    @Req() req: Request,
  ): Promise<DeleteUploadResponse> {
    return this.uploads.remove(userId, id, { requestId: requestIdFromHeaders(req) });
  }
}
