/**
 * Test helpers for the access module: settings, the service graph on an
 * in-memory database, and request stubs.
 *
 * NOTE: imported only from *.spec.ts files. Production code must not import it.
 */

import type { Request } from 'express';
import { DataSource } from 'typeorm';
import type { UpsertAccessRoleRequest } from '@polder-ai/shared-types';
import type { AccessConfig } from '../config/configuration';

import { AccessAuditEntity } from '../persistence/entities/access-audit.entity';
import { createInMemoryDataSource } from '../persistence/test-utils';

import { AccessAuditService } from './access-audit.service';
import { AccessPolicyService } from './access-policy.service';
import { AccessSeedService } from './access-seed.service';
import type { AccessSettings } from './access.settings';
import type { AccessActor } from './access.types';

export const ADMIN_GROUP = 'Polder_Admins';
export const REQUIRED_GROUP = 'Polder_Users';
/** Group of the custom role that customRole() builds; it starts with a test roleGroupPrefixes entry. */
export const CUSTOM_GROUP = 'Team_Finance';
/** Group-name prefixes of testSettings(): one for the application groups, one for team groups. */
export const ROLE_GROUP_PREFIXES = ['Polder_', 'Team_'];

export const ACTOR: AccessActor = { sub: 'admin-sub', name: 'admin', requestId: 'req-1' };

export function testSettings(
  over: Partial<Omit<AccessSettings, 'access'>> & { access?: Partial<AccessConfig> } = {},
): AccessSettings {
  const { access, ...rest } = over;
  return {
    access: {
      enabled: true,
      admission: 'requiredGroupOrRole',
      roleGroupPrefixes: [...ROLE_GROUP_PREFIXES],
      sessionsNotBefore: null,
      ...access,
    },
    keycloakEnabled: true,
    requiredGroup: REQUIRED_GROUP,
    adminGroup: ADMIN_GROUP,
    agents: ['confluence', 'jira', 'filesystem'],
    agentInfo: (rest.agents ?? ['confluence', 'jira', 'filesystem']).map((id) => ({
      id,
      displayName: TEST_AGENT_NAMES[id] ?? id,
    })),
    ...rest,
  };
}

/** Display names testSettings() gives the agents; another id is named by itself. */
export const TEST_AGENT_NAMES: Readonly<Record<string, string>> = {
  confluence: 'Confluence wiki',
  jira: 'Jira issues',
  filesystem: 'File shares',
  wiki: 'Team wiki',
};

export interface AccessHarness {
  ds: DataSource;
  settings: AccessSettings;
  audit: AccessAuditService;
  policy: AccessPolicyService;
  seed: AccessSeedService;
}

/** The access services on a fresh in-memory database; `seeded` runs the role seed first. */
export async function accessHarness(
  settings: AccessSettings = testSettings(),
  opts: { seeded?: boolean; ds?: DataSource } = {},
): Promise<AccessHarness> {
  const ds = opts.ds ?? (await createInMemoryDataSource());
  const audit = new AccessAuditService(ds.getRepository(AccessAuditEntity));
  const policy = new AccessPolicyService(settings, ds, audit);
  const seed = new AccessSeedService(settings, ds, policy, audit);
  if (opts.seeded !== false) seed.seed(1_000);
  return { ds, settings, audit, policy, seed };
}

/** A request as the AuthGuard leaves it. */
export function requestAs(
  groups: string[] | undefined,
  over: Partial<{ sub: string; method: string; url: string }> = {},
): Request {
  return {
    method: over.method ?? 'POST',
    originalUrl: over.url ?? '/api/chat/stream?x=1',
    url: over.url ?? '/api/chat/stream?x=1',
    headers: {},
    header: () => undefined,
    ...(groups === undefined
      ? {}
      : { session: { sub: over.sub ?? 'user-sub', authorized: true, groups, iat: 0, exp: 0 } }),
  } as unknown as Request;
}

/** A custom-role write body with sensible defaults. */
export function customRole(over: Partial<UpsertAccessRoleRequest> = {}): UpsertAccessRoleRequest {
  return {
    groupName: CUSTOM_GROUP,
    label: 'Finance',
    description: 'Files only',
    enabled: true,
    sources: ['filesystem'],
    features: { localChat: true, documents: false },
    ...over,
  };
}

/** Audit rows in write order: by time, then by insertion (rowid) within one millisecond. */
export async function auditRows(ds: DataSource): Promise<AccessAuditEntity[]> {
  return ds.query(
    `SELECT "id", "created_at" AS "createdAt", "actor_sub" AS "actorSub",
       "actor_name" AS "actorName", "action", "target_type" AS "targetType",
       "target_id" AS "targetId", "target_label" AS "targetLabel",
       "before_json" AS "beforeJson", "after_json" AS "afterJson", "request_id" AS "requestId"
     FROM "access_audit_log" ORDER BY "created_at", rowid`,
  );
}
