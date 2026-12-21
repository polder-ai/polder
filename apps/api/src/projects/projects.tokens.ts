/**
 * DI tokens of the projects module.
 */

/** The `projects` section of polder.yaml (ProjectsConfig). */
export const PROJECTS_CONFIG = Symbol('PROJECTS_CONFIG');

/**
 * The address of the agent that serves projects (AgentEndpointConfig), or null when none does
 * (ADR 0025).
 */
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

/**
 * The largest upload in MiB, a SettingSource<number>: the runtime setting
 * `projects.maxFileSizeMb` (SettingsService), which falls back to polder.yaml. Read per upload,
 * so a change in Administration applies to the next one without a restart.
 */
export const PROJECT_MAX_FILE_SIZE_MB = Symbol('PROJECT_MAX_FILE_SIZE_MB');
