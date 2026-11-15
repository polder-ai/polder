/**
 * AccessAdminController — the admin API of roles and permissions under
 * /api/access-admin/**.
 *
 * Authorization: the global AuthGuard proves the session; the class-level
 * TrustedRequestGuard refuses a foreign Host or Origin (403
 * `untrusted_request`), RoleGuard + @RequireAdmin() admits only
 * identity.keycloak.adminGroup from the configuration, or in single-user mode
 * the local admin's cookie (plain 403 otherwise), and JsonBodyGuard refuses a
 * write whose body is not JSON (415). Deliberately NOT the access
 * policy: no role edit can lock an admin out of this API.
 *
 * Thin by design. access-admin.dto.ts parses the request shapes; every rule
 * (access-role.rules.ts), the optimistic `version` check, the audit row in the same
 * transaction and the cache invalidation live in AccessPolicyService. Its
 * AccessAdminExceptions pass through as the AccessAdminErrorBody
 * (`version_conflict` 409, `not_found` 404, …).
 */

import {
  Body,
  Controller,
  Delete,
  Get,
  HttpCode,
  HttpStatus,
  Param,
  Post,
  Put,
  Query,
  Req,
  UseGuards,
} from '@nestjs/common';
import type { Request } from 'express';
import type {
  AccessAuditPage,
  AccessExport,
  AccessImportResult,
  AccessPreviewResponse,
  AccessRole,
  AccessRoleSaveResponse,
  AccessRolesResponse,
  AccessStatusResponse,
} from '@polder-ai/shared-types';

import { RequireAdmin } from '../auth/required-group.decorator';
import { JsonBodyGuard } from '../admin/json-body.guard';
import { TrustedRequestGuard } from '../admin/trusted-request.guard';
import { RoleGuard } from '../auth/role.guard';

import {
  parseAuditQuery,
  parseImportRequest,
  parsePreviewRequest,
  parseUpsertRoleRequest,
} from './access-admin.dto';
import { AccessAuditService } from './access-audit.service';
import { AccessPolicyService } from './access-policy.service';
import { accessActorFrom } from './access.types';

@Controller('api/access-admin')
@UseGuards(TrustedRequestGuard, RoleGuard, JsonBodyGuard)
@RequireAdmin()
export class AccessAdminController {
  constructor(
    private readonly policy: AccessPolicyService,
    private readonly audit: AccessAuditService,
  ) {}

  @Get('status')
  status(): AccessStatusResponse {
    return this.policy.status();
  }

  /* ---- roles ------------------------------------------------------------ */

  @Get('roles')
  async listRoles(): Promise<AccessRolesResponse> {
    return { roles: await this.policy.listRoles() };
  }

  @Get('roles/:id')
  getRole(@Param('id') id: string): Promise<AccessRole> {
    return this.policy.getRole(id);
  }

  /** 201; the body must not carry a version. */
  @Post('roles')
  createRole(@Body() body: unknown, @Req() req: Request): Promise<AccessRoleSaveResponse> {
    return this.policy.createRole(parseUpsertRoleRequest(body), accessActorFrom(req));
  }

  /** Full replacement, guarded by the body's version (409 when stale). */
  @Put('roles/:id')
  updateRole(
    @Param('id') id: string,
    @Body() body: unknown,
    @Req() req: Request,
  ): Promise<AccessRoleSaveResponse> {
    return this.policy.updateRole(id, parseUpsertRoleRequest(body), accessActorFrom(req));
  }

  /** 204; custom roles only (400 `system_role`). */
  @Delete('roles/:id')
  @HttpCode(HttpStatus.NO_CONTENT)
  async deleteRole(@Param('id') id: string, @Req() req: Request): Promise<void> {
    await this.policy.deleteRole(id, accessActorFrom(req));
  }

  /* ---- preview, audit, export/import ------------------------------------ */

  /** The enforcement resolver for simulated memberships, also while access.enabled is false. */
  @Post('preview')
  @HttpCode(HttpStatus.OK)
  preview(@Body() body: unknown): Promise<AccessPreviewResponse> {
    return this.policy.preview(parsePreviewRequest(body));
  }

  @Get('audit')
  auditPage(@Query() query: unknown): Promise<AccessAuditPage> {
    return this.audit.page(parseAuditQuery(query));
  }

  /** Schema version 1: the roles. */
  @Get('export')
  exportPolicy(): Promise<AccessExport> {
    return this.policy.exportPolicy();
  }

  /** dryRun: the diff, nothing written. Otherwise one transaction with one `import.applied` audit row. */
  @Post('import')
  @HttpCode(HttpStatus.OK)
  async importPolicy(@Body() body: unknown, @Req() req: Request): Promise<AccessImportResult> {
    const { dryRun, data } = parseImportRequest(body);
    const policy = { roles: data.roles };
    return dryRun
      ? this.policy.planImport(policy)
      : this.policy.applyImport(policy, accessActorFrom(req));
  }
}
