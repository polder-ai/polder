/**
 * AccessPolicyService — roles and permissions at runtime.
 *
 * Enforcement: `forRequest(req)` resolves the user's EffectiveAccess once per
 * request (memoized on `req.access`); the asserts turn a missing grant into
 * an AccessDeniedException (403) and log the denial without any request
 * content. While config access.enabled is false every request gets the
 * legacy full access, against which the asserts are no-ops — one code path
 * for both states.
 *
 * Policy cache: roles are read from the database into memory on first use
 * and dropped on every write (`policyVersion` +1), so a change applies from
 * the next request on. One API process is assumed.
 *
 * Break-glass: the admin role comes from config, so members of
 * adminGroup are resolved even when the database cannot be read; everyone
 * else is refused with a 503 then (fail closed).
 *
 * Mutations (for the admin API): every write checks the role rules, bumps
 * the version under optimistic concurrency, writes its audit row in the same
 * transaction and invalidates the cache. Errors are AccessAdminExceptions.
 */

import { randomUUID } from 'node:crypto';
import { Inject, Injectable, Logger, ServiceUnavailableException } from '@nestjs/common';
import type { Request } from 'express';
import { DataSource } from 'typeorm';
import { ACCESS_MAX_CUSTOM_ROLES } from '@polder-ai/shared-types';
import type {
  AccessAdmittedVia,
  ApiErrorBody,
  AccessExport,
  AccessFeature,
  AccessImportResult,
  AccessPolicyData,
  AccessPreviewRequest,
  AccessPreviewResponse,
  AccessRole,
  AccessRoleRef,
  AccessRoleSaveResponse,
  AccessStatusResponse,
  AgentInfo,
  AgentSource,
  EffectiveAccess,
  UpsertAccessRoleRequest,
} from '@polder-ai/shared-types';

import { accessStatusLine } from '../config/configuration';
import { DATA_SOURCE } from '../persistence/persistence.module';

import { AccessAuditService } from './access-audit.service';
import { AccessAdminException, AccessDeniedException } from './access.errors';
import { exportRole, planImport, policyData } from './access-import';
import type { ImportContext, ImportPlan, ImportRulesContext } from './access-import';
import {
  admittedVia,
  compareRoles,
  legacyFullAccess,
  noAccess,
  normaliseGroup,
  resolveEffectiveAccess,
  resolveWithProvenance,
} from './access-resolver';
import type { AccessPolicyInput } from './access-resolver';
import { checkRoleWrite, roleNotices } from './access-role.rules';
import { ACCESS_SETTINGS } from './access.settings';
import type { AccessSettings } from './access.settings';
import { accessReader, runAccessTransaction } from './access-store';
import type { AccessStore } from './access-store';
import type { AccessActor, AccessRequest } from './access.types';

interface PolicySnapshot {
  roles: AccessRole[];
}

function deepFreeze<T>(value: T): T {
  if (value !== null && typeof value === 'object') {
    for (const v of Object.values(value)) deepFreeze(v);
    Object.freeze(value);
  }
  return value;
}

function roleRef(role: AccessRoleRef): AccessRoleRef {
  return { id: role.id, label: role.label };
}

/** Admin, default, then custom roles by label: the order of every role list. */
function sortRoles(roles: readonly AccessRole[]): AccessRole[] {
  const rank = { admin: 0, default: 1, custom: 2 } as const;
  return [...roles].sort((a, b) => rank[a.kind] - rank[b.kind] || compareRoles(a, b));
}

@Injectable()
export class AccessPolicyService {
  private readonly logger = new Logger(AccessPolicyService.name);
  private snapshot: PolicySnapshot | null = null;
  private version = 0;
  /** Built on first use. */
  private legacy: EffectiveAccess | null = null;

  constructor(
    @Inject(ACCESS_SETTINGS) private readonly settings: AccessSettings,
    @Inject(DATA_SOURCE) private readonly ds: DataSource,
    private readonly audit: AccessAuditService,
  ) {}

  /** config access.enabled (fixed until the API restarts). */
  get enabled(): boolean {
    return this.settings.access.enabled;
  }

  /** +1 on every policy write since the API started. */
  get policyVersion(): number {
    return this.version;
  }

  /**
   * LEGACY_FULL_ACCESS: what forRequest() returns while access.enabled is
   * false — all configured agents and every feature. Frozen and shared.
   */
  get legacyFullAccess(): EffectiveAccess {
    this.legacy ??= deepFreeze(legacyFullAccess({ agents: this.settings.agents }));
    return this.legacy;
  }

  /**
   * Drops the cached policy; the next read reloads it. Called after every
   * write (and by the seed).
   */
  invalidate(): void {
    this.version += 1;
    this.snapshot = null;
  }

  /* ---- enforcement (chat, ask, media, documents, capabilities) ------------- */

  /**
   * The effective access of this request's user, resolved once per request
   * from `req.session.groups` (memoized on `req.access`). Legacy full access
   * while the flag is off. Throws ServiceUnavailableException (503) when the
   * policy cannot be read and the user is not an admin.
   */
  async forRequest(req: Request): Promise<EffectiveAccess> {
    const r = req as AccessRequest;
    if (r.access) return r.access;
    const access = await this.forGroups(r.session?.groups ?? []);
    r.access = access;
    return access;
  }

  /** forRequest() for a bare group list (same flag handling, no memo). */
  async forGroups(groups: readonly string[]): Promise<EffectiveAccess> {
    if (!this.enabled) return this.legacyFullAccess;
    let snapshot: PolicySnapshot;
    try {
      snapshot = this.policy();
    } catch (err) {
      const reason = err instanceof Error ? err.message : String(err);
      if (this.isAdminMember(groups)) {
        this.logger.error(`access policy unreadable (${reason}); admin resolved from config only`);
        return resolveEffectiveAccess({ ...this.policyInput({ roles: [] }), groups });
      }
      this.logger.error(`access policy unreadable (${reason}); request refused`);
      throw new ServiceUnavailableException({
        statusCode: 503,
        code: 'access_policy_unavailable',
        message: 'The access policy is temporarily unavailable. Please try again later.',
      } satisfies ApiErrorBody);
    }
    return resolveEffectiveAccess({ ...this.policyInput(snapshot), groups });
  }

  /**
   * 403 `no_access_role` for basis 'none', 403 `feature_not_granted` when the
   * feature is off (also when granted but unavailable). `req` only feeds the
   * denial log line.
   */
  assertFeature(access: EffectiveAccess, feature: AccessFeature, req?: Request): void {
    this.assertAdmitted(access, req);
    if (access.features[feature] !== true) {
      const reason = access.unavailable.find((u) => u.feature === feature)?.reason;
      this.deny(AccessDeniedException.feature(feature, reason), req);
    }
  }

  /**
   * The sources a local question may fan out to: omitted (undefined/null) →
   * every granted source; explicit → exactly those (deduplicated), each of
   * which must be granted, else 403 `source_not_granted`. Unknown source
   * names are the DTO's 400, not checked here.
   */
  resolveSources(
    access: EffectiveAccess,
    requested?: readonly AgentSource[] | null,
    req?: Request,
  ): AgentSource[] {
    this.assertAdmitted(access, req);
    if (requested === undefined || requested === null) return [...access.sources];
    const out: AgentSource[] = [];
    for (const source of requested) {
      if (!access.sources.includes(source)) {
        this.deny(AccessDeniedException.source(source, this.displayName(source)), req);
      }
      if (!out.includes(source)) out.push(source);
    }
    return out;
  }

  /** Refuses a caller without an access role (403 no_access_role); logs the denial. */
  assertAdmitted(access: EffectiveAccess, req?: Request): void {
    if (access.basis === 'none') this.deny(AccessDeniedException.noAccessRole(), req);
  }

  /** 403 `source_not_granted` unless `source` is granted (media). */
  assertSource(access: EffectiveAccess, source: string, req?: Request): void {
    this.assertAdmitted(access, req);
    if (!access.sources.includes(source)) {
      this.deny(AccessDeniedException.source(source, this.displayName(source)), req);
    }
  }

  /**
   * The enabled agents with their display names, in registry order (CapabilitiesResponse.agents):
   * every enabled agent, whatever a role grants.
   */
  agentInfo(): AgentInfo[] {
    return this.settings.agentInfo.map((a) => ({ ...a }));
  }

  /** The enabled agent ids, in registry order: the names a question or a media request may use. */
  agentIds(): readonly AgentSource[] {
    return this.settings.agents;
  }

  private displayName(source: string): string | undefined {
    return this.settings.agentInfo.find((a) => a.id === source)?.displayName;
  }

  /** Logs a denial (sub, route, code, feature/source — never request content) and throws it. */
  private deny(err: AccessDeniedException, req?: Request): never {
    const r = req as AccessRequest | undefined;
    const sub = r?.session?.sub ?? r?.userId ?? '-';
    const route = r ? `${r.method} ${(r.originalUrl ?? r.url ?? '').split('?')[0]}` : '-';
    const b = err.body;
    const subject = b.feature ? ` feature=${b.feature}` : b.source ? ` source=${b.source}` : '';
    this.logger.warn(`access denied: sub=${sub} route=${route} code=${b.code}${subject}`);
    throw err;
  }

  /* ---- login (auth) ------------------------------------------------------ */

  /**
   * The login gate for a user's groups (all claim groups, before filtering).
   * Flag off: the pre-RBAC gate, unchanged — exact membership of
   * requiredGroup. Flag on: adminGroup, then requiredGroup, then
   * (requiredGroupOrRole) an active custom role, case-insensitive. Null =
   * refuse. adminGroup/requiredGroup need no database; the role check throws
   * when the policy cannot be read (fail closed).
   */
  async admit(groups: readonly string[]): Promise<AccessAdmittedVia | null> {
    const { requiredGroup, adminGroup, keycloakEnabled } = this.settings;
    if (!this.enabled) {
      return requiredGroup !== null && groups.includes(requiredGroup) ? 'required_group' : null;
    }
    const base = {
      groups,
      admission: this.settings.access.admission,
      keycloakEnabled,
      requiredGroup,
      adminGroup,
    };
    const direct = admittedVia({ ...base, roles: [] });
    if (direct !== null || base.admission !== 'requiredGroupOrRole') return direct;
    return admittedVia({ ...base, roles: this.policy().roles });
  }

  /**
   * The groups the session cookie may carry (bounded by ACCESS_MAX_CUSTOM_ROLES):
   * requiredGroup and adminGroup, plus — flag on only — the group of every custom role,
   * active or not (so (de)activating a role applies without a new login)
   * whose name still starts with an access.roleGroupPrefixes entry, sorted.
   * Spelling as configured/entered; compare case-insensitively. Throws when the
   * policy cannot be read: dropping role groups silently could move a user
   * to the broader default role.
   */
  async boundGroupNames(): Promise<string[]> {
    const out = [this.settings.requiredGroup, this.settings.adminGroup].filter(
      (g): g is string => g !== null,
    );
    if (!this.enabled) return out;
    const seen = new Set(out.map(normaliseGroup));
    const prefixes = this.settings.access.roleGroupPrefixes.map((p) => p.toLowerCase());
    const roleGroups: string[] = [];
    for (const role of this.policy().roles) {
      if (role.kind !== 'custom' || role.groupName === null) continue;
      const norm = normaliseGroup(role.groupName);
      if (seen.has(norm) || !prefixes.some((p) => norm.startsWith(p))) continue;
      seen.add(norm);
      roleGroups.push(role.groupName);
    }
    // Sorted, so the same memberships always give the same cookie.
    roleGroups.sort((a, b) => normaliseGroup(a).localeCompare(normaliseGroup(b)));
    return [...out, ...roleGroups];
  }

  /* ---- admin reads --------------------------------------------------------- */

  status(): AccessStatusResponse {
    const { access } = this.settings;
    return {
      enabled: access.enabled,
      admission: access.admission,
      roleGroupPrefixes: [...access.roleGroupPrefixes],
      agents: [...this.settings.agents],
      requiredGroup: this.settings.requiredGroup,
      adminGroup: this.settings.adminGroup,
      sessionsNotBefore:
        access.sessionsNotBefore === null ? null : new Date(access.sessionsNotBefore).toISOString(),
      policyVersion: this.version,
    };
  }

  /** The boot-log line: `access: enabled=… admission=… roles=<stored>`. */
  statusLine(): string {
    try {
      return accessStatusLine(this.settings.access, { roles: this.policy().roles.length });
    } catch {
      return `${accessStatusLine(this.settings.access, { roles: 0 })} policy=unreadable`;
    }
  }

  /** Admin, default, then custom roles by label. */
  async listRoles(): Promise<AccessRole[]> {
    return structuredClone(sortRoles(this.policy().roles));
  }

  /** 404 `not_found` for an unknown id. */
  async getRole(id: string): Promise<AccessRole> {
    const role = this.policy().roles.find((r) => r.id === id);
    if (!role) throw AccessAdminException.notFound('This role does not exist (any more).');
    return structuredClone(role);
  }

  /**
   * "What would a user with these memberships get?" — the same
   * resolver as enforcement, also while the flag is off. Unknown role id:
   * 404 `not_found`; a system role id: 400 `invalid` (use the flags).
   */
  async preview(request: AccessPreviewRequest): Promise<AccessPreviewResponse> {
    const snapshot = this.policy();
    const { requiredGroup, adminGroup } = this.settings;
    const free = (request.groups ?? []).filter((g) => typeof g === 'string' && g.trim() !== '');
    const groups = [...free];
    for (const [i, id] of (request.roleIds ?? []).entries()) {
      const role = snapshot.roles.find((r) => r.id === id);
      if (!role) throw AccessAdminException.notFound(`Unknown role: ${id}.`);
      if (role.kind !== 'custom' || role.groupName === null) {
        throw AccessAdminException.invalid(
          `roleIds[${i}]`,
          'Choose Administrator and Standard with the adminGroup and requiredGroup flags.',
        );
      }
      groups.push(role.groupName);
    }
    if (request.inRequiredGroup === true && requiredGroup !== null) groups.push(requiredGroup);
    if (request.inAdminGroup === true && adminGroup !== null) groups.push(adminGroup);

    const input = { ...this.policyInput(snapshot), groups };
    const known = new Set(
      [requiredGroup, adminGroup]
        .filter((g): g is string => g !== null)
        .concat(
          snapshot.roles
            .filter((r) => r.kind === 'custom' && r.enabled && r.groupName !== null)
            .map((r) => r.groupName as string),
        )
        .map(normaliseGroup),
    );
    const unmatched: string[] = [];
    const seen = new Set<string>();
    for (const g of free) {
      const norm = normaliseGroup(g);
      if (known.has(norm) || seen.has(norm)) continue;
      seen.add(norm);
      unmatched.push(g.trim());
    }

    const via = admittedVia({ ...input, admission: this.settings.access.admission });
    if (via === null) {
      return {
        admitted: false,
        admittedVia: null,
        access: noAccess(),
        provenance: { sources: [], features: [], ignored: [] },
        unmatchedGroups: unmatched,
      };
    }
    const { access, provenance } = resolveWithProvenance(input);
    return { admitted: true, admittedVia: via, access, provenance, unmatchedGroups: unmatched };
  }

  /** GET /export: the whole policy, diff-friendly (no ids or bookkeeping). */
  async exportPolicy(now: number = Date.now()): Promise<AccessExport> {
    const snapshot = this.policy();
    return {
      schemaVersion: 1,
      exportedAt: new Date(now).toISOString(),
      ...policyData(snapshot.roles),
    };
  }

  /** POST /import with dryRun: the changes an apply would make; writes nothing. */
  async planImport(data: AccessPolicyData): Promise<AccessImportResult> {
    const plan = planImport(data, this.importContext(this.policy().roles));
    return importResult(plan, true, null);
  }

  /* ---- mutations ------------------------------------------------------------ */

  /**
   * POST /roles: a new custom role. Throws 400 `invalid` (with `field`),
   * 409 `duplicate` (group or label in use), 400 `too_many_roles`.
   */
  async createRole(
    input: UpsertAccessRoleRequest,
    actor: AccessActor,
    now: number = Date.now(),
  ): Promise<AccessRoleSaveResponse> {
    if (input?.version !== undefined) {
      throw AccessAdminException.invalid('version', 'A new role has no version yet.');
    }
    const created = this.write((store) => {
      const roles = store.roles();
      if (roles.filter((r) => r.kind === 'custom').length >= ACCESS_MAX_CUSTOM_ROLES) {
        throw AccessAdminException.tooManyRoles(ACCESS_MAX_CUSTOM_ROLES);
      }
      const clean = checkRoleWrite(input, {
        ...this.rulesContext(),
        kind: 'custom',
        stored: null,
        others: roles,
      });
      const role: AccessRole = {
        id: randomUUID(),
        kind: 'custom',
        ...clean,
        version: 1,
        createdAt: now,
        updatedAt: now,
        updatedBy: actor.sub,
      };
      store.insertRole(role);
      this.audit.record(
        store,
        actor,
        {
          targetType: 'role',
          action: 'role.created',
          target: roleRef(role),
          before: null,
          after: role,
        },
        now,
      );
      return role;
    });
    return { role: structuredClone(created), notices: roleNotices(null, created) };
  }

  /**
   * PUT /roles/:id: full replacement, guarded by `input.version`. Throws 404
   * `not_found`, 409 `version_conflict`, 400 `invalid`/`immutable` (the
   * admin role: nothing; the default role: not its binding or enabled),
   * 409 `duplicate`.
   */
  async updateRole(
    id: string,
    input: UpsertAccessRoleRequest,
    actor: AccessActor,
    now: number = Date.now(),
  ): Promise<AccessRoleSaveResponse> {
    if (typeof input?.version !== 'number' || !Number.isInteger(input.version)) {
      throw AccessAdminException.invalid('version', 'Send the version of the role you edited.');
    }
    const expected = input.version;
    const { before, after } = this.write((store) => {
      const stored = store.role(id);
      if (!stored) throw AccessAdminException.notFound('This role does not exist (any more).');
      if (stored.version !== expected) throw AccessAdminException.versionConflict();
      const clean = checkRoleWrite(input, {
        ...this.rulesContext(),
        kind: stored.kind,
        stored: exportRole(stored),
        others: store.roles().filter((r) => r.id !== id),
      });
      const next: AccessRole = {
        ...stored,
        ...clean,
        version: stored.version + 1,
        updatedAt: now,
        updatedBy: actor.sub,
      };
      if (!store.updateRole(next, stored.version)) throw AccessAdminException.versionConflict();
      this.audit.record(
        store,
        actor,
        {
          targetType: 'role',
          action: 'role.updated',
          target: roleRef(next),
          before: stored,
          after: next,
        },
        now,
      );
      return { before: stored, after: next };
    });
    return { role: structuredClone(after), notices: roleNotices(before, after) };
  }

  /** DELETE /roles/:id: custom roles only. Throws 404 `not_found`, 400 `system_role`. */
  async deleteRole(id: string, actor: AccessActor, now: number = Date.now()): Promise<void> {
    this.write((store) => {
      const stored = store.role(id);
      if (!stored) throw AccessAdminException.notFound('This role does not exist (any more).');
      if (stored.kind !== 'custom') throw AccessAdminException.systemRole();
      store.deleteRole(id);
      this.audit.record(
        store,
        actor,
        {
          targetType: 'role',
          action: 'role.deleted',
          target: roleRef(stored),
          before: stored,
          after: null,
        },
        now,
      );
    });
  }

  /**
   * POST /import without dryRun: replaces the policy in ONE transaction with
   * one `import.applied` audit row (auditId null when nothing changed).
   * Throws the same AccessAdminExceptions as the role writes.
   */
  async applyImport(
    data: AccessPolicyData,
    actor: AccessActor,
    now: number = Date.now(),
  ): Promise<AccessImportResult> {
    const { plan, auditId } = this.write((store) => {
      const plan = planImport(data, this.importContext(store.roles()));
      if (!plan.changed) return { plan, auditId: null };
      for (const id of plan.writes.remove) store.deleteRole(id);
      for (const u of plan.writes.update) {
        const stored = store.role(u.id);
        if (!stored) throw AccessAdminException.versionConflict();
        const next: AccessRole = {
          ...stored,
          ...u.next,
          id: stored.id,
          kind: stored.kind,
          version: stored.version + 1,
          updatedAt: now,
          updatedBy: actor.sub,
        };
        if (!store.updateRole(next, u.version)) throw AccessAdminException.versionConflict();
      }
      for (const role of plan.writes.create) {
        store.insertRole({
          id: randomUUID(),
          ...role,
          version: 1,
          createdAt: now,
          updatedAt: now,
          updatedBy: actor.sub,
        });
      }
      const auditId = this.audit.record(
        store,
        actor,
        { targetType: 'import', action: 'import.applied', before: plan.before, after: plan.after },
        now,
      );
      return { plan, auditId };
    });
    return importResult(plan, false, auditId);
  }

  /* ---- internals -------------------------------------------------------------- */

  /** The cached policy; loads it synchronously when the cache is empty. Throws when unreadable. */
  private policy(): PolicySnapshot {
    if (!this.snapshot) {
      const store = accessReader(this.ds);
      this.snapshot = deepFreeze({ roles: store.roles() });
    }
    return this.snapshot;
  }

  /** Runs one write transaction and drops the cache after it committed. */
  private write<T>(body: (store: AccessStore) => T): T {
    const result = runAccessTransaction(this.ds, body);
    this.invalidate();
    return result;
  }

  private policyInput(snapshot: PolicySnapshot): AccessPolicyInput {
    return {
      keycloakEnabled: this.settings.keycloakEnabled,
      requiredGroup: this.settings.requiredGroup,
      adminGroup: this.settings.adminGroup,
      roles: snapshot.roles,
      agents: this.settings.agents,
    };
  }

  private rulesContext(): ImportRulesContext {
    return {
      agents: this.settings.agents,
      roleGroupPrefixes: this.settings.access.roleGroupPrefixes,
      requiredGroup: this.settings.requiredGroup,
      adminGroup: this.settings.adminGroup,
    };
  }

  private importContext(roles: readonly AccessRole[]): ImportContext {
    return { stored: roles, rules: this.rulesContext() };
  }

  private isAdminMember(groups: readonly string[]): boolean {
    const admin = this.settings.adminGroup;
    if (admin === null) return false;
    const norm = normaliseGroup(admin);
    return groups.some((g) => typeof g === 'string' && normaliseGroup(g) === norm);
  }
}

function importResult(
  plan: ImportPlan,
  dryRun: boolean,
  auditId: string | null,
): AccessImportResult {
  return {
    dryRun,
    roles: plan.roles,
    unchangedRoles: plan.unchangedRoles,
    notices: plan.notices,
    auditId,
  };
}
