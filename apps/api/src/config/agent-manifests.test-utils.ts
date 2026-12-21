/**
 * Test helper: discovery of the three built-in agents from the manifests this repository ships
 * (agents/<id>/agent.yaml), so a spec's config enables them as an installation does. Imported
 * only from *.spec.ts files and other test helpers.
 */

import { readFileSync } from 'node:fs';
import { join, resolve } from 'node:path';

import {
  type AgentDiscovery,
  type AgentManifest,
  BUILTIN_AGENT_IDS,
  parseAgentManifest,
} from './agent-manifests';

/** The repository root (apps/api/src/config → four levels up). */
export const REPO_ROOT = resolve(__dirname, '..', '..', '..', '..');

/** The text of the shipped manifest of `id`. */
export function shippedManifestText(id: string): string {
  return readFileSync(join(REPO_ROOT, 'agents', id, 'agent.yaml'), 'utf-8');
}

/** The three built-in manifests as the repository ships them, in built-in order. */
export function shippedManifests(): AgentManifest[] {
  return BUILTIN_AGENT_IDS.map((id) => parseAgentManifest(shippedManifestText(id), id));
}

/** Discovery that found the three built-in agents. */
export function shippedDiscovery(): AgentDiscovery {
  return { manifests: shippedManifests() };
}
