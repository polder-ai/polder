/**
 * The config side of roles and permissions, gathered once from the validated
 * configuration: the access switch and limits, the SSO groups (requiredGroup,
 * adminGroup) and the enabled agents with their display names (the registry).
 * The access services read only this, so specs can build it without a
 * ConfigService.
 *
 * The configuration stays the source of truth for all of it; the roles
 * themselves live in the database.
 */

import type { AgentInfo, AgentSource } from '@polder-ai/shared-types';

import { registryOrder } from '../config/agent-manifests';
import type { AccessConfig, PolderConfig } from '../config/configuration';

export const ACCESS_SETTINGS = Symbol('POLDER_ACCESS_SETTINGS');

export interface AccessSettings {
  access: AccessConfig;
  keycloakEnabled: boolean;
  /** identity.keycloak.requiredGroup; null when Keycloak is off. */
  requiredGroup: string | null;
  /** identity.keycloak.adminGroup; null when unset or Keycloak is off. */
  adminGroup: string | null;
  /**
   * The enabled agents (the registry, ADR 0025), in registry order: the only grantable sources,
   * and the only names a question or a media request may use.
   */
  agents: AgentSource[];
  /** The manifest's display name of each id in `agents`, in the same order. */
  agentInfo: AgentInfo[];
}

export type AccessConfigSlice = Pick<PolderConfig, 'access' | 'identity' | 'agents'>;

export function accessSettingsFrom(cfg: AccessConfigSlice): AccessSettings {
  const keycloak = cfg.identity.keycloak?.enabled ? cfg.identity.keycloak : undefined;
  const nonEmpty = (v: string | undefined): string | null =>
    typeof v === 'string' && v.trim().length > 0 ? v : null;

  const configured = cfg.agents ?? {};
  const agents = registryOrder(Object.keys(configured)).filter(
    (id) => Object.hasOwn(configured, id) && !!configured[id],
  );
  const agentInfo = agents.map((id) => ({ id, displayName: configured[id]?.displayName ?? id }));

  return {
    access: cfg.access,
    keycloakEnabled: keycloak !== undefined,
    requiredGroup: nonEmpty(keycloak?.requiredGroup),
    adminGroup: nonEmpty(keycloak?.adminGroup),
    agents,
    agentInfo,
  };
}
