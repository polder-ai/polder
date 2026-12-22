/**
 * Agent discovery (ADR 0025, "Discovery"): at startup the gateway reads the manifests
 * `<root>/agents/<id>/agent.yaml` of the installation it runs from, and builds its enabled
 * agents from them (configuration.ts).
 *
 * - The root is the project root (platform-config.ts). When it came from the working-directory
 *   fallback, not from `POLDER_ROOT` or a marked ancestor, discovery is skipped with a warning:
 *   a folder the gateway merely started in is not an installation.
 * - Discovery is skipped too when `<root>/agents` lies inside `POLDER_DATA_DIR`: the gateway
 *   never reads manifests from the data directory.
 * - Only plain directories count: a symlink or a junction under `agents/` is skipped, and so is
 *   a manifest that is not a regular file or is larger than MAX_MANIFEST_BYTES. On Windows Node
 *   reports every reparse point as a link, so a folder OneDrive manages is skipped too, with a
 *   reason that says to move the installation out of the synced folder (linkedFolderReason).
 * - A manifest that does not parse or breaks a rule is skipped with one error line that names
 *   the file and the rule, never its content. The other agents still load.
 * - Every valid manifest is admitted, a built-in agent (BUILTIN_AGENT_IDS) or not (ADR 0025 step
 *   4b). An id in RESERVED_AGENT_IDS breaks a rule: it would be mistaken for a source that is not
 *   an agent (`project`, `prj`, ...) or for an error origin (`gateway`, `fusion`, `fatal`).
 * - A manifest that is not a built-in agent's is held to more rules: its `auth.token_env` must
 *   lie in its own namespace (`POLDER_<ID>_..._TOKEN`), the capabilities in
 *   BUILTIN_ONLY_CAPABILITIES are dropped with a warning, and its `display_name` must differ
 *   from the names the web app gives the built-in sources (RESERVED_DISPLAY_NAMES) and from the
 *   display name of every agent before it in registry order.
 * - The order is the registry order: the built-in agents in BUILTIN_AGENT_IDS order, then the
 *   others by id. Whether an admitted agent is queried is configuration.ts's call.
 *
 * No network, no reload: a new agent needs a gateway restart. The manifest names no host, so a
 * file under `agents/` cannot point the gateway at another machine.
 *
 * Node built-ins and js-yaml only, and type-only imports from shared-types: the TypeORM CLI
 * loads this file too (configuration.ts, through data-source.ts).
 */

import { lstatSync, readdirSync, readFileSync, readlinkSync, realpathSync } from 'node:fs';
import { isAbsolute, join, relative, resolve, sep } from 'node:path';

import type { AgentCapability, AgentSource } from '@polder-ai/shared-types';
import { CORE_SCHEMA, load, mergeTag } from 'js-yaml';

import type { RootOrigin } from './platform-config';

/**
 * The agents that ship with Polder, in display order: the only ids whose manifest
 * `default_enabled` counts, and the first ones in registry order. Local rather than a runtime
 * import from shared-types (see ACCESS_ADMISSIONS in configuration.ts); a spec pins that it
 * equals BUILTIN_AGENT_IDS of the shared types.
 */
export const BUILTIN_AGENT_IDS = [
  'confluence',
  'jira',
  'filesystem',
] as const satisfies readonly AgentSource[];

/**
 * Ids no agent may take. Local for the same reason as BUILTIN_AGENT_IDS; a spec pins that it
 * equals RESERVED_SOURCE_IDS of the shared types.
 */
export const RESERVED_AGENT_IDS: readonly string[] = [
  'project',
  'incognito',
  'conversation',
  'prj',
  'inc',
  'cnv',
  'gateway',
  'fusion',
  'fatal',
  'manifests',
  'constructor',
];

/**
 * `AGENT_ID_MAX_LENGTH` of the shared types (a spec pins it); local for the same reason as
 * BUILTIN_AGENT_IDS. Keeps a snippet id (`<id>-<n>-<i>`) well below MAX_SNIPPET_ID_LENGTH.
 */
export const MAX_AGENT_ID_LENGTH = 40;

/** True for an id in BUILTIN_AGENT_IDS. */
export function isBuiltinAgentId(id: string): boolean {
  return (BUILTIN_AGENT_IDS as readonly string[]).includes(id);
}

/** `isAgentId` of the shared types: the id pattern, and not reserved. */
export function isValidAgentId(id: unknown): id is AgentSource {
  return (
    typeof id === 'string' &&
    id.length <= MAX_AGENT_ID_LENGTH &&
    MANIFEST_ID_PATTERN.test(id) &&
    !RESERVED_AGENT_IDS.includes(id)
  );
}

/**
 * `ids` in registry order: the built-in ids in BUILTIN_AGENT_IDS order, then the others sorted,
 * without duplicates.
 */
export function registryOrder(ids: Iterable<string>): string[] {
  const all = new Set(ids);
  const builtin = BUILTIN_AGENT_IDS.filter((id) => all.has(id));
  const others = [...all].filter((id) => !isBuiltinAgentId(id)).sort();
  return [...builtin, ...others];
}

/**
 * Every capability a manifest may declare. Local for the same reason as BUILTIN_AGENT_IDS; a
 * spec pins that it equals AGENT_CAPABILITIES. A manifest value outside it is ignored, so a
 * manifest of a newer contract minor still loads.
 */
export const KNOWN_AGENT_CAPABILITIES = [
  'search',
  'ask',
  'ingest',
  'media',
  'index-status',
  'topics',
  'admin',
  'projects',
  'uploads',
  'ephemeral',
] as const satisfies readonly AgentCapability[];

/**
 * Capabilities that reach the gateway's own machinery (the projects token, uploads, ephemeral
 * files, the admin console): only a built-in agent may declare them. In any other manifest they
 * are dropped with a warning.
 */
export const BUILTIN_ONLY_CAPABILITIES: readonly AgentCapability[] = [
  'projects',
  'uploads',
  'ephemeral',
  'admin',
];

/**
 * The names the web app gives the built-in agents and the sources that are not agents, in every
 * locale it ships (`common.sources` in apps/web/public/i18n, a spec pins it). Another agent's
 * `display_name` may not equal one of them, ignoring case: it would pass for that source in the
 * role form and the citations.
 */
export const RESERVED_DISPLAY_NAMES: readonly string[] = [
  'Confluence',
  'Jira',
  'Files',
  'Bestanden',
  'Project',
  'Incognito files',
  'Incognitobestanden',
  'This chat',
  'Dit gesprek',
];

/** A display name is a short label: longer ones break the role form and the source chips. */
export const MAX_DISPLAY_NAME_LENGTH = 60;
/**
 * Control, format (bidi overrides and isolates, zero-width characters) and line or paragraph
 * separator characters: none belongs in a label, and a bidi override can make one read as
 * another.
 */
const UNSAFE_DISPLAY_CHARS = /[\p{Cc}\p{Cf}\p{Zl}\p{Zp}]/u;

export const AGENTS_DIR = 'agents';
export const MANIFEST_NAME = 'agent.yaml';
/** A manifest is a few dozen lines; anything near this size is not one. */
export const MAX_MANIFEST_BYTES = 64 * 1024;
/** The contract major this gateway speaks. */
export const SUPPORTED_CONTRACT_MAJOR = 1;

/**
 * `AGENT_ID_PATTERN` of the shared types and the OpenAPI description (a spec pins it); local for
 * the same reason as BUILTIN_AGENT_IDS.
 */
export const MANIFEST_ID_PATTERN = /^[a-z][a-z0-9-]*$/;
/** `MAJOR.MINOR`, as `AGENT_CONTRACT_PATTERN` of the shared types. */
const CONTRACT = /^\d+\.\d+$/;
/** A manifest may only name a Polder token variable, never an unrelated credential. */
const TOKEN_ENV = /^POLDER_[A-Z0-9_]+_TOKEN$/;
/**
 * Token variables of the platform itself. A manifest that is not a built-in agent's never names
 * one, even when its id would put it in that agent's namespace (`document-tools`).
 */
const PLATFORM_TOKEN_ENVS: readonly string[] = [
  'POLDER_ADMIN_TOKEN',
  'POLDER_CONTROL_TOKEN',
  'POLDER_DOCUMENT_TOOLS_TOKEN',
];

/** An agent id as an environment variable segment: upper case, hyphens as underscores. */
function envId(id: string): string {
  return id.toUpperCase().replace(/-/g, '_');
}

/**
 * The token variables a manifest of `id` may name: any Polder token variable for a built-in
 * agent, else only one in the agent's own namespace, `POLDER_<ID>_..._TOKEN`.
 */
export function tokenEnvPattern(id: string): RegExp {
  return isBuiltinAgentId(id) ? TOKEN_ENV : new RegExp(`^POLDER_${envId(id)}_[A-Z0-9_]*TOKEN$`);
}

/**
 * True when a manifest of `id` may name the variable `name`: it matches tokenEnvPattern, and for
 * an agent that is not built in, it is no platform token and lies in no built-in agent's
 * namespace (an id such as `filesystem-projects` would otherwise reach
 * POLDER_FILESYSTEM_PROJECTS_TOKEN).
 */
function tokenEnvAllowed(id: string, name: string): boolean {
  if (!tokenEnvPattern(id).test(name)) return false;
  if (isBuiltinAgentId(id)) return true;
  return (
    !PLATFORM_TOKEN_ENVS.includes(name) &&
    !BUILTIN_AGENT_IDS.some((builtin) => name.startsWith(`POLDER_${envId(builtin)}_`))
  );
}
/** A manifest needs no aliases; a few are allowed, many are a billion-laughs attempt. */
const MAX_ALIASES = 20;
const MANIFEST_SCHEMA = CORE_SCHEMA.withTags(mergeTag);
/** A line that holds no YAML content: blank, or only a comment. */
const NO_CONTENT = /^\s*(#.*)?$/;

/** The fields of an `agent.yaml` the gateway uses, validated. Unknown fields are dropped. */
export interface AgentManifest {
  /** Equals the directory name and matches the agent id pattern. */
  id: string;
  displayName: string;
  version: string;
  /** `MAJOR.MINOR` with major SUPPORTED_CONTRACT_MAJOR. */
  contract: string;
  /** The declared capabilities this gateway knows, in manifest order; includes `search`. */
  capabilities: readonly AgentCapability[];
  /** The default port, bound on loopback: the default endpoint is http://127.0.0.1:<port>. */
  port: number;
  /**
   * `default_enabled`; configuration.ts honors it for built-in ids only: any other agent needs
   * `agents.<id>.enabled: true` (ADR 0025, "Decisions to confirm").
   */
  defaultEnabled: boolean;
  /** Routes behind a per-run bearer token: the variable's name, never a token. */
  auth?: { tokenEnv?: string; paths: readonly string[] };
}

/** The manifests discovery admitted, in registry order (registryOrder). */
export interface AgentDiscovery {
  manifests: readonly AgentManifest[];
}

/** No discovery (no root, or a test that needs no agents): no agent is enabled. */
export const NO_DISCOVERY: AgentDiscovery = Object.freeze({ manifests: Object.freeze([]) });

/** Where discovery reports; each call is one log line. */
export interface ManifestLog {
  warn(message: string): void;
  error(message: string): void;
}

/** A manifest breaks a rule. The message names the rule, never the file's content. */
export class AgentManifestError extends Error {
  override name = 'AgentManifestError';
}

function isMapping(value: unknown): value is Record<string, unknown> {
  return (
    value !== null && typeof value === 'object' && !Array.isArray(value) && !(value instanceof Date)
  );
}

function requiredString(data: Record<string, unknown>, key: string): string {
  const value = data[key];
  if (typeof value !== 'string' || value.trim().length === 0) {
    throw new AgentManifestError(`${key} must be a non-empty string`);
  }
  return value;
}

function parseAuth(value: unknown, id: string): AgentManifest['auth'] {
  if (value === undefined || value === null) return undefined;
  if (!isMapping(value)) throw new AgentManifestError('auth must be a mapping');
  const auth: { tokenEnv?: string; paths: string[] } = { paths: [] };
  const tokenEnv = value['token_env'];
  if (tokenEnv !== undefined && tokenEnv !== null) {
    if (typeof tokenEnv !== 'string' || !tokenEnvAllowed(id, tokenEnv)) {
      const why = isBuiltinAgentId(id)
        ? ''
        : " (the agent's own namespace) and name no token of the platform or a built-in agent";
      throw new AgentManifestError(`auth.token_env must match ${tokenEnvPattern(id).source}${why}`);
    }
    auth.tokenEnv = tokenEnv;
  }
  const paths = value['paths'];
  if (paths !== undefined && paths !== null) {
    if (
      !Array.isArray(paths) ||
      !paths.every((path) => typeof path === 'string' && path.startsWith('/'))
    ) {
      throw new AgentManifestError('auth.paths must be a list of paths that start with /');
    }
    auth.paths = paths as string[];
  }
  return auth;
}

/** Throws when `name` is no safe label: too long, or with a control or bidi character. */
function checkDisplayName(name: string): void {
  if ([...name].length > MAX_DISPLAY_NAME_LENGTH) {
    throw new AgentManifestError(
      `display_name must be at most ${MAX_DISPLAY_NAME_LENGTH} characters`,
    );
  }
  if (UNSAFE_DISPLAY_CHARS.test(name)) {
    throw new AgentManifestError(
      'display_name must not contain control, bidi or other invisible formatting characters',
    );
  }
}

/** A display name as names are compared: trimmed, ignoring case. */
function nameKey(name: string): string {
  return name.trim().toLowerCase();
}

/**
 * Parses and checks the text of `agents/<dirName>/agent.yaml`. Throws AgentManifestError with
 * the broken rule; the message never quotes the text, so it is safe to log. `warn` gets the
 * notices that do not skip the manifest (a capability it may not declare), one call each.
 */
export function parseAgentManifest(
  text: string,
  dirName: string,
  warn: (message: string) => void = () => undefined,
): AgentManifest {
  // js-yaml refuses a source without a document; say so without quoting it.
  if (text.split(/\r?\n/).every((line) => NO_CONTENT.test(line))) {
    throw new AgentManifestError('is empty');
  }
  let data: unknown;
  try {
    data = load(text, { schema: MANIFEST_SCHEMA, maxAliases: MAX_ALIASES });
  } catch (err) {
    // js-yaml's message quotes the offending lines: report the position only.
    const mark = (err as { mark?: { line?: unknown; column?: unknown } } | null)?.mark;
    const where =
      typeof mark?.line === 'number' && typeof mark.column === 'number'
        ? ` (line ${mark.line + 1}, column ${mark.column + 1})`
        : '';
    throw new AgentManifestError(`is not valid YAML${where}`);
  }
  if (!isMapping(data)) {
    throw new AgentManifestError('must contain a mapping at the top level');
  }

  const id = requiredString(data, 'id');
  if (!MANIFEST_ID_PATTERN.test(id)) {
    throw new AgentManifestError(`id must match ${MANIFEST_ID_PATTERN.source}`);
  }
  if (id.length > MAX_AGENT_ID_LENGTH) {
    throw new AgentManifestError(`id must be at most ${MAX_AGENT_ID_LENGTH} characters`);
  }
  if (RESERVED_AGENT_IDS.includes(id)) {
    throw new AgentManifestError(
      `id "${id}" is reserved (${RESERVED_AGENT_IDS.join(', ')}): it names a source or an ` +
        'error origin that is not an agent',
    );
  }
  if (id !== dirName) {
    throw new AgentManifestError(`id must equal the directory name "${dirName}"`);
  }
  const displayName = requiredString(data, 'display_name');
  checkDisplayName(displayName);
  const builtin = isBuiltinAgentId(id);
  if (!builtin && RESERVED_DISPLAY_NAMES.some((name) => nameKey(name) === nameKey(displayName))) {
    throw new AgentManifestError(
      'display_name must differ from the names of the built-in sources ' +
        `(${RESERVED_DISPLAY_NAMES.join(', ')}), ignoring case`,
    );
  }
  const version = requiredString(data, 'version');

  // A quoted string: YAML reads an unquoted 1.0 as a number.
  const contract = data['contract'];
  if (typeof contract !== 'string' || !CONTRACT.test(contract)) {
    throw new AgentManifestError('contract must be a quoted MAJOR.MINOR string such as "1.0"');
  }
  const major = Number(contract.split('.', 1)[0]);
  if (major !== SUPPORTED_CONTRACT_MAJOR) {
    throw new AgentManifestError(
      `contract major ${major} is not supported (this gateway speaks ${SUPPORTED_CONTRACT_MAJOR})`,
    );
  }

  const declared = data['capabilities'];
  if (!Array.isArray(declared) || !declared.every((c) => typeof c === 'string')) {
    throw new AgentManifestError('capabilities must be a list of strings');
  }
  if (!declared.includes('search')) {
    throw new AgentManifestError('capabilities must include search');
  }
  const known = [...new Set(declared as string[])].filter((c): c is AgentCapability =>
    (KNOWN_AGENT_CAPABILITIES as readonly string[]).includes(c),
  );
  const refused = builtin ? [] : known.filter((c) => BUILTIN_ONLY_CAPABILITIES.includes(c));
  if (refused.length > 0) {
    warn(
      `capabilities ${refused.join(', ')} are for the built-in agents only (` +
        `${BUILTIN_AGENT_IDS.join(', ')}): ignored`,
    );
  }
  const capabilities = known.filter((c) => !refused.includes(c));

  const port = data['port'];
  if (typeof port !== 'number' || !Number.isInteger(port) || port < 1 || port > 65535) {
    throw new AgentManifestError('port must be an integer between 1 and 65535');
  }

  const defaultEnabled = data['default_enabled'] ?? false;
  if (typeof defaultEnabled !== 'boolean') {
    throw new AgentManifestError('default_enabled must be true or false');
  }

  const manifest: AgentManifest = {
    id,
    displayName,
    version,
    contract,
    capabilities,
    port,
    defaultEnabled,
  };
  const auth = parseAuth(data['auth'], id);
  if (auth !== undefined) manifest.auth = auth;
  return manifest;
}

/**
 * Why discovery skips an agent folder: the text after "skipping <folder>: ". Kept in step with
 * SYNCED_FOLDER_PROBLEM and SYNCED_FOLDER_FIX in tools/agent_discovery.py (a test pins them).
 */
export const SYNCED_FOLDER_REASON =
  'a Windows reparse point that is not a link, as a folder that OneDrive or another ' +
  'cloud-sync program manages is, and Polder runs agents only from plain folders. Move the ' +
  'Polder folder out of the synced folder (Desktop, Documents and OneDrive are often synced), ' +
  'for example to a Polder folder directly in your user folder (%USERPROFILE%\\Polder), and ' +
  'start Polder from there';
export const LINKED_FOLDER_REASON = 'a link, not a plain directory';

/**
 * The reason for an agent folder that Node reports as a symbolic link. On Windows that is any
 * reparse point: a symbolic link or a junction can be read as a link, a folder that OneDrive
 * (the cloud files API) manages cannot, and gets the advice to move the installation. Either way
 * the folder is skipped. `readLink` is replaced by tests.
 */
export function linkedFolderReason(
  dir: string,
  platform: NodeJS.Platform = process.platform,
  readLink: (path: string) => string = readlinkSync,
): string {
  if (platform !== 'win32') return LINKED_FOLDER_REASON;
  try {
    readLink(dir);
    return LINKED_FOLDER_REASON;
  } catch {
    return SYNCED_FOLDER_REASON;
  }
}

/** Like Python's Path.resolve(strict=False): absolute, symlinks resolved when the path exists. */
function realPath(path: string): string {
  const absolute = resolve(path);
  try {
    return realpathSync.native(absolute);
  } catch {
    return absolute;
  }
}

/** True when `child` is `parent` or lies below it. */
function isInside(child: string, parent: string): boolean {
  const fold = (p: string): string => (process.platform === 'win32' ? p.toLowerCase() : p);
  const rel = relative(fold(parent), fold(child));
  return rel === '' || !(rel === '..' || rel.startsWith(`..${sep}`) || isAbsolute(rel));
}

export interface DiscoveryOptions {
  /** How the root was found (resolveProjectRoot); `cwd` skips discovery. */
  origin: RootOrigin;
  /** `POLDER_DATA_DIR`, or null in checkout mode. */
  dataDir: string | null;
  log: ManifestLog;
}

/**
 * Reads `<root>/agents/<id>/agent.yaml` for every plain directory under `agents/` and returns
 * the manifests that pass every rule, in registry order (registryOrder).
 * Synchronous: it runs once in loadConfig, before the application is built. Never throws for a
 * manifest; each skipped one is one log line.
 */
export function discoverAgentManifests(root: string, options: DiscoveryOptions): AgentDiscovery {
  const { log } = options;
  if (options.origin === 'cwd') {
    log.warn(
      `agent discovery skipped: ${root} is the working directory, not POLDER_ROOT or a folder ` +
        'with polder.yaml, polder.example.yaml or profiles/, so no agent is enabled. Set ' +
        'POLDER_ROOT to the installation.',
    );
    return NO_DISCOVERY;
  }
  const agentsDir = join(root, AGENTS_DIR);
  let entries;
  try {
    entries = readdirSync(agentsDir, { withFileTypes: true });
  } catch {
    log.warn(`agent discovery: no ${AGENTS_DIR} folder in ${root}, so no agent is enabled`);
    return NO_DISCOVERY;
  }
  if (options.dataDir !== null && isInside(realPath(agentsDir), realPath(options.dataDir))) {
    log.error(
      `agent discovery skipped: ${agentsDir} is inside the data directory, and the gateway ` +
        'never reads manifests from there. Set POLDER_ROOT to the installation.',
    );
    return NO_DISCOVERY;
  }

  const found = new Map<string, AgentManifest>();
  for (const entry of entries.sort((a, b) => (a.name < b.name ? -1 : a.name > b.name ? 1 : 0))) {
    const dir = join(agentsDir, entry.name);
    if (entry.isSymbolicLink()) {
      // Node reports a Windows junction, and any other reparse point, as a symbolic link too.
      log.warn(`agent discovery: skipping ${dir}: ${linkedFolderReason(dir)}`);
      continue;
    }
    if (!entry.isDirectory()) continue; // a README or another file next to the agents
    const path = join(dir, MANIFEST_NAME);
    let stat;
    try {
      stat = lstatSync(path);
    } catch {
      continue; // not an agent: tools/agent_discovery.py counts only folders with a manifest
    }
    if (!stat.isFile()) {
      log.error(`skipping agent manifest ${path}: not a regular file`);
      continue;
    }
    if (stat.size > MAX_MANIFEST_BYTES) {
      log.error(`skipping agent manifest ${path}: larger than ${MAX_MANIFEST_BYTES} bytes`);
      continue;
    }
    let manifest: AgentManifest;
    try {
      const bytes = readFileSync(path);
      if (bytes.byteLength > MAX_MANIFEST_BYTES) {
        throw new AgentManifestError(`is larger than ${MAX_MANIFEST_BYTES} bytes`);
      }
      manifest = parseAgentManifest(bytes.toString('utf-8'), entry.name, (message) =>
        log.warn(`agent manifest ${path}: ${message}`),
      );
    } catch (err) {
      const reason =
        err instanceof AgentManifestError ? err.message : 'cannot be read (a file system error)';
      log.error(`skipping agent manifest ${path}: ${reason}`);
      continue;
    }
    // The id equals the directory name, and names in one folder are unique: no duplicates.
    found.set(manifest.id, manifest);
  }
  // Display names are unique, ignoring case: the first in registry order keeps its name (a
  // built-in agent always does), a later agent with the same name is skipped.
  const names = new Map<string, string>();
  const manifests: AgentManifest[] = [];
  for (const id of registryOrder(found.keys())) {
    const manifest = found.get(id);
    if (manifest === undefined) continue;
    const key = nameKey(manifest.displayName);
    const taken = names.get(key);
    if (taken !== undefined && !isBuiltinAgentId(id)) {
      log.error(
        `skipping agent manifest ${join(agentsDir, id, MANIFEST_NAME)}: display_name must ` +
          `differ from the display name of the ${taken} agent, ignoring case`,
      );
      continue;
    }
    if (taken === undefined) names.set(key, id);
    manifests.push(manifest);
  }
  return { manifests };
}
