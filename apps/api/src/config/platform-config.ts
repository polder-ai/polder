/**
 * The shared platform configuration file (`polder.yaml`), located and read with the same rules
 * as the Python SDK (`polder_sdk.platform_config` and `polder_sdk.profile.project_root`), so the
 * gateway and the platform services always read the same file:
 *
 *   1. `POLDER_CONFIG`: an explicit file; a missing file is an error.
 *   2. With `POLDER_DATA_DIR` set, `<data>/config/polder.yaml` when it exists (data-dir.ts).
 *   3. Otherwise the project root: `POLDER_ROOT`, else the nearest ancestor of the working
 *      directory that contains `profiles/`, `polder.yaml` or `polder.example.yaml`, else the
 *      working directory itself.
 *   4. `polder.yaml` in that root.
 *   5. `polder.example.yaml` in that root, with a warning, so a fresh checkout still starts.
 *
 * `${VAR}` references are resolved like `polder_sdk.env.resolve_env_refs`: `${NAME}` is required,
 * `${NAME:-default}` falls back when NAME is unset or empty, and `$${` is a literal `${`. Every
 * missing variable is reported at once, so an unset secret never reaches runtime as a literal
 * placeholder.
 *
 * Stdlib and js-yaml only: the TypeORM CLI loads this file too (through data-source.ts).
 */

import { existsSync, realpathSync, readFileSync, statSync } from 'node:fs';
import { homedir } from 'node:os';
import { dirname, join, resolve } from 'node:path';

import { CORE_SCHEMA, load, mergeTag } from 'js-yaml';

import { dataPlatformConfigFile } from './data-dir';

/**
 * js-yaml's core schema plus merge keys (`<<: *defaults`), which js-yaml 4 and PyYAML also read,
 * so the gateway and the Python services agree on a shared file. Timestamps stay strings.
 */
const PLATFORM_SCHEMA = CORE_SCHEMA.withTags(mergeTag);

/**
 * Limits for a config file: at most this many aliases (`*name`) when parsing, and this many
 * nodes per resolveEnvRefs call (one config section) when resolving `${NAME}` references. resolveEnvRefs copies the tree, so aliases that
 * point at aliases would otherwise multiply into a copy far larger than the file.
 */
const MAX_ALIASES = 100;
const MAX_RESOLVED_NODES = 100_000;

/** A line that holds no YAML content: blank, or only a comment. */
const NO_CONTENT = /^\s*(#.*)?$/;

export const ENV_CONFIG = 'POLDER_CONFIG';
export const ENV_ROOT = 'POLDER_ROOT';
export const CONFIG_NAME = 'polder.yaml';
export const EXAMPLE_NAME = 'polder.example.yaml';
/**
 * The file that marks the root of an installed Polder (a per-OS bundle), as opposed to a
 * checkout: `polder_sdk.bundle.MARKER_NAME`, see ADR 0006.
 */
export const BUNDLE_MARKER = 'bundle.json';
const ROOT_FILE_MARKERS = [CONFIG_NAME, EXAMPLE_NAME] as const;
const ROOT_DIR_MARKER = 'profiles';

/** The platform config file exists but cannot be used. */
export class PlatformConfigError extends Error {
  override name = 'PlatformConfigError';
}

/** A `${NAME}` reference without a value, with its location in the config tree. */
export interface MissingEnvVar {
  name: string;
  path: string;
}

/** One or more required `${NAME}` references are not set. */
export class UnresolvedEnvVarError extends Error {
  override name = 'UnresolvedEnvVarError';

  constructor(readonly missing: MissingEnvVar[]) {
    super(
      'Unset environment variable(s): ' +
        missing.map((m) => `${m.name} (at ${m.path || '<root>'})`).join(', '),
    );
  }
}

/** Where to look, and what to report; every field defaults to the real process. */
export interface LookupOptions {
  env?: NodeJS.ProcessEnv;
  cwd?: string;
  /** Called once per process and path when the example file is used. */
  warn?: (message: string) => void;
}

function expandHome(path: string): string {
  return path === '~' || path.startsWith('~/') ? join(homedir(), path.slice(1)) : path;
}

function isFile(path: string): boolean {
  try {
    return statSync(path).isFile();
  } catch {
    return false;
  }
}

function isDir(path: string): boolean {
  try {
    return statSync(path).isDirectory();
  } catch {
    return false;
  }
}

/** Like Python's Path.resolve(): absolute, with symlinks resolved when the path exists. */
function realPath(path: string): string {
  const absolute = resolve(path);
  try {
    return existsSync(absolute) ? realpathSync.native(absolute) : absolute;
  } catch {
    return absolute;
  }
}

/** True when `root` is the root of an installed Polder: it holds a `bundle.json` file. */
export function isBundleRoot(root: string): boolean {
  return isFile(join(root, BUNDLE_MARKER));
}

/** How the project root was found: see resolveProjectRoot(). */
export type RootOrigin = 'env' | 'marker' | 'cwd';

/** The project root and how it was found. */
export interface ResolvedRoot {
  root: string;
  /**
   * `env`: `POLDER_ROOT`; `marker`: the nearest ancestor of the working directory with a root
   * marker; `cwd`: neither, the working directory itself. A `cwd` root is a folder the gateway
   * merely started in, not an installation, so agent discovery skips it (ADR 0025).
   */
  origin: RootOrigin;
}

/**
 * Root of the Polder installation: `POLDER_ROOT`, else the nearest ancestor of the working
 * directory with a root marker (`profiles/`, `polder.yaml`, `polder.example.yaml`), else the
 * working directory; with the rule that found it.
 */
export function resolveProjectRoot(options: Pick<LookupOptions, 'env' | 'cwd'> = {}): ResolvedRoot {
  const env = options.env ?? process.env;
  const cwd = options.cwd ?? process.cwd();
  const override = (env[ENV_ROOT] ?? '').trim();
  if (override) {
    return { root: resolve(cwd, expandHome(override)), origin: 'env' };
  }
  const origin = realPath(cwd);
  for (let candidate = origin; ; candidate = dirname(candidate)) {
    if (
      isDir(join(candidate, ROOT_DIR_MARKER)) ||
      ROOT_FILE_MARKERS.some((marker) => isFile(join(candidate, marker)))
    ) {
      return { root: candidate, origin: 'marker' };
    }
    if (dirname(candidate) === candidate) {
      return { root: origin, origin: 'cwd' };
    }
  }
}

/**
 * Root of the Polder installation (resolveProjectRoot() without the origin). Relative paths in
 * the config resolve against it.
 */
export function projectRoot(options: Pick<LookupOptions, 'env' | 'cwd'> = {}): string {
  return resolveProjectRoot(options).root;
}

const warnedExamplePaths = new Set<string>();

/** Path of the platform config file, or null when there is none at all. */
export function platformConfigPath(options: LookupOptions = {}): string | null {
  const env = options.env ?? process.env;
  const cwd = options.cwd ?? process.cwd();
  const override = (env[ENV_CONFIG] ?? '').trim();
  if (override) {
    const path = resolve(cwd, expandHome(override));
    if (!isFile(path)) {
      throw new PlatformConfigError(`${ENV_CONFIG} points to a missing file: ${path}`);
    }
    return path;
  }
  const inDataDir = dataPlatformConfigFile(env);
  if (inDataDir !== null && isFile(inDataDir)) {
    return inDataDir;
  }
  const root = projectRoot({ env, cwd });
  const config = join(root, CONFIG_NAME);
  if (isFile(config)) {
    return config;
  }
  const example = join(root, EXAMPLE_NAME);
  if (isFile(example)) {
    if (!warnedExamplePaths.has(example)) {
      warnedExamplePaths.add(example);
      (options.warn ?? ((m: string) => process.emitWarning(m)))(
        `no ${CONFIG_NAME} in ${root}; using ${EXAMPLE_NAME}`,
      );
    }
    return example;
  }
  return null;
}

/**
 * The top-level mapping of the platform config file, without env resolution (that happens per
 * section, so a missing secret only stops the component that reads it).
 */
export function readPlatformFile(path: string): Record<string, unknown> {
  const text = readFileSync(path, 'utf-8');
  // js-yaml 5 refuses a source without a document; a file of blanks and comments is empty.
  if (text.split(/\r?\n/).every((line) => NO_CONTENT.test(line))) {
    return {};
  }
  let data: unknown;
  try {
    data = load(text, { schema: PLATFORM_SCHEMA, maxAliases: MAX_ALIASES });
  } catch (err) {
    const reason = err instanceof Error ? err.message : String(err);
    throw new PlatformConfigError(`${path} is not valid YAML: ${reason}`);
  }
  if (data === undefined || data === null) {
    return {};
  }
  if (typeof data !== 'object' || Array.isArray(data)) {
    throw new PlatformConfigError(`${path} must contain a mapping at the top level`);
  }
  return data as Record<string, unknown>;
}

const REF = /\$\$\{|\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}/g;

/**
 * A copy of `value` with every `${NAME}` reference resolved. Objects and arrays are traversed;
 * non-string leaves are returned unchanged. `path` prefixes the locations in the error.
 */
export function resolveEnvRefs(
  value: unknown,
  env: NodeJS.ProcessEnv = process.env,
  path = '',
): unknown {
  const missing: MissingEnvVar[] = [];
  const resolved = resolveNode(value, env, path, missing, { nodes: 0 });
  if (missing.length > 0) {
    throw new UnresolvedEnvVarError(missing);
  }
  return resolved;
}

function resolveNode(
  value: unknown,
  env: NodeJS.ProcessEnv,
  path: string,
  missing: MissingEnvVar[],
  budget: { nodes: number },
): unknown {
  if (++budget.nodes > MAX_RESOLVED_NODES) {
    throw new PlatformConfigError(
      `config is too large to resolve: more than ${MAX_RESOLVED_NODES} values (aliases expand)`,
    );
  }
  if (typeof value === 'string') {
    return value.replace(REF, (match: string, name?: string, fallback?: string) => {
      if (name === undefined) return '${'; // the $${ escape
      const current = env[name];
      if (current) return current;
      if (fallback !== undefined) return fallback;
      missing.push({ name, path });
      return match;
    });
  }
  if (Array.isArray(value)) {
    return value.map((item, i) => resolveNode(item, env, `${path}[${i}]`, missing, budget));
  }
  if (value !== null && typeof value === 'object' && !(value instanceof Date)) {
    // fromEntries defines each key as an own property, so a `__proto__` key stays a plain key
    // instead of replacing the copy's prototype.
    return Object.fromEntries(
      Object.entries(value).map(([key, item]) => [
        key,
        resolveNode(item, env, path ? `${path}.${key}` : key, missing, budget),
      ]),
    );
  }
  return value;
}
