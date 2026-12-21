/**
 * The write rules of a role (contract UpsertAccessRoleRequest) and the
 * non-blocking notices after a save.
 *
 * Pure. AccessPolicyService runs these inside the write transaction for
 * every create, update and import, so the stored policy always satisfies
 * them whoever calls the service; the admin controller only parses the body
 * shape (unknown keys, types) before handing it over. The first broken rule
 * throws an AccessAdminException with `field` set.
 */

import {
  ACCESS_DESCRIPTION_MAX_LENGTH,
  ACCESS_GROUP_NAME_MAX_LENGTH,
  ACCESS_GROUP_NAME_PATTERN,
  ACCESS_LABEL_MAX_LENGTH,
} from '@polder-ai/shared-types';
import type {
  AccessExportRole,
  AccessRoleFeatures,
  AccessRoleKind,
  AccessRoleNotice,
  AgentSource,
  UpsertAccessRoleRequest,
} from '@polder-ai/shared-types';

import { AccessAdminException } from './access.errors';
import { ADMIN_ROLE_LABEL, normaliseGroup } from './access-resolver';

/** The policy fields of a role write: the request without its concurrency token. */
export type AccessRoleInput = Omit<UpsertAccessRoleRequest, 'version'>;

export interface RoleRulesContext {
  /** Kind of the role being written. */
  kind: AccessRoleKind;
  /** The stored role this write replaces; null for a new role. */
  stored: AccessExportRole | null;
  /** Every other role of the resulting policy, for label and group uniqueness. */
  others: readonly Pick<AccessExportRole, 'kind' | 'groupName' | 'label'>[];
  /**
   * The enabled agents: the only sources a write can add. A source the stored role already
   * holds may stay even when its agent is not enabled (any more).
   */
  agents: readonly AgentSource[];
  roleGroupPrefixes: readonly string[];
  requiredGroup: string | null;
  adminGroup: string | null;
  /** Prefix for error fields, e.g. "roles[3]." for an import. */
  fieldPrefix?: string;
}

const ADMIN_IMMUTABLE = 'The Administrator role cannot be changed.';

/** The admin role as the seed writes it; the reference when no admin row exists. */
function canonicalAdmin(): AccessExportRole {
  return {
    kind: 'admin',
    groupName: null,
    label: ADMIN_ROLE_LABEL,
    description: '',
    enabled: true,
    sources: 'all',
    features: { localChat: true, documents: true },
  };
}

function sameFeatures(a: AccessRoleFeatures, b: AccessRoleFeatures): boolean {
  return a.localChat === b.localChat && a.documents === b.documents;
}

/**
 * Checks one role write and returns it normalized: groupName, label and
 * description trimmed, only the known keys kept. Throws the first broken
 * rule as AccessAdminException (400 invalid/immutable, 409 duplicate).
 */
export function checkRoleWrite(input: AccessRoleInput, ctx: RoleRulesContext): AccessRoleInput {
  const p = ctx.fieldPrefix ?? '';
  const invalid = (field: string, message: string): AccessAdminException =>
    AccessAdminException.invalid(p + field, message);

  if (!input || typeof input !== 'object') {
    throw AccessAdminException.invalid(p.replace(/\.$/, '') || 'body', 'The role is missing.');
  }

  // ---- shapes ---------------------------------------------------------
  let groupName: string | null = null;
  if (input.groupName !== null && input.groupName !== undefined) {
    if (typeof input.groupName !== 'string') {
      throw invalid('groupName', 'The group must be text.');
    }
    groupName = input.groupName.trim();
  }
  if (typeof input.label !== 'string') {
    throw invalid('label', 'The name must be text.');
  }
  const label = input.label.trim();
  if (typeof input.description !== 'string') {
    throw invalid('description', 'The description must be text.');
  }
  const description = input.description.trim();
  if (typeof input.enabled !== 'boolean') {
    throw invalid('enabled', 'Enabled must be true or false.');
  }
  const features = checkFeatures(input.features, invalid);
  if (input.sources !== 'all' && !Array.isArray(input.sources)) {
    throw invalid('sources', 'The sources must be a list.');
  }

  // ---- the admin role: nothing may change -----------------------------
  if (ctx.kind === 'admin') {
    const ref = ctx.stored ?? canonicalAdmin();
    const immutable = (field: string): AccessAdminException =>
      AccessAdminException.immutable(p + field, ADMIN_IMMUTABLE);
    if (groupName !== null) throw immutable('groupName');
    if (label !== ref.label) throw immutable('label');
    if (description !== ref.description) throw immutable('description');
    if (input.enabled !== true) throw immutable('enabled');
    if (input.sources !== 'all') throw immutable('sources');
    if (!sameFeatures(features, ref.features)) throw immutable('features');
    return {
      groupName: null,
      label,
      description,
      enabled: true,
      sources: 'all',
      features,
    };
  }

  // ---- binding --------------------------------------------------------
  if (ctx.kind === 'default') {
    if (groupName !== null) {
      throw AccessAdminException.immutable(
        p + 'groupName',
        'The group of the Standard role comes from the configuration (requiredGroup).',
      );
    }
    if (input.enabled !== true) {
      throw AccessAdminException.immutable(p + 'enabled', 'The Standard role is always enabled.');
    }
  } else {
    checkGroupName(groupName, ctx, invalid);
  }

  // ---- label and description -------------------------------------------
  if (label.length === 0) {
    throw invalid('label', 'Enter a name for the role.');
  }
  if (label.length > ACCESS_LABEL_MAX_LENGTH) {
    throw invalid('label', `The name is longer than ${ACCESS_LABEL_MAX_LENGTH} characters.`);
  }
  const labelNorm = label.toLowerCase();
  // `others` may hold not-yet-validated import rows, hence the type checks.
  if (
    ctx.others.some(
      (o) => typeof o.label === 'string' && o.label.trim().toLowerCase() === labelNorm,
    )
  ) {
    throw AccessAdminException.duplicate(p + 'label', 'A role with this name already exists.');
  }
  if (description.length > ACCESS_DESCRIPTION_MAX_LENGTH) {
    throw invalid(
      'description',
      `The description is longer than ${ACCESS_DESCRIPTION_MAX_LENGTH} characters.`,
    );
  }

  // ---- sources ----------------------------------------------------------
  if (input.sources === 'all') {
    throw invalid('sources', 'Only the Administrator role gets all sources.');
  }
  // An enabled agent can always be granted. A grant of an agent that is not enabled (any more)
  // may stay when the stored role already holds it, so an unrelated edit neither fails nor
  // silently drops it while the agent is switched off; it cannot be added. The resolver ignores
  // it until the agent is enabled again.
  const kept = new Set<string>(
    ctx.stored && Array.isArray(ctx.stored.sources) ? ctx.stored.sources : [],
  );
  const sources: AgentSource[] = [];
  input.sources.forEach((s, i) => {
    if (typeof s !== 'string' || !(ctx.agents.includes(s) || kept.has(s))) {
      throw invalid(`sources[${i}]`, `Unknown source: ${String(s)}.`);
    }
    if (sources.includes(s)) {
      throw invalid(`sources[${i}]`, `The source ${s} is listed twice.`);
    }
    sources.push(s);
  });
  if (features.localChat && !sources.some((s) => ctx.agents.includes(s))) {
    throw invalid('sources', 'Choose at least one source for local chat.');
  }

  return {
    groupName: ctx.kind === 'default' ? null : groupName,
    label,
    description,
    enabled: input.enabled,
    sources,
    features,
  };
}

function checkFeatures(
  raw: unknown,
  invalid: (field: string, message: string) => AccessAdminException,
): AccessRoleFeatures {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) {
    throw invalid('features', 'The features are missing.');
  }
  const f = raw as Record<string, unknown>;
  for (const key of ['localChat', 'documents'] as const) {
    if (typeof f[key] !== 'boolean') {
      throw invalid(`features.${key}`, 'A feature must be on or off.');
    }
  }
  return {
    localChat: f['localChat'] as boolean,
    documents: f['documents'] as boolean,
  };
}

function checkGroupName(
  groupName: string | null,
  ctx: RoleRulesContext,
  invalid: (field: string, message: string) => AccessAdminException,
): void {
  if (groupName === null || groupName.length === 0) {
    throw invalid('groupName', 'Enter the group, for example Polder_Finance.');
  }
  if (groupName.length > ACCESS_GROUP_NAME_MAX_LENGTH) {
    throw invalid(
      'groupName',
      `The group name is longer than ${ACCESS_GROUP_NAME_MAX_LENGTH} characters.`,
    );
  }
  if (!ACCESS_GROUP_NAME_PATTERN.test(groupName)) {
    throw invalid(
      'groupName',
      'The group name starts with a letter or digit and otherwise contains only letters, digits, spaces, _ . and -.',
    );
  }
  const norm = normaliseGroup(groupName);
  if (!ctx.roleGroupPrefixes.some((prefix) => norm.startsWith(prefix.toLowerCase()))) {
    throw invalid(
      'groupName',
      `The group name must start with ${ctx.roleGroupPrefixes.join(' or ')}.`,
    );
  }
  if (ctx.requiredGroup !== null && norm === normaliseGroup(ctx.requiredGroup)) {
    throw invalid('groupName', 'This group belongs to the system role Standard (requiredGroup).');
  }
  if (ctx.adminGroup !== null && norm === normaliseGroup(ctx.adminGroup)) {
    throw invalid('groupName', 'This group belongs to the system role Administrator (adminGroup).');
  }
  const p = ctx.fieldPrefix ?? '';
  if (
    ctx.others.some(
      (o) =>
        o.kind === 'custom' &&
        typeof o.groupName === 'string' &&
        normaliseGroup(o.groupName) === norm,
    )
  ) {
    throw AccessAdminException.duplicate(p + 'groupName', 'A role for this group already exists.');
  }
}

/**
 * Remarks after a save or an import: a new or changed group
 * binding needs a fresh login.
 */
export function roleNotices(
  before: Pick<AccessExportRole, 'groupName'> | null,
  after: AccessExportRole,
  roleLabel?: string,
): AccessRoleNotice[] {
  const withLabel = roleLabel !== undefined ? { roleLabel } : {};
  const notices: AccessRoleNotice[] = [];
  if (
    after.kind === 'custom' &&
    after.groupName !== null &&
    (before?.groupName == null ||
      normaliseGroup(before.groupName) !== normaliseGroup(after.groupName))
  ) {
    notices.push({ code: 'relogin_required', ...withLabel });
  }
  return notices;
}
