/**
 * RoleGuard: group-based authorization for admin-only routes.
 *
 * Reads the `@RequiredGroup(...)` / `@RequireAdmin()` metadata and asserts the
 * BFF session (populated by the global AuthGuard) carries every group asked
 * for in its small, app-relevant `groups` list. Returns 403 on mismatch, with a `code` (auth-errors.ts).
 * `@RequireAdmin()` resolves to `identity.keycloak.adminGroup` from the
 * validated config (prod overlay included) on each request.
 *
 * Group names compare case-insensitively, as directory services and the
 * access resolver do.
 *
 * Single-user mode (sign-in off, ADR 0011): `@RequireAdmin()` passes on a
 * valid `polder_admin` cookie (AdminSessionService, set by the claim URL) and
 * nothing else: 403 `admin_required` without one. A route that also names a
 * `@RequiredGroup` stays closed, as there are no groups in this mode. With
 * sign-in on the cookie is ignored and the admin group decides.
 *
 * Fail-closed: no session, no `groups` (a session minted before this
 * feature) or `@RequireAdmin()` without a configured adminGroup → access
 * denied.
 */

import { CanActivate, ExecutionContext, Injectable, Logger, Optional } from '@nestjs/common';
import { ConfigService } from '@nestjs/config';
import { Reflector } from '@nestjs/core';
import type { Request } from 'express';

import { normaliseGroup } from '../access/access-resolver';
import { AdminSessionService } from '../admin/admin-session.service';
import type { PolderConfig } from '../config/configuration';

import { forbidden } from './auth-errors';
import { REQUIRE_ADMIN_KEY, REQUIRED_GROUP_KEY } from './required-group.decorator';
import type { SessionPayload } from './session.types';

@Injectable()
export class RoleGuard implements CanActivate {
  private readonly logger = new Logger(RoleGuard.name);

  constructor(
    private readonly reflector: Reflector,
    private readonly config: ConfigService<PolderConfig>,
    // Optional: specs that build the guard by hand, and apps without the SettingsModule, keep
    // the group-only behavior.
    @Optional() private readonly adminSessions?: AdminSessionService,
  ) {}

  canActivate(context: ExecutionContext): boolean {
    const targets = [context.getHandler(), context.getClass()];
    const group = this.reflector.getAllAndOverride<string | undefined>(REQUIRED_GROUP_KEY, targets);
    const admin =
      this.reflector.getAllAndOverride<boolean | undefined>(REQUIRE_ADMIN_KEY, targets) === true;
    if (!group && !admin) return true; // no group marker → nothing to enforce here

    const req = context.switchToHttp().getRequest<Request & { session?: SessionPayload }>();
    const route = `${req.method} ${req.originalUrl}`;
    const required = group ? [group] : [];
    if (admin && this.adminSessions?.mode === 'single-user') {
      if (!group && this.adminSessions.isAdmin(req)) {
        // The audit records this admin as `local-admin`, not by a client-chosen user id.
        (req as Request & { localAdmin?: boolean }).localAdmin = true;
        return true;
      }
      this.logger.warn(`${route} refused: no valid admin cookie (single-user mode)`);
      throw forbidden('admin_required', 'Admin access requires the admin claim URL');
    }
    if (admin) {
      const adminGroup = this.adminGroup();
      if (!adminGroup) {
        this.logger.warn(`${route} refused: identity.keycloak.adminGroup is not configured`);
        throw forbidden('admin_not_configured', 'Admin access is not configured');
      }
      required.push(adminGroup);
    }

    const session = req.session;
    const groups = new Set(
      (session?.groups ?? []).filter((g) => typeof g === 'string').map(normaliseGroup),
    );
    const missing = session ? required.find((g) => !groups.has(normaliseGroup(g))) : required[0];
    if (missing !== undefined) {
      this.logger.warn(
        `user ${session?.sub ?? 'anonymous'} lacks required group "${missing}" for ${route}`,
      );
      throw forbidden('group_required', `Access requires group "${missing}"`);
    }
    return true;
  }

  /** The configured admin group, or undefined when unset/empty (or sign-in is off). */
  private adminGroup(): string | undefined {
    const group = this.config.get<PolderConfig['identity']>('identity')?.keycloak?.adminGroup;
    return typeof group === 'string' && group.length > 0 ? group : undefined;
  }
}
