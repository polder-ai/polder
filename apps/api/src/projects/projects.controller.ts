/**
 * ProjectsController — /api/projects (ADR 0017), behind the global AuthGuard and
 * UserThrottlerGuard:
 *
 *   GET    /api/projects                       → ListProjectsResponse
 *   POST   /api/projects                       → 201 CreateProjectResponse
 *   GET    /api/projects/:pid                  → ProjectDetailResponse (live status)
 *   PATCH  /api/projects/:pid                  → RenameProjectResponse
 *   DELETE /api/projects/:pid                  → DeleteProjectResponse
 *   POST   /api/projects/:pid/documents        → 202 UploadProjectDocumentResponse
 *          ?onNameConflict=ask|replace|keep       (200 when the content is already there)
 *          &replaceIds=<id>,<id>                  (with replace: only these are deleted)
 *   DELETE /api/projects/:pid/documents/:did   → DeleteProjectDocumentResponse
 *
 * Guards, in order: ProjectsEnabledGuard (404 `projects_disabled`), then the FeatureGuard of
 * `@RequireFeature('documents')` (403 AccessDeniedBody), then on the upload ProjectOwnerGuard
 * (404 `project_not_found`). All of them run before the FileInterceptor, so a refused upload is
 * never buffered. Every route checks ownership in ProjectsService too. Errors are ApiErrorBody
 * objects with a `project_*` code.
 */

import {
  Body,
  Controller,
  Delete,
  Get,
  HttpCode,
  Param,
  Patch,
  Post,
  Query,
  Req,
  Res,
  UploadedFile,
  UseFilters,
  UseGuards,
  UseInterceptors,
} from '@nestjs/common';
import { FileInterceptor } from '@nestjs/platform-express';
import {
  PROJECT_DEFAULT_MAX_FILE_SIZE_MB,
  PROJECT_NAME_CONFLICT_PARAM,
  PROJECT_REPLACE_IDS_PARAM,
  PROJECT_UPLOAD_FIELD,
  type CreateProjectResponse,
  type DeleteProjectDocumentResponse,
  type DeleteProjectResponse,
  type ListProjectsResponse,
  type ProjectDetailResponse,
  type RenameProjectResponse,
  type UploadProjectDocumentResponse,
} from '@polder-ai/shared-types';
import type { Request, Response } from 'express';

import { RequireFeature } from '../access/require-feature.decorator';
import { requestIdFromHeaders } from '../common/request-context';
import type { UploadFile } from '../documents/documents.controller';
import { CurrentUser } from '../identity/current-user.decorator';

import {
  ProjectOwnerGuard,
  ProjectsEnabledGuard,
  ProjectUploadTooLargeFilter,
} from './projects.guards';
import { ProjectsService } from './projects.service';

/**
 * Multipart limits of the upload, besides the file size: exactly one file part and nothing
 * else, few part headers. Busboy stops parsing at a limit, so extra parts are refused before
 * they are buffered (multer answers 400).
 */
export const PROJECT_UPLOAD_MULTIPART_LIMITS = {
  files: 1,
  fields: 0,
  parts: 1,
  headerPairs: 20,
} as const;

/** Reads a request body's `name` without trusting the body's shape. */
function nameOf(body: unknown): unknown {
  return typeof body === 'object' && body !== null ? (body as { name?: unknown }).name : undefined;
}

// Decorators apply bottom-up and append their guards: ProjectsEnabledGuard runs first.
@RequireFeature('documents')
@UseGuards(ProjectsEnabledGuard)
@Controller('api/projects')
export class ProjectsController {
  constructor(private readonly projects: ProjectsService) {}

  @Get()
  async list(@CurrentUser() userId: string): Promise<ListProjectsResponse> {
    return { projects: await this.projects.list(userId) };
  }

  @Post()
  async create(
    @CurrentUser() userId: string,
    @Body() body: unknown,
  ): Promise<CreateProjectResponse> {
    return { project: await this.projects.create(userId, nameOf(body)) };
  }

  @Get(':pid')
  async detail(
    @CurrentUser() userId: string,
    @Param('pid') pid: string,
    @Req() req: Request,
  ): Promise<ProjectDetailResponse> {
    return this.projects.detail(userId, pid, { requestId: requestIdFromHeaders(req) });
  }

  @Patch(':pid')
  async rename(
    @CurrentUser() userId: string,
    @Param('pid') pid: string,
    @Body() body: unknown,
  ): Promise<RenameProjectResponse> {
    return { project: await this.projects.rename(userId, pid, nameOf(body)) };
  }

  @Delete(':pid')
  async remove(
    @CurrentUser() userId: string,
    @Param('pid') pid: string,
    @Req() req: Request,
  ): Promise<DeleteProjectResponse> {
    return this.projects.remove(userId, pid, { requestId: requestIdFromHeaders(req) });
  }

  @Post(':pid/documents')
  @HttpCode(202)
  @UseGuards(ProjectOwnerGuard)
  @UseFilters(ProjectUploadTooLargeFilter)
  @UseInterceptors(
    FileInterceptor(PROJECT_UPLOAD_FIELD, {
      limits: { ...PROJECT_UPLOAD_MULTIPART_LIMITS, fileSize: resolveProjectFileSizeCap() },
      // Browsers send the file name as raw UTF-8; busboy's default would read it as latin1.
      defParamCharset: 'utf8',
    }),
  )
  async upload(
    @CurrentUser() userId: string,
    @Param('pid') pid: string,
    @UploadedFile() file: UploadFile | undefined,
    @Query(PROJECT_NAME_CONFLICT_PARAM) onNameConflict: unknown,
    @Query(PROJECT_REPLACE_IDS_PARAM) replaceIds: unknown,
    @Req() req: Request,
    @Res({ passthrough: true }) res: Response,
  ): Promise<UploadProjectDocumentResponse> {
    const result = await this.projects.upload(
      userId,
      pid,
      file ? { originalName: file.originalname, buffer: file.buffer } : undefined,
      { requestId: requestIdFromHeaders(req) },
      onNameConflict,
      replaceIds,
    );
    // Nothing was accepted for processing: the content was already there.
    if (result.outcome === 'duplicate') res.status(200);
    return result;
  }

  @Delete(':pid/documents/:did')
  async removeDocument(
    @CurrentUser() userId: string,
    @Param('pid') pid: string,
    @Param('did') did: string,
    @Req() req: Request,
  ): Promise<DeleteProjectDocumentResponse> {
    return this.projects.removeDocument(userId, pid, did, {
      requestId: requestIdFromHeaders(req),
    });
  }
}

/**
 * The multer file-size cap from `projects.maxFileSizeMb`, read at module load: the decorator
 * runs before DI, so the config file is read again through the ConfigModule's loader (as the
 * documents controller does). ProjectsService checks the size again.
 */
export function resolveProjectFileSizeCap(): number {
  try {
    // Lazy require to avoid a circular import (config -> module -> controller).
    const { loadConfig } = require('../config/configuration');
    const mb = loadConfig()?.projects?.maxFileSizeMb;
    if (typeof mb === 'number' && mb > 0) return Math.floor(mb * 1024 * 1024);
  } catch {
    // Keep boot resilient when a unit test imports the controller without a config file.
  }
  return PROJECT_DEFAULT_MAX_FILE_SIZE_MB * 1024 * 1024;
}
