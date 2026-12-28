/**
 * Unit and HTTP tests for CapabilitiesController.
 *
 *   - `assistantName`: the configured assistant name, always present (the
 *     default "Berta" when the controller is built by hand);
 *   - `access`: absent while
 *     access.enabled is false — the policy is not even asked — and equal to
 *     what the resolver gives the session while it is true, for the bases
 *     admin, role and default; basis none is the 403 `no_access_role` of
 *     every enforced route;
 *   - `projects`: what ProjectsService.capability gives for the user's
 *     `documents` feature (granted while access.enabled is false), absent when
 *     it gives nothing (projects turned off);
 *   - `Cache-Control: no-store` on the answer, the 403 included.
 */

import { Logger, type INestApplication } from '@nestjs/common';
import { Test } from '@nestjs/testing';
import type { EffectiveAccess } from '@polder-ai/shared-types';
import type { NextFunction, Request, Response } from 'express';
import request from 'supertest';

import { AccessPolicyService } from '../access/access-policy.service';
import { AccessDeniedException } from '../access/access.errors';
import {
  ACTOR,
  ADMIN_GROUP,
  REQUIRED_GROUP,
  accessHarness,
  customRole,
  requestAs,
  testSettings,
  type AccessHarness,
} from '../access/access.test-utils';

import type { AdminSessionService } from '../admin/admin-session.service';
import { GATEWAY_ASSISTANT } from '../common/assistant';
import type { ProjectsService } from '../projects/projects.service';
import type { IncognitoService } from '../incognito/incognito.service';
import type { SettingsService } from '../settings/settings.service';
import type { UploadsService } from '../uploads/uploads.service';

import { CapabilitiesController } from './capabilities.controller';

/** The enabled agents every policy below reports (testSettings() has the same). */
const AGENTS = [
  { id: 'confluence', displayName: 'Confluence wiki' },
  { id: 'jira', displayName: 'Jira issues' },
  { id: 'filesystem', displayName: 'File shares' },
];

/** A policy with the flag off whose forRequest must never be reached. */
function flagOff(): AccessPolicyService & { forRequest: jest.Mock } {
  return {
    enabled: false,
    agentInfo: () => AGENTS.map((a) => ({ ...a })),
    forRequest: jest.fn(async () => {
      throw new Error('forRequest must not be called while access.enabled is false');
    }),
  } as unknown as AccessPolicyService & { forRequest: jest.Mock };
}

describe('CapabilitiesController', () => {
  beforeEach(() => {
    // The seed's boot line.
    jest.spyOn(Logger.prototype, 'log').mockImplementation(() => undefined);
  });
  afterEach(() => {
    jest.restoreAllMocks();
  });

  describe('access.enabled false', () => {
    it('returns only the assistant name, without an access field, without asking the policy', async () => {
      const policy = flagOff();
      const res = await new CapabilitiesController(policy).capabilities(requestAs([]));
      expect(res).toEqual({ assistantName: 'Berta', agents: AGENTS });
      expect(res).not.toHaveProperty('access');
      expect(policy.forRequest).not.toHaveBeenCalled();
    });

    it('returns the configured assistant name', async () => {
      const controller = new CapabilitiesController(flagOff(), { name: 'Fien', gender: 'neutral' });
      expect(await controller.capabilities(requestAs([]))).toEqual({
        assistantName: 'Fien',
        agents: AGENTS,
      });
    });

    it('says admin: true only for a single-user admin (valid admin cookie)', async () => {
      const sessions = (admin: boolean) =>
        ({ isAdmin: () => admin }) as unknown as AdminSessionService;
      const as = (admin: boolean) =>
        new CapabilitiesController(flagOff(), undefined, sessions(admin)).capabilities(
          requestAs([]),
        );
      expect(await as(true)).toEqual({ assistantName: 'Berta', agents: AGENTS, admin: true });
      expect(await as(false)).toEqual({ assistantName: 'Berta', agents: AGENTS });
    });

    it('says that answers can be rated only while the runtime setting is on (#299)', async () => {
      let enabled = false;
      const settings = { effective: () => ({ feedback: { enabled } }) };
      const controller = new CapabilitiesController(
        flagOff(),
        undefined,
        undefined,
        undefined,
        undefined,
        undefined,
        settings as unknown as SettingsService,
      );
      expect(await controller.capabilities(requestAs([]))).not.toHaveProperty('feedback');
      enabled = true;
      const res = await controller.capabilities(requestAs([]));
      expect(res.feedback).toEqual({ enabled: true });
    });

    it('reads the assistant name per request (runtime settings)', async () => {
      let name = 'Fien';
      const controller = new CapabilitiesController(flagOff(), () => ({ name, gender: 'neutral' }));
      expect((await controller.capabilities(requestAs([]))).assistantName).toBe('Fien');
      name = 'Bram';
      expect((await controller.capabilities(requestAs([]))).assistantName).toBe('Bram');
    });
  });

  describe('projects', () => {
    const CAPABILITY = { available: true, maxFileSizeMb: 25, allowedExtensions: ['pdf'] };

    function projects(result: unknown): ProjectsService & { capability: jest.Mock } {
      return { capability: jest.fn(async () => result) } as unknown as ProjectsService & {
        capability: jest.Mock;
      };
    }

    it('access off: the projects capability for a user who has documents', async () => {
      const p = projects(CAPABILITY);
      const res = await new CapabilitiesController(flagOff(), undefined, undefined, p).capabilities(
        requestAs([]),
      );
      expect(res).toEqual({ assistantName: 'Berta', agents: AGENTS, projects: CAPABILITY });
      expect(p.capability).toHaveBeenCalledWith(true);
    });

    it('absent when projects are turned off', async () => {
      const res = await new CapabilitiesController(
        flagOff(),
        undefined,
        undefined,
        projects(undefined),
      ).capabilities(requestAs([]));
      expect(res).not.toHaveProperty('projects');
    });

    it('uploads (ADR 0020): next to projects only, with what UploadsService gives', async () => {
      const uploads = {
        capability: jest.fn(async () => ({ autoTarget: 'documents-folder' })),
      } as unknown as UploadsService & { capability: jest.Mock };
      const req = requestAs([]);
      const res = await new CapabilitiesController(
        flagOff(),
        undefined,
        undefined,
        projects(CAPABILITY),
        uploads,
      ).capabilities(req);
      expect(res.uploads).toEqual({ autoTarget: 'documents-folder' });
      expect(uploads.capability).toHaveBeenCalledWith(req, CAPABILITY);

      const off = await new CapabilitiesController(
        flagOff(),
        undefined,
        undefined,
        projects(undefined),
        uploads,
      ).capabilities(requestAs([]));
      expect(off).not.toHaveProperty('uploads');
      expect(uploads.capability).toHaveBeenCalledTimes(1);
    });

    it('incognito (ADR 0020): next to projects only, with what IncognitoService gives', async () => {
      const incognito = {
        capability: jest.fn(() => ({ available: true, idleMinutes: 30, maxBytes: 100 })),
      } as unknown as IncognitoService & { capability: jest.Mock };
      const res = await new CapabilitiesController(
        flagOff(),
        undefined,
        undefined,
        projects(CAPABILITY),
        undefined,
        incognito,
      ).capabilities(requestAs([]));
      expect(res.incognito).toEqual({ available: true, idleMinutes: 30, maxBytes: 100 });
      expect(incognito.capability).toHaveBeenCalledWith(true, true);

      const off = await new CapabilitiesController(
        flagOff(),
        undefined,
        undefined,
        projects(undefined),
        undefined,
        incognito,
      ).capabilities(requestAs([]));
      expect(off).not.toHaveProperty('incognito');
      expect(incognito.capability).toHaveBeenCalledTimes(1);
    });

    it('access on: asks with the role’s documents feature', async () => {
      jest.spyOn(Logger.prototype, 'warn').mockImplementation(() => undefined);
      const h = await accessHarness(testSettings());
      try {
        await h.policy.createRole(customRole(), ACTOR);
        const p = projects({ ...CAPABILITY, available: false });
        const controller = new CapabilitiesController(h.policy, undefined, undefined, p);
        // Finance has no documents.
        const finance = await controller.capabilities(requestAs(['Team_Finance']));
        expect(finance.projects?.available).toBe(false);
        expect(p.capability).toHaveBeenLastCalledWith(false);
        await controller.capabilities(requestAs([REQUIRED_GROUP]));
        expect(p.capability).toHaveBeenLastCalledWith(true);
      } finally {
        await h.ds.destroy();
      }
    });
  });

  describe('effective access (access.enabled true)', () => {
    let h: AccessHarness;
    let financeRoleId: string;

    beforeEach(async () => {
      jest.spyOn(Logger.prototype, 'warn').mockImplementation(() => undefined);
      h = await accessHarness(testSettings());
      const { role } = await h.policy.createRole(customRole(), ACTOR);
      financeRoleId = role.id;
    });
    afterEach(async () => {
      if (h.ds.isInitialized) await h.ds.destroy();
    });

    async function capabilitiesFor(groups: string[]) {
      return new CapabilitiesController(h.policy).capabilities(requestAs(groups));
    }

    it('lists every enabled agent with its display name, whatever the role grants', async () => {
      const res = await capabilitiesFor(['Team_Finance']);
      expect(res.agents).toEqual(AGENTS);
      expect(res.access?.sources).toEqual(['filesystem']);
    });

    it('lists a fourth agent of the registry by its manifest name (ADR 0025 step 4b)', async () => {
      const wiki = await accessHarness(
        testSettings({ agents: ['confluence', 'jira', 'filesystem', 'wiki'] }),
      );
      try {
        const res = await new CapabilitiesController(wiki.policy).capabilities(
          requestAs([REQUIRED_GROUP]),
        );
        expect(res.agents?.map((a) => a.id)).toEqual(['confluence', 'jira', 'filesystem', 'wiki']);
        expect(res.agents?.[3]).toEqual({ id: 'wiki', displayName: 'Team wiki' });
        // The seed gave the Standard role every agent enabled at the time.
        expect(res.access?.sources).toEqual(['confluence', 'jira', 'filesystem', 'wiki']);
      } finally {
        await wiki.ds.destroy();
      }
    });

    it.each([
      ['admin', [ADMIN_GROUP]],
      ['role', ['Team_Finance']],
      ['role', ['Team_Finance', REQUIRED_GROUP]],
      ['default', [REQUIRED_GROUP]],
    ])(
      'basis %s (%j): access equals the resolver result for the session',
      async (basis, groups) => {
        const res = await capabilitiesFor(groups);
        const resolved = await h.policy.forGroups(groups);
        expect(res.access).toEqual(resolved);
        expect(res.access?.basis).toBe(basis);
      },
    );

    it('shows the role in the resolved shape: Finance sees only the filesystem, no documents', async () => {
      const res = await capabilitiesFor(['team_finance']);
      expect(res.access).toEqual<EffectiveAccess>({
        basis: 'role',
        roles: [{ id: financeRoleId, label: 'Finance' }],
        sources: ['filesystem'],
        features: { localChat: true, documents: false },
        unavailable: [],
      });
    });

    it('memoizes the resolution on the request (one resolve per request)', async () => {
      const req = requestAs([ADMIN_GROUP]);
      const res = await new CapabilitiesController(h.policy).capabilities(req);
      expect((req as Request & { access?: EffectiveAccess }).access).toBe(res.access);
      expect(res.access?.sources).toEqual(['confluence', 'jira', 'filesystem']);
    });

    it('basis none: the 403 no_access_role, as on every enforced route', async () => {
      const denied = capabilitiesFor(['Domain Users']);
      await expect(denied).rejects.toBeInstanceOf(AccessDeniedException);
      await expect(denied).rejects.toMatchObject({
        body: { statusCode: 403, code: 'no_access_role' },
      });
    });

    it('a deactivated role no longer counts: the member without requiredGroup is blocked', async () => {
      await h.policy.updateRole(
        financeRoleId,
        { ...customRole({ enabled: false }), version: 1 },
        ACTOR,
      );
      await expect(capabilitiesFor(['Team_Finance'])).rejects.toMatchObject({
        body: { code: 'no_access_role' },
      });
      // …while with requiredGroup it falls back to the default role.
      expect((await capabilitiesFor(['Team_Finance', REQUIRED_GROUP])).access?.basis).toBe(
        'default',
      );
    });
  });

  describe('over HTTP', () => {
    let app: INestApplication;
    let h: AccessHarness | undefined;

    /** Stands in for the AuthGuard: the session groups come from a test header. */
    function fakeSession(req: Request, _res: Response, next: NextFunction): void {
      const header = req.header('x-test-groups');
      if (header !== undefined) {
        (req as Request & { session?: unknown }).session = {
          sub: 'u1',
          authorized: true,
          groups: header ? header.split(',') : [],
          iat: 0,
          exp: 0,
        };
      }
      next();
    }

    async function start(policy: AccessPolicyService): Promise<void> {
      const moduleRef = await Test.createTestingModule({
        controllers: [CapabilitiesController],
        providers: [
          { provide: AccessPolicyService, useValue: policy },
          { provide: GATEWAY_ASSISTANT, useValue: { name: 'Fien', gender: 'neutral' } },
        ],
      }).compile();
      app = moduleRef.createNestApplication({ logger: false });
      app.use(fakeSession);
      await app.init();
    }

    afterEach(async () => {
      await app?.close();
      if (h?.ds.isInitialized) await h.ds.destroy();
      h = undefined;
    });

    it('flag off: 200 without access, with Cache-Control: no-store', async () => {
      await start(flagOff());
      const res = await request(app.getHttpServer())
        .get('/api/config/capabilities')
        .set('x-test-groups', REQUIRED_GROUP);
      expect(res.status).toBe(200);
      expect(res.headers['cache-control']).toBe('no-store');
      expect(res.body).toEqual({ assistantName: 'Fien', agents: AGENTS });
    });

    it('flag on: 200 with the user’s access, with Cache-Control: no-store', async () => {
      jest.spyOn(Logger.prototype, 'warn').mockImplementation(() => undefined);
      h = await accessHarness(testSettings());
      await h.policy.createRole(customRole(), ACTOR);
      await start(h.policy);
      const res = await request(app.getHttpServer())
        .get('/api/config/capabilities')
        .set('x-test-groups', 'Team_Finance');
      expect(res.status).toBe(200);
      expect(res.headers['cache-control']).toBe('no-store');
      expect(res.body.access).toEqual(await h.policy.forGroups(['Team_Finance']));
      expect(res.body.assistantName).toBe('Fien');
    });

    it('flag on, basis none: 403 AccessDeniedBody no_access_role, still no-store', async () => {
      jest.spyOn(Logger.prototype, 'warn').mockImplementation(() => undefined);
      h = await accessHarness(testSettings());
      await start(h.policy);
      const res = await request(app.getHttpServer())
        .get('/api/config/capabilities')
        .set('x-test-groups', 'Domain Users');
      expect(res.status).toBe(403);
      expect(res.headers['cache-control']).toBe('no-store');
      expect(res.body).toMatchObject({ statusCode: 403, code: 'no_access_role' });
      // The message names nothing but the refusal itself.
      expect(JSON.stringify(res.body)).not.toContain('Domain Users');
      expect(JSON.stringify(res.body)).not.toContain(ADMIN_GROUP);
    });
  });
});
