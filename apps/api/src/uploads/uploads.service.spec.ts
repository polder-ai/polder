/**
 * UploadsService.capability and isAdministrator (ADR 0020, #251): `documents-folder` only for an
 * administrator while projects are available and the agent reports a writable documents folder
 * (cached); null for everyone else, and for an admin whose folder cannot take files. The agent's
 * answers are synthetic.
 */

import { ConfigService } from '@nestjs/config';
import type { ProjectsCapability } from '@polder-ai/shared-types';
import type { Request } from 'express';
import type { Repository } from 'typeorm';

import type { AdminSessionService } from '../admin/admin-session.service';
import type { PolderConfig, ProjectsConfig } from '../config/configuration';
import type { IndexStatusClient } from '../index-status/index-status.client';
import type { UploadEntity } from '../persistence/entities/upload.entity';
import type { ProjectsAgentClient } from '../projects/projects.client';
import type { ProjectsService } from '../projects/projects.service';

import { UPLOADS_FOLDER_CACHE_MS, UploadsService, isAdministrator } from './uploads.service';

const AVAILABLE: ProjectsCapability = {
  available: true,
  maxFileSizeMb: 25,
  allowedExtensions: ['pdf'],
};

function oidcConfig(adminGroup?: string): ConfigService<PolderConfig> {
  return new ConfigService({ identity: { keycloak: { enabled: true, adminGroup } } });
}

function withGroups(groups?: unknown[]): Request {
  return (groups === undefined ? {} : { session: { groups } }) as unknown as Request;
}

function singleUser(admin: boolean): AdminSessionService {
  return { mode: 'single-user', isAdmin: () => admin } as unknown as AdminSessionService;
}

function agentStatus(uploadsFolder: unknown): unknown {
  return { index: { roots: [], run: null, uploads_folder: uploadsFolder } };
}

describe('isAdministrator', () => {
  it('single-user mode: the admin cookie and nothing else', () => {
    const config = oidcConfig('Polder_Admins');
    expect(isAdministrator(withGroups(['Polder_Admins']), config, singleUser(false))).toBe(false);
    expect(isAdministrator(withGroups(), config, singleUser(true))).toBe(true);
  });

  it('OIDC: the admin group, case-insensitively; no group configured means nobody', () => {
    expect(isAdministrator(withGroups(['polder_admins']), oidcConfig('Polder_Admins'))).toBe(true);
    expect(isAdministrator(withGroups(['Polder_Users']), oidcConfig('Polder_Admins'))).toBe(false);
    expect(isAdministrator(withGroups(), oidcConfig('Polder_Admins'))).toBe(false);
    expect(isAdministrator(withGroups([42, null]), oidcConfig('Polder_Admins'))).toBe(false);
    expect(isAdministrator(withGroups(['']), oidcConfig(''))).toBe(false);
    expect(isAdministrator(withGroups(['x']), oidcConfig(undefined))).toBe(false);
  });
});

describe('UploadsService.capability', () => {
  let status: jest.Mock;

  function service(admin: boolean): UploadsService {
    return new UploadsService(
      { enabled: true } as ProjectsConfig,
      {} as Repository<UploadEntity>,
      {} as ProjectsService,
      {} as ProjectsAgentClient,
      { status } as unknown as IndexStatusClient,
      oidcConfig('Polder_Admins'),
      singleUser(admin),
    );
  }

  beforeEach(() => {
    status = jest.fn().mockResolvedValue(agentStatus('/srv/docs/Polder uploads'));
  });
  afterEach(() => jest.useRealTimers());

  it('offers the documents folder to an admin while the agent can write there', async () => {
    const svc = service(true);
    expect(await svc.capability(withGroups(), AVAILABLE)).toEqual({
      autoTarget: 'documents-folder',
    });
  });

  it('offers the personal inbox to a user who is not an admin, without asking the agent', async () => {
    expect(await service(false).capability(withGroups(), AVAILABLE)).toEqual({
      autoTarget: 'personal',
    });
    expect(status).not.toHaveBeenCalled();
  });

  it('offers nothing while projects are unavailable, to admins and other users', async () => {
    const off = { ...AVAILABLE, available: false };
    expect(await service(true).capability(withGroups(), off)).toEqual({ autoTarget: null });
    expect(await service(false).capability(withGroups(), off)).toEqual({ autoTarget: null });
    expect(status).not.toHaveBeenCalled();
  });

  it.each([
    ['a read-only folder', () => Promise.resolve(agentStatus(null))],
    ['an agent that predates uploads', () => Promise.resolve({ index: { roots: [], run: null } })],
    ['an unreachable agent', () => Promise.reject(new Error('unreachable'))],
    ['a malformed answer', () => Promise.resolve({ index: 'nope' })],
  ])('offers nothing to an admin with %s', async (_label, answer) => {
    status.mockImplementation(answer);
    expect(await service(true).capability(withGroups(), AVAILABLE)).toEqual({ autoTarget: null });
  });

  it('asks the agent at most once per cache period', async () => {
    jest.useFakeTimers({ now: 1_000_000 });
    const svc = service(true);
    await svc.capability(withGroups(), AVAILABLE);
    await svc.capability(withGroups(), AVAILABLE);
    expect(status).toHaveBeenCalledTimes(1);
    jest.setSystemTime(1_000_000 + UPLOADS_FOLDER_CACHE_MS + 1);
    await svc.capability(withGroups(), AVAILABLE);
    expect(status).toHaveBeenCalledTimes(2);
  });
});
