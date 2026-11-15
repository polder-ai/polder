/**
 * RoleGuard: @RequiredGroup / @RequireAdmin against the session's groups, case-insensitively,
 * failing closed; every 403 carries a machine-readable `code`.
 */

import { ForbiddenException } from '@nestjs/common';
import type { ExecutionContext } from '@nestjs/common';
import type { ConfigService } from '@nestjs/config';
import type { Reflector } from '@nestjs/core';

import { AccessAdminController } from '../access/access-admin.controller';
import type { AdminSessionService } from '../admin/admin-session.service';
import type { PolderConfig } from '../config/configuration';

import { REQUIRE_ADMIN_KEY, REQUIRED_GROUP_KEY } from './required-group.decorator';
import { RoleGuard } from './role.guard';

interface Markers {
  /** @RequiredGroup(...) value. */
  group?: string;
  /** @RequireAdmin() present. */
  admin?: boolean;
}

/** The JSON body of the 403 `run` throws. */
function forbiddenBody(run: () => unknown): unknown {
  try {
    run();
  } catch (err) {
    return (err as ForbiddenException).getResponse();
  }
  throw new Error('the guard let the request through');
}

function makeContext(session: unknown, markers: Markers, adminGroup?: string) {
  const reflector = {
    getAllAndOverride: (key: string) =>
      key === REQUIRED_GROUP_KEY
        ? markers.group
        : key === REQUIRE_ADMIN_KEY
          ? markers.admin
          : undefined,
  } as unknown as Reflector;
  // The validated config as ConfigService hands it out (identity.keycloak after the prod overlay).
  const config = {
    get: (key: string) =>
      key === 'identity' ? { keycloak: adminGroup === undefined ? {} : { adminGroup } } : undefined,
  } as unknown as ConfigService<PolderConfig>;
  const guard = new RoleGuard(reflector, config);
  const context = {
    switchToHttp: () => ({
      getRequest: () => ({ session, method: 'GET', originalUrl: '/api/access-admin/roles' }),
    }),
    getHandler: () => undefined,
    getClass: () => undefined,
  } as unknown as ExecutionContext;
  return { guard, context };
}

describe('RoleGuard', () => {
  it('allows when no group marker is set', () => {
    const { guard, context } = makeContext({ sub: 'u1' }, {});
    expect(guard.canActivate(context)).toBe(true);
  });

  describe('@RequiredGroup(name)', () => {
    it('allows a member of the required group', () => {
      const { guard, context } = makeContext(
        { sub: 'u1', groups: ['Polder_Users'] },
        { group: 'Polder_Users' },
      );
      expect(guard.canActivate(context)).toBe(true);
    });

    it('forbids a non-member', () => {
      const { guard, context } = makeContext(
        { sub: 'u1', groups: ['Polder_Editors'] },
        { group: 'Polder_Users' },
      );
      expect(() => guard.canActivate(context)).toThrow(ForbiddenException);
    });

    it('fails closed when the session has no groups', () => {
      const { guard, context } = makeContext({ sub: 'u1' }, { group: 'Polder_Users' });
      expect(() => guard.canActivate(context)).toThrow(ForbiddenException);
    });

    it('fails closed when there is no session at all', () => {
      const { guard, context } = makeContext(undefined, { group: 'Polder_Users' });
      expect(() => guard.canActivate(context)).toThrow(ForbiddenException);
    });
  });

  describe('@RequireAdmin() — the configured adminGroup', () => {
    const ADMIN_GROUP = 'Polder_Admins';

    it('allows a member of the configured adminGroup', () => {
      const { guard, context } = makeContext(
        { sub: 'u1', groups: ['Polder_Users', ADMIN_GROUP] },
        { admin: true },
        ADMIN_GROUP,
      );
      expect(guard.canActivate(context)).toBe(true);
    });

    it('denies a user who is only in another group', () => {
      const { guard, context } = makeContext(
        { sub: 'u1', groups: ['Polder_Users'] },
        { admin: true },
        ADMIN_GROUP,
      );
      expect(() => guard.canActivate(context)).toThrow(`Access requires group "${ADMIN_GROUP}"`);
      expect(forbiddenBody(() => guard.canActivate(context))).toEqual({
        statusCode: 403,
        error: 'Forbidden',
        message: `Access requires group "${ADMIN_GROUP}"`,
        code: 'group_required',
      });
    });

    it('denies when there is no session', () => {
      const { guard, context } = makeContext(undefined, { admin: true }, ADMIN_GROUP);
      expect(() => guard.canActivate(context)).toThrow(ForbiddenException);
    });

    it('fails closed when no adminGroup is configured', () => {
      const { guard, context } = makeContext(
        { sub: 'u1', groups: ['Polder_Users', ADMIN_GROUP] },
        { admin: true },
      );
      expect(() => guard.canActivate(context)).toThrow('Admin access is not configured');
      expect(forbiddenBody(() => guard.canActivate(context))).toMatchObject({
        code: 'admin_not_configured',
      });
    });

    it('fails closed when adminGroup is an empty string', () => {
      const { guard, context } = makeContext({ sub: 'u1', groups: [''] }, { admin: true }, '');
      expect(() => guard.canActivate(context)).toThrow(ForbiddenException);
    });

    it('requires both groups when combined with @RequiredGroup', () => {
      const markers = { admin: true, group: 'Polder_Editors' };
      const onlyAdmin = makeContext({ sub: 'u1', groups: [ADMIN_GROUP] }, markers, ADMIN_GROUP);
      expect(() => onlyAdmin.guard.canActivate(onlyAdmin.context)).toThrow(
        'Access requires group "Polder_Editors"',
      );
      const both = makeContext(
        { sub: 'u1', groups: ['Polder_Editors', ADMIN_GROUP] },
        markers,
        ADMIN_GROUP,
      );
      expect(both.guard.canActivate(both.context)).toBe(true);
    });

    it('compares group names case-insensitively, like the access resolver', () => {
      const admin = makeContext(
        { sub: 'u1', groups: ['POLDER_ADMINS'] },
        { admin: true },
        ADMIN_GROUP,
      );
      expect(admin.guard.canActivate(admin.context)).toBe(true);
      const named = makeContext(
        { sub: 'u1', groups: ['POLDER_EDITORS'] },
        { group: 'Polder_Editors' },
      );
      expect(named.guard.canActivate(named.context)).toBe(true);
      const other = makeContext(
        { sub: 'u1', groups: ['Polder_Admins_Old'] },
        { admin: true },
        ADMIN_GROUP,
      );
      expect(() => other.guard.canActivate(other.context)).toThrow(ForbiddenException);
    });

    it('guards the access-admin API instead of a hardcoded group', () => {
      expect(Reflect.getMetadata(REQUIRE_ADMIN_KEY, AccessAdminController)).toBe(true);
      expect(Reflect.getMetadata(REQUIRED_GROUP_KEY, AccessAdminController)).toBeUndefined();
    });
  });
});

describe('RoleGuard in single-user mode (admin cookie, ADR 0011)', () => {
  function singleUser(isAdmin: boolean, markers: Markers) {
    const reflector = {
      getAllAndOverride: (key: string) =>
        key === REQUIRED_GROUP_KEY
          ? markers.group
          : key === REQUIRE_ADMIN_KEY
            ? markers.admin
            : undefined,
    } as unknown as Reflector;
    const config = { get: () => ({}) } as unknown as ConfigService<PolderConfig>;
    const sessions = {
      mode: 'single-user',
      isAdmin: () => isAdmin,
    } as unknown as AdminSessionService;
    const guard = new RoleGuard(reflector, config, sessions);
    const request = { method: 'PUT', originalUrl: '/api/settings' };
    const context = {
      switchToHttp: () => ({
        getRequest: () => request,
      }),
      getHandler: () => undefined,
      getClass: () => undefined,
    } as unknown as ExecutionContext;
    return { guard, context };
  }

  it('lets @RequireAdmin() through with a valid admin cookie, marked as the local admin', () => {
    const { guard, context } = singleUser(true, { admin: true });
    expect(guard.canActivate(context)).toBe(true);
    const req = context.switchToHttp().getRequest<{ localAdmin?: boolean }>();
    expect(req.localAdmin).toBe(true);
  });

  it('refuses @RequireAdmin() without one: 403 admin_required', () => {
    const { guard, context } = singleUser(false, { admin: true });
    expect(forbiddenBody(() => guard.canActivate(context))).toMatchObject({
      statusCode: 403,
      code: 'admin_required',
    });
  });

  it('keeps a route that also needs a group closed: there are no groups in this mode', () => {
    const { guard, context } = singleUser(true, { admin: true, group: 'Polder_Users' });
    expect(() => guard.canActivate(context)).toThrow(ForbiddenException);
  });

  it('leaves routes without markers alone', () => {
    const { guard, context } = singleUser(false, {});
    expect(guard.canActivate(context)).toBe(true);
  });
});
