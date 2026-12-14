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
 *   a manifest that is not a regular file or is larger than MAX_MANIFEST_BYTES.
 * - A manifest that does not parse or breaks a rule is skipped with one error line that names
 *   the file and the rule, never its content. The other agents still load.
 * - This gateway admits the built-in agents only (BUILTIN_AGENT_IDS); another valid manifest is
 *   logged as not supported yet and skipped.
 *
 * No network, no reload: a new agent needs a gateway restart. The manifest names no host, so a
 * file under `agents/` cannot point the gateway at another machine.
 *
 * Node built-ins and js-yaml only, and type-only imports from shared-types: the TypeORM CLI
 * loads this file too (configuration.ts, through data-source.ts).
 */

import { lstatSync, readdirSync, readFileSync, realpathSync } from 'node:fs';
import { isAbsolute, join, relative, resolve, sep } from 'node:path';

import type { AgentCapability, AgentSource } from '@polder-ai/shared-types';
import { CORE_SCHEMA, load, mergeTag } from 'js-yaml';

import type { RootOrigin } from './platform-config';

/**
 * The agents this gateway can query, in AGENT_SOURCES order. Local rather than a runtime import
 * from shared-types (see ACCESS_ADMISSIONS in configuration.ts); a spec pins that it equals
 * AGENT_SOURCES.
 */
export const BUILTIN_AGENT_IDS = [
  'confluence',
  'jira',
  'filesystem',
] as const satisfies readonly AgentSource[];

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
  'admin',
  'projects',
  'uploads',
  'ephemeral',
] as const satisfies readonly AgentCapability[];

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
  /** `default_enabled`; configuration.ts honors it for built-in ids only. */
  defaultEnabled: boolean;
  /** Routes behind a per-run bearer token: the variable's name, never a token. */
  auth?: { tokenEnv?: string; paths: readonly string[] };
}

/** The manifests discovery admitted, in BUILTIN_AGENT_IDS order. */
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

function parseAuth(value: unknown): AgentManifest['auth'] {
  if (value === undefined || value === null) return undefined;
  if (!isMapping(value)) throw new AgentManifestError('auth must be a mapping');
  const auth: { tokenEnv?: string; paths: string[] } = { paths: [] };
  const tokenEnv = value['token_env'];
  if (tokenEnv !== undefined && tokenEnv !== null) {
    if (typeof tokenEnv !== 'string' || !TOKEN_ENV.test(tokenEnv)) {
      throw new AgentManifestError(`auth.token_env must match ${TOKEN_ENV.source}`);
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

/**
 * Parses and checks the text of `agents/<dirName>/agent.yaml`. Throws AgentManifestError with
 * the broken rule; the message never quotes the text, so it is safe to log.
 */
export function parseAgentManifest(text: string, dirName: string): AgentManifest {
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
  if (id !== dirName) {
    throw new AgentManifestError(`id must equal the directory name "${dirName}"`);
  }
  const displayName = requiredString(data, 'display_name');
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
  const capabilities = [...new Set(declared as string[])].filter((c): c is AgentCapability =>
    (KNOWN_AGENT_CAPABILITIES as readonly string[]).includes(c),
  );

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
  const auth = parseAuth(data['auth']);
  if (auth !== undefined) manifest.auth = auth;
  return manifest;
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
 * the manifests of the built-in agents that pass every rule, in BUILTIN_AGENT_IDS order.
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
      // Node reports a Windows junction as a symbolic link too.
      log.warn(`agent discovery: skipping ${dir}: a link, not a plain directory`);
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
      manifest = parseAgentManifest(bytes.toString('utf-8'), entry.name);
    } catch (err) {
      const reason =
        err instanceof AgentManifestError ? err.message : 'cannot be read (a file system error)';
      log.error(`skipping agent manifest ${path}: ${reason}`);
      continue;
    }
    if (!(BUILTIN_AGENT_IDS as readonly string[]).includes(manifest.id)) {
      log.warn(
        `skipping agent manifest ${path}: agent "${manifest.id}" is not supported by this ` +
          'gateway yet',
      );
      continue;
    }
    // The id equals the directory name, and names in one folder are unique: no duplicates.
    found.set(manifest.id, manifest);
  }
  return {
    manifests: BUILTIN_AGENT_IDS.flatMap((id) => {
      const manifest = found.get(id);
      return manifest ? [manifest] : [];
    }),
  };
}
