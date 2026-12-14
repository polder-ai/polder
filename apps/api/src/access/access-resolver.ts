/**
 * The one resolver of roles and permissions: session groups + stored roles +
 * config → the EffectiveAccess that
 * enforcement, the capabilities response and the admin preview all use, so
 * the preview never promises more than the server allows.
 *
 * Pure: no Nest, no I/O, no clock. The caller supplies the roles (from the
 * database) and the config values.
 *
 *   isAdmin = adminGroup ∈ groups
 *   matched = active custom roles whose group ∈ groups
 *   admin            → the admin role (everything) + matched roles
 *   matched ≠ ∅      → union(matched)            — the default role does NOT count
 *   requiredGroup ∈ groups, or SSO off → the default role
 *   otherwise        → basis 'none'
 *
 * Union: sources and features OR. Then localChat without a configured
 * source, and documents without localChat left, are switched off (and listed
 * in `unavailable`). Group names compare case-insensitively, as Active
 * Directory does.
 */

import { ACCESS_FEATURES } from '@polder-ai/shared-types';
import type {
  AccessAdmission,
  AccessAdmittedVia,
  AccessFeature,
  AccessIgnoredGrant,
  AccessProvenance,
  AccessRole,
  AccessRoleRef,
  AccessUnavailableFeature,
  AgentSource,
  EffectiveAccess,
} from '@polder-ai/shared-types';

import { registryOrder } from '../config/agent-manifests';

/**
 * Labels the seed gives the system roles; also used when the admin row is
 * missing. The web app can name system roles by `kind` in its own language.
 */
export const ADMIN_ROLE_LABEL = 'Administrator';
export const DEFAULT_ROLE_LABEL = 'Standard';

/** Everything but the user: the policy and the config it is read against. */
export interface AccessPolicyInput {
  keycloakEnabled: boolean;
  requiredGroup: string | null;
  adminGroup: string | null;
  /** Every stored role: admin, default and custom. */
  roles: readonly AccessRole[];
  /** The enabled agents (config `agents`, the registry), in registry order. */
  agents: readonly AgentSource[];
}

export interface AccessResolverInput extends AccessPolicyInput {
  /** The user's groups from the session. */
  groups: readonly string[];
}

export interface AccessResolution {
  access: EffectiveAccess;
  provenance: AccessProvenance;
}

export function normaliseGroup(name: string): string {
  return name.trim().toLowerCase();
}

/** Custom roles sort by label (case-insensitive), then id, everywhere they are listed. */
export function compareRoles(a: AccessRoleRef, b: AccessRoleRef): number {
  return a.label.localeCompare(b.label, 'en', { sensitivity: 'base' }) || a.id.localeCompare(b.id);
}

function membership(groups: readonly string[]): (group: string | null) => boolean {
  const set = new Set(groups.filter((g) => typeof g === 'string').map(normaliseGroup));
  return (group) => group !== null && group.trim().length > 0 && set.has(normaliseGroup(group));
}

/** Active custom roles whose group the user is in, in label order. */
function matchedRoles(
  roles: readonly AccessRole[],
  isMember: (group: string | null) => boolean,
): AccessRole[] {
  return roles
    .filter((r) => r.kind === 'custom' && r.enabled && isMember(r.groupName))
    .sort(compareRoles);
}

export function noAccess(): EffectiveAccess {
  return {
    basis: 'none',
    roles: [],
    sources: [],
    features: { localChat: false, documents: false },
    unavailable: [],
  };
}

function emptyProvenance(): AccessProvenance {
  return { sources: [], features: [], ignored: [] };
}

/** What one contributing role adds, already expanded. */
interface Contributor {
  ref: AccessRoleRef;
  sources: readonly string[];
  features: Readonly<Record<AccessFeature, boolean>>;
}

/**
 * The admin role from config: every configured agent and every feature, so
 * the admin keeps access when the stored row — or the whole database — is
 * missing.
 */
function adminContributor(input: AccessPolicyInput): Contributor {
  const row = input.roles.find((r) => r.kind === 'admin');
  return {
    ref: row ? { id: row.id, label: row.label } : { id: 'admin', label: ADMIN_ROLE_LABEL },
    sources: [...input.agents],
    features: { localChat: true, documents: true },
  };
}

function roleContributor(role: AccessRole): Contributor {
  const f = role.features;
  return {
    ref: { id: role.id, label: role.label },
    // 'all' is the admin role's alone; on any other row it grants nothing.
    sources: Array.isArray(role.sources) ? role.sources : [],
    features: { localChat: f?.localChat === true, documents: f?.documents === true },
  };
}

function pickContributors(
  input: AccessResolverInput,
): { basis: EffectiveAccess['basis']; contributors: Contributor[] } | null {
  const isMember = membership(input.groups);
  const matched = matchedRoles(input.roles, isMember).map(roleContributor);
  if (isMember(input.adminGroup)) {
    return { basis: 'admin', contributors: [adminContributor(input), ...matched] };
  }
  if (matched.length > 0) {
    return { basis: 'role', contributors: matched };
  }
  if (isMember(input.requiredGroup) || !input.keycloakEnabled) {
    const row = input.roles.find((r) => r.kind === 'default');
    // No default row means the seed never ran: refuse rather than guess.
    return row ? { basis: 'default', contributors: [roleContributor(row)] } : null;
  }
  return null;
}

function addRef(map: Map<string, AccessRoleRef[]>, key: string, ref: AccessRoleRef): void {
  const list = map.get(key);
  if (!list) {
    map.set(key, [ref]);
  } else if (!list.some((r) => r.id === ref.id)) {
    list.push(ref);
  }
}

export function resolveWithProvenance(input: AccessResolverInput): AccessResolution {
  const picked = pickContributors(input);
  if (!picked) {
    return { access: noAccess(), provenance: emptyProvenance() };
  }
  const { basis, contributors } = picked;

  const sourceGrants = new Map<string, AccessRoleRef[]>();
  const featureGrants = new Map<string, AccessRoleRef[]>();

  for (const c of contributors) {
    for (const s of c.sources) {
      if (typeof s === 'string') addRef(sourceGrants, s, c.ref);
    }
    for (const f of ACCESS_FEATURES) {
      if (c.features[f]) addRef(featureGrants, f, c.ref);
    }
  }

  const ignored: AccessIgnoredGrant[] = [];

  // Sources: union, limited to the enabled agents, in registry order. A grant of an agent that
  // is not enabled (any more) is kept in the role and listed under `ignored`.
  const configured = new Set<string>(input.agents);
  const sources = registryOrder(input.agents).filter((s) => sourceGrants.has(s));
  for (const [source, grantedBy] of sourceGrants) {
    if (!configured.has(source)) {
      ignored.push({ kind: 'source', source, reason: 'not_configured', grantedBy });
    }
  }

  const granted = (f: AccessFeature): boolean => featureGrants.has(f);
  const localChat = granted('localChat') && sources.length > 0;
  // A document is analyzed from the chat composer: without chat the web app
  // has no input to attach it to, so documents goes too.
  const documents = granted('documents') && localChat;
  const unavailable: AccessUnavailableFeature[] = [];
  if (granted('localChat') && !localChat) {
    unavailable.push({ feature: 'localChat', reason: 'no_sources' });
  }
  if (granted('documents') && !documents) {
    unavailable.push({ feature: 'documents', reason: 'no_chat' });
  }

  const access: EffectiveAccess = {
    basis,
    roles: contributors.map((c) => ({ ...c.ref })),
    sources,
    features: { localChat, documents },
    unavailable,
  };
  const provenance: AccessProvenance = {
    sources: sources.map((source) => ({ source, grantedBy: sourceGrants.get(source) ?? [] })),
    features: ACCESS_FEATURES.filter(granted).map((feature) => ({
      feature,
      grantedBy: featureGrants.get(feature) ?? [],
    })),
    ignored,
  };
  return { access, provenance };
}

export function resolveEffectiveAccess(input: AccessResolverInput): EffectiveAccess {
  return resolveWithProvenance(input).access;
}

export interface AdmissionInput {
  groups: readonly string[];
  admission: AccessAdmission;
  keycloakEnabled: boolean;
  requiredGroup: string | null;
  adminGroup: string | null;
  roles: readonly AccessRole[];
}

/**
 * The login gate while access.enabled is true, first match wins:
 * adminGroup, then requiredGroup, then — under requiredGroupOrRole only — the
 * group of an active custom role. Without SSO there is no gate.
 */
export function admittedVia(input: AdmissionInput): AccessAdmittedVia | null {
  if (!input.keycloakEnabled) return 'required_group';
  const isMember = membership(input.groups);
  if (isMember(input.adminGroup)) return 'admin_group';
  if (isMember(input.requiredGroup)) return 'required_group';
  if (input.admission === 'requiredGroupOrRole' && matchedRoles(input.roles, isMember).length > 0) {
    return 'role';
  }
  return null;
}

/**
 * The access every user gets while access.enabled is false: all
 * enabled agents, in registry order, and every feature. The asserts are no-ops against it.
 */
export function legacyFullAccess(input: { agents: readonly AgentSource[] }): EffectiveAccess {
  return {
    basis: 'default',
    roles: [],
    sources: registryOrder(input.agents),
    features: { localChat: true, documents: true },
    unavailable: [],
  };
}
