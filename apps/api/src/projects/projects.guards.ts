/**
 * Guards and the exception filter of /api/projects.
 *
 *   - ProjectsEnabledGuard: 404 `projects_disabled` on every route while `projects.enabled` is
 *     false. Runs before the FeatureGuard, so the answer does not depend on the user's role.
 *   - ProjectOwnerGuard: the upload's ownership check, 404 `project_not_found`. A guard rather
 *     than a check in the handler, because guards run before the FileInterceptor: an upload to
 *     another user's project is refused before multer buffers it. The hidden project of a
 *     chat (#413) passes (ProjectsService.requireOwnedProject): files are added to it here.
 *   - ProjectUploadLimitInterceptor: puts the size cap that applies now (the runtime setting
 *     `projects.maxFileSizeMb`) on the request, where the upload's multer limits read it
 *     (projectUploadLimits). Bound before the FileInterceptor, so multer stops reading a body
 *     at the current cap rather than at one fixed when the module loaded.
 *   - ProjectUploadTooLargeFilter: gives multer's own 413 (no code) the
 *     `project_file_too_large` code, so the web app need not guess.
 */

import {
  ArgumentsHost,
  Catch,
  type CallHandler,
  type CanActivate,
  type ExceptionFilter,
  ExecutionContext,
  Injectable,
  InternalServerErrorException,
  type NestInterceptor,
  PayloadTooLargeException,
} from '@nestjs/common';
import { PROJECT_DEFAULT_MAX_FILE_SIZE_MB } from '@polder-ai/shared-types';
import type { Request, Response } from 'express';
import type { Observable } from 'rxjs';

import { projectFileTooLarge } from './projects.errors';
import { ProjectsService } from './projects.service';

@Injectable()
export class ProjectsEnabledGuard implements CanActivate {
  constructor(private readonly projects: ProjectsService) {}

  canActivate(): boolean {
    this.projects.assertEnabled();
    return true;
  }
}

@Injectable()
export class ProjectOwnerGuard implements CanActivate {
  constructor(private readonly projects: ProjectsService) {}

  async canActivate(context: ExecutionContext): Promise<boolean> {
    const req = context.switchToHttp().getRequest<Request & { userId?: string }>();
    if (!req.userId) {
      throw new InternalServerErrorException(
        'ProjectOwnerGuard used without IdentityMiddleware in the request pipeline',
      );
    }
    await this.projects.requireOwnedProject(req.userId, String(req.params['pid'] ?? ''));
    return true;
  }
}

/** Where ProjectUploadLimitInterceptor leaves the upload's size cap, in bytes. */
export const UPLOAD_SIZE_CAP = Symbol('projectUploadSizeCap');

type CappedRequest = Request & { [UPLOAD_SIZE_CAP]?: number };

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

/**
 * The upload's multer limits, evaluated per request: the multipart limits and the size cap
 * ProjectUploadLimitInterceptor put on the request. Without one (the interceptor not bound)
 * the contract's default applies, never no cap.
 */
export function projectUploadLimits(req: CappedRequest): {
  files: number;
  fields: number;
  parts: number;
  headerPairs: number;
  fileSize: number;
} {
  const cap = req[UPLOAD_SIZE_CAP];
  const fileSize =
    typeof cap === 'number' && Number.isFinite(cap) && cap > 0
      ? cap
      : PROJECT_DEFAULT_MAX_FILE_SIZE_MB * 1024 * 1024;
  return { ...PROJECT_UPLOAD_MULTIPART_LIMITS, fileSize };
}

@Injectable()
export class ProjectUploadLimitInterceptor implements NestInterceptor {
  constructor(private readonly projects: ProjectsService) {}

  intercept(context: ExecutionContext, next: CallHandler): Observable<unknown> {
    const req = context.switchToHttp().getRequest<CappedRequest>();
    req[UPLOAD_SIZE_CAP] = this.projects.maxFileSizeBytes();
    return next.handle();
  }
}

@Catch(PayloadTooLargeException)
export class ProjectUploadTooLargeFilter implements ExceptionFilter {
  catch(exception: PayloadTooLargeException, host: ArgumentsHost): void {
    const res = host.switchToHttp().getResponse<Response>();
    const body = exception.getResponse();
    const coded = typeof body === 'object' && body !== null && 'code' in body;
    res.status(413).json(coded ? body : projectFileTooLarge().getResponse());
  }
}
