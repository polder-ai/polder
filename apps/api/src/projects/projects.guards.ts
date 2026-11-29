/**
 * Guards and the exception filter of /api/projects.
 *
 *   - ProjectsEnabledGuard: 404 `projects_disabled` on every route while `projects.enabled` is
 *     false. Runs before the FeatureGuard, so the answer does not depend on the user's role.
 *   - ProjectOwnerGuard: the upload's ownership check, 404 `project_not_found`. A guard rather
 *     than a check in the handler, because guards run before the FileInterceptor: an upload to
 *     another user's project is refused before multer buffers it.
 *   - ProjectUploadTooLargeFilter: gives multer's own 413 (no code) the
 *     `project_file_too_large` code, so the web app need not guess.
 */

import {
  ArgumentsHost,
  Catch,
  type CanActivate,
  type ExceptionFilter,
  ExecutionContext,
  Injectable,
  InternalServerErrorException,
  PayloadTooLargeException,
} from '@nestjs/common';
import type { Request, Response } from 'express';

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
    await this.projects.requireProject(req.userId, String(req.params['pid'] ?? ''));
    return true;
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
