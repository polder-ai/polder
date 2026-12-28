/**
 * Capabilities controller — exposes GET /api/config/capabilities.
 *
 * `assistantName`: the effective assistant name (runtime setting ??
 * `assistant.name`), read per request, always present, so the
 * web app can name the assistant in its own texts.
 *
 * `admin`: true only in single-user mode for a browser holding a valid
 * `polder_admin` cookie (AdminSessionService), for the web app's admin entry
 * and route guard; RoleGuard decides.
 *
 * `projects`: absent while `projects.enabled` is false; else the upload
 * limits and `available`, true when the user has the `documents` feature, the
 * gateway holds the filesystem agent's projects token, and the agent says it
 * serves projects (ProjectsService.capability, briefly cached).
 *
 * `uploads`: sent only together with `projects` (ADR 0020). `autoTarget` is `documents-folder`
 * for an administrator (the single-user admin cookie, or the OIDC admin group) while projects
 * are available and the filesystem agent reports a documents folder it can write to
 * (UploadsService.capability, briefly cached); `personal` (the inbox) for any other user while
 * projects are available; null otherwise.
 *
 * `incognito`: sent only together with `projects` (ADR 0020), absent while `incognito.enabled`
 * is false; `available` while projects are available and the user has `localChat` (the
 * `documents` feature is already part of projects' `available`).
 *
 * `agents`: the enabled agents with their manifest display names, in registry order (ADR 0025
 * step 4b), so the web app can order and name sources it has no text of its own for. Every
 * enabled agent, whatever this user's role grants; `access.sources` says what is granted. Ids
 * and names only, never an endpoint.
 *
 * `feedback`: present only while users may rate answers (runtime setting `feedback.enabled`, #299).
 *
 * `access`: the effective access of
 * THIS user — exactly what enforcement resolves for the session — and only
 * while access.enabled is true; without it the web app keeps its pre-RBAC
 * behavior. A user whose resolution is basis 'none' gets the 403
 * `no_access_role` every enforced route answers, which
 * the web app shows as "blocked". The response is per user, so it is never
 * cached: `Cache-Control: no-store`, on the 403 too.
 */

import { Controller, Get, Header, Inject, Logger, Optional, Req } from '@nestjs/common';
import type { CapabilitiesResponse } from '@polder-ai/shared-types';
import type { Request } from 'express';

import { AccessPolicyService } from '../access/access-policy.service';
import { AccessDeniedException } from '../access/access.errors';
import type { AccessRequest } from '../access/access.types';
import { AdminSessionService } from '../admin/admin-session.service';
import { type AssistantConfig, DEFAULT_ASSISTANT, GATEWAY_ASSISTANT } from '../common/assistant';
import { readSetting, type SettingSource } from '../common/setting-source';
import { ProjectsService } from '../projects/projects.service';
import { IncognitoService } from '../incognito/incognito.service';
import { SettingsService } from '../settings/settings.service';
import { UploadsService } from '../uploads/uploads.service';

@Controller('api/config')
export class CapabilitiesController {
  private readonly logger = new Logger(CapabilitiesController.name);

  constructor(
    private readonly policy: AccessPolicyService,
    /** The effective assistant, read per request; the default serves hand-built specs. */
    @Inject(GATEWAY_ASSISTANT)
    private readonly assistant: SettingSource<AssistantConfig> = DEFAULT_ASSISTANT,
    /** Single-user admin; absent in specs that build the controller by hand. */
    @Optional() private readonly adminSessions?: AdminSessionService,
    /** Projects; absent in specs that build the controller by hand. */
    @Optional() private readonly projects?: ProjectsService,
    /** Uploads into the documents folder; absent in specs that build the controller by hand. */
    @Optional() private readonly uploads?: UploadsService,
    /** Incognito sessions; absent in specs that build the controller by hand. */
    @Optional() private readonly incognito?: IncognitoService,
    /** Runtime settings; absent in specs that build the controller by hand. */
    @Optional() private readonly settings?: SettingsService,
  ) {}

  @Get('capabilities')
  @Header('Cache-Control', 'no-store')
  async capabilities(@Req() req: Request): Promise<CapabilitiesResponse> {
    const response: CapabilitiesResponse = {
      assistantName: readSetting(this.assistant).name,
      agents: this.policy.agentInfo(),
    };
    if (this.adminSessions?.isAdmin(req)) response.admin = true;
    if (this.settings?.effective().feedback.enabled) response.feedback = { enabled: true };
    if (!this.policy.enabled) return this.withProjects(req, response, true, true);

    const access = await this.policy.forRequest(req);
    if (access.basis === 'none') {
      // The same log line as a denial in AccessPolicyService: sub, route, code.
      const r = req as AccessRequest;
      this.logger.warn(
        `access denied: sub=${r.session?.sub ?? r.userId ?? '-'} route=GET /api/config/capabilities code=no_access_role`,
      );
      throw AccessDeniedException.noAccessRole();
    }
    return this.withProjects(
      req,
      { ...response, access },
      access.features.documents === true,
      access.features.localChat === true,
    );
  }

  /**
   * `response` with the projects capability, and the uploads and incognito ones next to it,
   * when projects are turned on. Incognito needs both `documents` and `localChat`.
   */
  private async withProjects(
    req: Request,
    response: CapabilitiesResponse,
    documentsGranted: boolean,
    chatGranted: boolean,
  ): Promise<CapabilitiesResponse> {
    const projects = await this.projects?.capability(documentsGranted);
    if (!projects) return response;
    const out: CapabilitiesResponse = { ...response, projects };
    const uploads = await this.uploads?.capability(req, projects);
    if (uploads) out.uploads = uploads;
    const incognito = this.incognito?.capability(projects.available, chatGranted);
    if (incognito) out.incognito = incognito;
    return out;
  }
}
