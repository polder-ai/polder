/**
 * The enabled agents by capability (ADR 0025): a consumer that needs one agent for a feature
 * (the index status, projects) picks it by the capability its manifest declares, never by id.
 *
 * Type-only imports: configuration.ts and the TypeORM CLI must not load shared-types at runtime
 * (see agent-manifests.ts).
 */

import type { AgentCapability } from '@polder-ai/shared-types';

import type { AgentConfig, PolderConfig } from './configuration';

/** The enabled agents that declare `capability`, in BUILTIN_AGENT_IDS order (the map's order). */
export function agentsWithCapability(
  agents: PolderConfig['agents'] | undefined,
  capability: AgentCapability,
): AgentConfig[] {
  return Object.values(agents ?? {}).filter(
    (agent): agent is AgentConfig => agent !== undefined && agent.capabilities.includes(capability),
  );
}

/**
 * The one enabled agent that declares `capability`, or null when none does or several do. With
 * several the gateway cannot tell which one owns the feature, so it uses none (fail closed).
 * `warn`, when given, receives one line naming the cause; it names agent ids, never an endpoint.
 */
export function agentWithCapability(
  agents: PolderConfig['agents'] | undefined,
  capability: AgentCapability,
  warn?: (message: string) => void,
): AgentConfig | null {
  const found = agentsWithCapability(agents, capability);
  if (found.length === 1) return found[0] ?? null;
  if (found.length === 0) {
    warn?.(`no enabled agent declares the ${capability} capability, so it is unavailable`);
  } else {
    warn?.(
      `${found.length} enabled agents declare the ${capability} capability ` +
        `(${found.map((agent) => agent.id).join(', ')}); the gateway needs exactly one, so it ` +
        'is unavailable',
    );
  }
  return null;
}
