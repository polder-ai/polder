/**
 * ProjectsController — /api/projects (ADR 0017), behind the global AuthGuard and
 * UserThrottlerGuard:
 *
 *   GET    /api/projects                       → ListProjectsResponse
 *   POST   /api/projects                       → 201 CreateProjectResponse
 *   POST   /api/projects/inbox                 → 201 CreateProjectResponse (ADR 0020; no body,
 *                                                200 when the caller already has an inbox)
 *   POST   /api/projects/conversations/:threadId → 201 CreateProjectResponse (#413; no body,
 *                                                200 when the chat already has its project)
 *   GET    /api/projects/conversations/:threadId → ProjectDetailResponse (#413; 404
 *                                                `project_not_found` while the chat has none)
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
 * never buffered. ProjectUploadLimitInterceptor then gives multer the size cap that applies now
 * (the runtime setting `projects.maxFileSizeMb`), and UploadMemoryInterceptor reserves the body
 * in the memory budget of uploads in flight (#386: 503 `upload_busy` when it does not fit, 411
 * without a Content-Length). Every route checks ownership in
 * ProjectsService too. Errors are ApiErrorBody objects with a `project_*` code; the routes of a
 * chat's project also answer 404 `thread_not_found` for an unknown thread or one of another
 * user. They are declared before the `:pid` routes, so `conversations/documents` can never be
 * read as an upload to a project. A chat's project goes through GET `:pid`, the upload and the
 * document delete like any project, but PATCH and DELETE `:pid` answer 404 `project_not_found`
 * for it: it is renamed never, and deleted with its chat.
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
  ProjectUploadLimitInterceptor,
  ProjectUploadTooLargeFilter,
  projectUploadLimits,
} from './projects.guards';
import { ProjectsService } from './projects.service';
import { UploadMemoryInterceptor } from './upload-budget';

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

  /** The caller's personal inbox, found or created; never another user's (ADR 0020). */
  @Post('inbox')
  async inbox(
    @CurrentUser() userId: string,
    @Res({ passthrough: true }) res: Response,
  ): Promise<CreateProjectResponse> {
    const { project, created } = await this.projects.inbox(userId);
    res.status(created ? 201 : 200);
    return { project };
  }

  /** The hidden project of the caller's chat `threadId`, found or created (#413). */
  @Post('conversations/:threadId')
  async conversation(
    @CurrentUser() userId: string,
    @Param('threadId') threadId: string,
    @Res({ passthrough: true }) res: Response,
  ): Promise<CreateProjectResponse> {
    const { project, created } = await this.projects.conversation(userId, threadId);
    res.status(created ? 201 : 200);
    return { project };
  }

  /** The project of the caller's chat `threadId` with its documents' live status (#413). */
  @Get('conversations/:threadId')
  async conversationDetail(
    @CurrentUser() userId: string,
    @Param('threadId') threadId: string,
    @Req() req: Request,
  ): Promise<ProjectDetailResponse> {
    return this.projects.conversationDetail(userId, threadId, {
      requestId: requestIdFromHeaders(req),
    });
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
