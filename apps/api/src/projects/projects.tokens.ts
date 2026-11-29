/**
 * DI tokens of the projects module.
 */

/** The `projects` section of polder.yaml (ProjectsConfig). */
export const PROJECTS_CONFIG = Symbol('PROJECTS_CONFIG');

/** The filesystem agent's address: `agents.filesystem` (AgentEndpointConfig). */
export const PROJECTS_AGENT_CONFIG = Symbol('PROJECTS_AGENT_CONFIG');

/**
 * The credential for the filesystem agent's /projects routes: a `ProjectsAgentAuth`, or null
 * when run-all handed the gateway no usable POLDER_FILESYSTEM_PROJECTS_TOKEN.
 */
export const PROJECTS_AGENT_AUTH = Symbol('PROJECTS_AGENT_AUTH');

/**
 * The `Authorization` value for the agent's /projects routes. The token lives only in the
 * closure of `header()`, so `util.inspect`, `console.log` and `JSON.stringify` never show it.
 */
export interface ProjectsAgentAuth {
  /** `Bearer <token>`. */
  header(): string;
}
