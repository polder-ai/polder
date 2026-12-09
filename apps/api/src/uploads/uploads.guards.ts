/**
 * UploadsAdminGuard: /api/uploads is for administrators only (ADR 0020). It runs the RoleGuard
 * with the controller's `@RequireAdmin()` (the `polder_admin` cookie in single-user mode, the
 * admin group with sign-in on) and turns its 403 into `upload_target_forbidden`, the code the
 * web app knows for this route. A guard, so it runs before the FileInterceptor: a refused upload
 * is never buffered.
 *
 * Fail-closed: a route without the `@RequireAdmin()` marker is refused too, rather than passed
 * the way RoleGuard passes a route without markers.
 */

import { type CanActivate, ExecutionContext, HttpException, Injectable } from '@nestjs/common';
import { Reflector } from '@nestjs/core';

import { REQUIRE_ADMIN_KEY } from '../auth/required-group.decorator';
import { RoleGuard } from '../auth/role.guard';

import { uploadTargetForbidden } from './uploads.errors';

@Injectable()
export class UploadsAdminGuard implements CanActivate {
  constructor(
    private readonly reflector: Reflector,
    private readonly roles: RoleGuard,
  ) {}

  canActivate(context: ExecutionContext): boolean {
    const admin = this.reflector.getAllAndOverride<boolean | undefined>(REQUIRE_ADMIN_KEY, [
      context.getHandler(),
      context.getClass(),
    ]);
    if (admin !== true) throw uploadTargetForbidden();
    try {
      return this.roles.canActivate(context);
    } catch (err) {
      if (err instanceof HttpException && err.getStatus() === 403) throw uploadTargetForbidden();
      throw err;
    }
  }
}
