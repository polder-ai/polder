/**
 * The gateway's configuration: the API sections of the shared platform file (`polder.yaml`),
 * validated once at boot.
 *
 * - The file is found like the Python SDK finds it (see platform-config.ts).
 * - The API owns these top-level sections: `api`, `agents`, `threads`, `identity`, `rateLimit`,
 *   `observability`, `persistence`, `media`, `access`, `projects`, `incognito`, `guards` and
 *   `feedback`. In them an unknown key or an invalid value stops the boot, so a typo never leaves
 *   a setting silently at its default.
 * - It also reads a few keys of sections other components own: `web` (the web app's port, for
 *   the sign-in redirects), and the address and shared limits of `fusion`, `rerank` and
 *   `documentTools`. Those sections are validated by their owners, so keys the API does not
 *   read are left alone.
 * - It reads one platform-wide top-level key: `language` (`en` or `nl`, default `en`), the
 *   language of the answers the gateway writes itself. Fusion follows it too; a
 *   `fusion.language` (or `POLDER_FUSION_LANGUAGE`) that names another language stops the boot,
 *   so the two never disagree (#461). A language an admin saved reaches fusion per request.
 * - It reads the platform-wide `assistant` section (`name`, default "Berta"; `gender`, `female`,
 *   `male` or `neutral`, default `female`), which fusion reads and validates too. It is listed
 *   with the API's sections: an unknown key or an invalid value stops the boot (see
 *   common/assistant.ts for the name rule).
 * - It owns the platform-wide `branding` section (`productName`, default "Polder AI", the
 *   brand colors and `mascot`, see common/branding.ts) and the `settings` section (`locked`,
 *   `adminSessionMaxAgeMs`). `branding`, `assistant` and `language` are the defaults of the
 *   runtime settings an admin can change in the web app (settings/settings.service.ts); with
 *   `settings.locked: true` they cannot be changed there.
 * - `${VAR}` references are resolved per section, and only in the keys the API reads. In a
 *   number, boolean or list key the resolved text is parsed by the key's type.
 * - Environment variables win over the file: `POLDER_<SECTION>_<KEY>`, with camelCase keys in
 *   SCREAMING_SNAKE_CASE and one more `_<KEY>` per nesting level, for example `POLDER_API_PORT`,
 *   `POLDER_FUSION_PORT` (the same variable the fusion service reads) or
 *   `POLDER_IDENTITY_KEYCLOAK_ISSUER`; a top-level key is `POLDER_<KEY>` (`POLDER_LANGUAGE`).
 *   Lists are JSON arrays. An agent id is a segment too, with its hyphens as underscores:
 *   `POLDER_AGENTS_WIKI_TOP_K`, `POLDER_AGENTS_TEAM_WIKI_ENABLED` for `agents.team-wiki`. The
 *   variables exist for the built-in agents and for every agent with a discovered manifest.
 * - Every key has a default, except that leaving the API without sign-in must be stated
 *   (`identity.allowAnonymousIdentity`).
 * - Which agents exist comes from their manifests, `<root>/agents/<id>/agent.yaml`
 *   (agent-manifests.ts, ADR 0025). For a built-in agent `agents.<id>.enabled` (default true
 *   when the block exists) switches it off, and without a block it follows its manifest's
 *   `default_enabled`. Any other agent stays off until its block says `enabled: true`: a block
 *   without it (an override such as `POLDER_AGENTS_WIKI_TOP_K` creates one) is not enough. A key
 *   of `agents` must be a valid agent id; one without a manifest is a warning, not a boot error,
 *   so removing an agent needs no second edit, unless it is a likely typo of a discovered id
 *   (edit distance 2 or less), which stops the boot. Two enabled agents on one address, or an
 *   agent on the gateway's own or a platform service's address, stop the boot too.
 *
 * Secrets never live in this object: the session key and the OIDC client secret are read from
 * the environment by the auth module.
 */

import { isAbsolute, resolve } from 'node:path';

import { Logger } from '@nestjs/common';
import type {
  AccessAdmission,
  AgentCapability,
  AgentSource,
  ProjectDocumentExtension,
} from '@polder-ai/shared-types';

import { DEFAULT_LANGUAGE, isLanguage, type Language, LANGUAGES } from '../common/answer-texts';
import {
  ASSISTANT_GENDERS,
  type AssistantConfig,
  DEFAULT_ASSISTANT,
  isAssistantGender,
  normalizeAssistantName,
} from '../common/assistant';
import {
  type BrandingConfig,
  DEFAULT_BRANDING,
  normalizeHexColor,
  normalizeProductName,
} from '../common/branding';
import {
  DEFAULT_GUARDS,
  type GuardsConfig,
  INJECTION_MODES,
  PII_KINDS,
  type PiiKind,
} from '../guards/guards.config';

import { DEFAULT_SOURCE_WAIT, type SourceWaitConfig } from '../gateway/source-watch';

import {
  type AgentDiscovery,
  BUILTIN_AGENT_IDS,
  discoverAgentManifests,
  isBuiltinAgentId,
  isValidAgentId,
  type ManifestLog,
  MANIFEST_ID_PATTERN,
  MAX_AGENT_ID_LENGTH,
  NO_DISCOVERY,
  registryOrder,
  RESERVED_AGENT_IDS,
} from './agent-manifests';
import { dataDir, dbDir, logsDir, relocate } from './data-dir';
import {
  type LookupOptions,
  platformConfigPath,
  projectRoot,
  readPlatformFile,
  resolveEnvRefs,
  resolveProjectRoot,
} from './platform-config';

export interface AgentEndpointConfig {
  endpoint: string;
  timeoutMs: number;
  topK: number;
  /**
   * Per-agent relevance threshold. Snippets returned with score < scoreFloor are dropped before
   * rerank and fusion: a noise filter for agents whose top-K returns mediocre matches when the
   * question is outside their domain. Absent or null disables it.
   */
  scoreFloor?: number;
}

/**
 * An enabled agent (ADR 0025): its `agents.<id>` block over its manifest. The endpoint is
 * `agents.<id>.endpoint`, else http://127.0.0.1:<manifest port>.
 */
export interface AgentConfig extends AgentEndpointConfig {
  id: AgentSource;
  /** The manifest's display_name. */
  displayName: string;
  /** The contract version the manifest declares, `MAJOR.MINOR`. */
  contract: string;
  /** The manifest's capabilities this gateway knows; always includes `search`. */
  capabilities: readonly AgentCapability[];
  /**
   * The environment variable the manifest names for the agent's bearer token (`auth.token_env`),
   * or null. Only the name: the value never enters the configuration.
   */
  authTokenEnv: string | null;
}

export interface FusionConfig {
  host: string;
  port: number;
  /** http://<fusion.host>:<fusion.port>. */
  endpoint: string;
  /** Timeout for the synchronous /synthesize call. */
  timeoutMs: number;
  /**
   * Hard ceiling for the whole streaming /synthesize/stream call, including the wait for a place
   * at the model (fusion's queue) and prompt prefill.
   */
  streamTimeoutMs: number;
  /**
   * Maximum silence between two stream chunks once the first one arrived. Catches a stalled
   * model quickly without capping a long answer that is still producing tokens.
   */
  streamIdleTimeoutMs: number;
  tokenBudgetPerSource: number;
  /**
   * Most questions of one user at fusion at once, waiting or being answered; the next one is told
   * that the model is busy. Absent without sign-in, where it does not apply.
   */
  maxQuestionsPerUser?: number;
}

/**
 * Cross-encoder reranker between the gateway fan-out and fusion. With `enabled` false the
 * gateway skips the call; a timeout or connection failure also falls back to the fan-out order
 * (logged as a warning), so a degraded reranker never breaks chat.
 */
export interface RerankConfig {
  enabled: boolean;
  /** http://<rerank.host>:<rerank.port>. */
  endpoint: string;
  timeoutMs: number;
  topKAfterRerank: number;
  modelName: string;
  /**
   * After rerank, drop a snippet whose score is more than this below the best score of the
   * question (#449); null (the default) cuts nothing. A score difference, because the default
   * cross-encoder returns raw logits. The chat's own files and a project's snippets are never cut.
   */
  maxScoreGap: number | null;
  /** After rerank, also drop a snippet scoring below this; null (the default) cuts nothing. */
  minSnippetScore: number | null;
  /** The best this many snippets always pass the two cuts above (default 1). */
  minSnippetsKept: number;
  /**
   * After rerank, drop a snippet with the same text and title as a better-ranked one (#531), so
   * the next best one takes its place; false (the default, also when absent) until measured. A
   * project's snippets, the chat's own files and incognito uploads are never dropped.
   */
  dropRepeatedSnippets?: boolean;
}

export interface ThreadsConfig {
  /** Absolute; a relative value in the file resolves against the project root. */
  databasePath: string;
  lastN: number;
  followupContextTurns: number;
  autoTitleMaxChars: number;
  /**
   * Minimum cross-encoder score a thread summary needs to be injected into the fusion prompt.
   * 0 disables the gate (always inject); above 0 the gateway scores [question, summary] with
   * the reranker and drops the summary on a low score.
   */
  followupRelevanceThreshold: number;
  /** Rewriting a follow-up question into a standalone search query before retrieval (#433). */
  followupRewrite: FollowupRewriteConfig;
}

/**
 * Follow-up rewriting (#433). With `enabled`, a question in a thread with earlier turns is first
 * sent to fusion's `/rewrite` together with those turns; the standalone query it returns is what
 * the agents search for. The answer prompt still gets the user's own question. Any failure, a
 * busy model, or `timeoutMs` without a reply falls back to searching the question as typed.
 */
export interface FollowupRewriteConfig {
  enabled: boolean;
  /** How long a question waits for the rewrite before it is searched as typed. */
  timeoutMs: number;
}

export interface IdentityConfig {
  cookieName: string;
  cookieMaxAgeMs: number;
  requireHttps: boolean;
  /**
   * Single-user mode without sign-in, for a local quickstart.
   *
   * With `keycloak.enabled` false the global AuthGuard is never registered (app.module.ts), so
   * /api/* is unauthenticated and `req.userId` comes from a value the browser chooses: the
   * identity cookie or an X-User-Id header. Threads and the per-user rate limit are keyed on it,
   * so anyone who can reach the API can act as any user: fine on loopback, unacceptable on a
   * network.
   *
   * Booting therefore fails unless this flag is explicitly true whenever OIDC sign-in is off,
   * and fails again if it is true while api.host is not a loopback address, api.publicUrl is
   * set, or POLDER_MODE is prod (both mean a reverse proxy in front of the gateway).
   */
  allowAnonymousIdentity?: boolean;
  /** OIDC sign-in through Keycloak (BFF pattern). Absent or disabled: anonymous identity. */
  keycloak?: KeycloakConfig;
}

/**
 * Raw identity.keycloakProd: any subset of the keycloak keys. With POLDER_MODE=prod it is
 * merged over identity.keycloak (for example another realm or client); keys it leaves out
 * (groups, cookie name, session lifetime) are inherited.
 */
type KeycloakOverlay = Partial<Omit<KeycloakConfig, 'enabled'>>;

export interface KeycloakConfig {
  enabled: boolean;
  /** OIDC issuer URL (`<keycloak>/realms/<realm>`): the `iss` the tokens must carry. */
  issuer: string;
  /** Confidential-client id as registered in the identity provider. */
  clientId: string;
  /** JWKS URI, fetched and cached for signature verification. Default: derived from issuer. */
  jwksUri: string;
  /** Authorization endpoint the browser is sent to. Default: derived from issuer. */
  authorizationEndpoint: string;
  /** Token endpoint the gateway exchanges the code at. Default: derived from issuer. */
  tokenEndpoint: string;
  /** End-session endpoint for the global logout. Default: derived from issuer. */
  endSessionEndpoint: string;
  /** Group a user must be in to use the app, for example `Polder_Users`. */
  requiredGroup: string;
  /**
   * Group that unlocks admin-only features (the access-admin API), for example
   * `Polder_Admins`. Carried in the session next to requiredGroup so the RoleGuard can gate
   * admin routes. Absent or empty: admin features are inaccessible (fail closed).
   */
  adminGroup?: string;
  /**
   * Whether the web app may start the sign-in by itself when there is no session (useful when
   * the identity provider signs domain users in without a prompt). Reported in the 401 body of
   * GET /api/auth/me; false keeps the manual sign-in screen.
   */
  autoLogin: boolean;
  /** Name of the HTTP-only signed-JWT session cookie. */
  sessionCookieName: string;
  /** Session lifetime in milliseconds: drives both the cookie Max-Age and the JWT exp. */
  sessionMaxAgeMs: number;
  /** Where the identity provider redirects after sign-in: must point at /api/auth/callback. */
  redirectUri: string;
  /** Where the gateway sends the browser after a successful callback. */
  postLoginRedirect: string;
  /**
   * Name of the environment variable holding this client's secret, so a prod overlay can read
   * its own variable from the same environment.
   */
  clientSecretEnv: string;
  /**
   * JWS algorithms accepted on ID and access tokens. Asymmetric algorithms only; the default,
   * `RS256`, is Keycloak's realm default. Pinning the list keeps a token signed with another
   * algorithm out, even when its key is in the JWKS.
   */
  tokenAlgorithms: string[];
  /**
   * Seconds of clock skew allowed between the gateway and the identity provider when checking
   * a token's exp and nbf. Default 30, at most 300.
   */
  clockToleranceSeconds: number;
}

/**
 * How the API was started. In `prod` (behind a reverse proxy) identity.keycloakProd overlays
 * identity.keycloak and api.publicUrl drives the sign-in redirects. Anything else is `dev`.
 */
export type RuntimeMode = 'dev' | 'prod';

/** Reads POLDER_MODE (unset = dev); an unknown value fails the boot. */
export function runtimeMode(env: NodeJS.ProcessEnv = process.env): RuntimeMode {
  const raw = env['POLDER_MODE']?.trim().toLowerCase();
  if (!raw || raw === 'dev') {
    return 'dev';
  }
  if (raw === 'prod') {
    return 'prod';
  }
  throw new Error(`POLDER_MODE must be 'dev' or 'prod', got '${env['POLDER_MODE']}'`);
}

export interface LogRotationConfig {
  enabled: boolean;
  /** Absolute; a relative value in the file resolves against the project root. */
  file: string;
  /** pino-roll size cap, e.g. '10M', '20M', '1G'. */
  maxSize: string;
  maxFiles: number;
  /** Roll interval (e.g. '1d'). */
  interval: string;
}

export interface ObservabilityConfig {
  /** 0 disables the interceptor. */
  slowRequestThresholdMs: number;
  logRotation: LogRotationConfig;
}

export interface PersistenceConfig {
  /** When true, apply pending TypeORM migrations on boot. */
  autoMigrate: boolean;
  /**
   * Windows: open the threads database in a folder the gateway created but could not make
   * private to the user (persistence.module.ts, ensurePrivateDataDir). Default false: the boot
   * stops instead.
   */
  allowUnlimitedDataFolder: boolean;
}

export interface RateLimitConfig {
  /** Window length in milliseconds. */
  ttl: number;
  /** Max requests per window per userId (or IP fallback). */
  limit: number;
}

/** The document-tools service: its address and upload limits come from `documentTools`. */
export interface DocumentToolsConfig {
  /** http://<documentTools.host>:<documentTools.port>. */
  endpoint: string;
  timeoutMs: number;
  pollIntervalMs: number;
  maxFileSizeMb: number;
  allowedMimeTypes: string[];
}

/**
 * Media proxy, GET /api/media/:source/:mediaId. Lists which agent sources the API forwards
 * image requests to; each one is an enabled agent with the `media` capability and resolves its
 * upstream `{endpoint}/v1/media/{mediaId}` URL from its entry in `agents`.
 */
export interface MediaConfig {
  allowedSources: AgentSource[];
  /** Per-call timeout for the upstream `GET {endpoint}/v1/media/{mediaId}` fetch. */
  timeoutMs: number;
}

/**
 * Roles and permissions. Only the switch and the limits live here; the roles themselves are in
 * the database. An absent block means disabled, with the defaults for the other keys, so an
 * admin can prepare roles before the switch is flipped.
 */
export interface AccessConfig {
  /**
   * false: everyone in requiredGroup may do everything. true: the role policy applies. Takes
   * effect on an API restart.
   */
  enabled: boolean;
  /** Who may open the app while enabled. While disabled only requiredGroup gets in. */
  admission: AccessAdmission;
  /**
   * Only groups starting with one of these (case-insensitive) can be bound to a custom role,
   * for example `Polder_`. Never empty.
   */
  roleGroupPrefixes: string[];
  /**
   * Emergency re-login: epoch ms, parsed from an ISO-8601 value with offset; null = off. Once
   * this instant has passed, a session issued before it gets a 401, so its user signs in again
   * and picks up current group memberships. Not enforced before the instant: every session
   * minted until then has an earlier `iat` and would loop through the sign-in.
   */
  sessionsNotBefore: number | null;
}

/**
 * Every file type a project can hold. Local rather than a runtime import from shared-types (see
 * ACCESS_ADMISSIONS below); `satisfies` rejects an entry the shared type does not know, and a
 * spec pins that it equals PROJECT_DOCUMENT_EXTENSIONS.
 */
export const PROJECT_EXTENSIONS = [
  'pdf',
  'docx',
  'xlsx',
  'txt',
  'md',
  'html',
  'doc',
  'xls',
] as const satisfies readonly ProjectDocumentExtension[];

/**
 * Projects: private, user-uploaded document collections (ADR 0017). The agent that declares
 * `projects` (the filesystem agent, whose manifest auth.token_env is
 * POLDER_FILESYSTEM_PROJECTS_TOKEN) stores and indexes them; the gateway keeps the names and limits.
 */
export interface ProjectsConfig {
  /** false: every /api/projects route answers 404 `projects_disabled`, no capability. */
  enabled: boolean;
  /**
   * Largest upload in MiB, at most PROJECT_MAX_FILE_SIZE_MB_CEILING: the default of the runtime
   * setting `projects.maxFileSizeMb` (settings/settings.service.ts), which is what applies.
   */
  maxFileSizeMb: number;
  /** File types that may be uploaded: a subset of PROJECT_EXTENSIONS. */
  allowedExtensions: ProjectDocumentExtension[];
  maxDocumentsPerProject: number;
  maxProjectsPerUser: number;
  /** Sum of the sizes of one user's documents across all projects, in bytes. */
  maxBytesPerUser: number;
  /** Timeout of one call to the agent's /projects routes, in ms. */
  timeoutMs: number;
  /** Hits requested per project search (1 to 50). */
  topK: number;
  /**
   * Most hits a project question may request so that every document of the project can be
   * represented (1 to 50). A project with more documents than `topK` gets up to this many hits;
   * fusion's `contextBudgetTokens` shares its context among them.
   */
  maxSources: number;
  /** Hits scoring below this are dropped before rerank; null keeps every hit. */
  scoreFloor: number | null;
  /**
   * Timeout of one calculation over a project's documents (#319, ADR 0023), in ms: the whole
   * streamed call to the agent's `POST /projects/{pid}/calculate`. Above the agent's own time
   * limit (120 s by default), so the agent reports `time_limit` itself, and below Node's
   * request timeout (300 s). validateProjects always sets it; absent only in configurations
   * that specs build by hand, which then get DEFAULT_PROJECT_CALCULATE_TIMEOUT_MS.
   */
  calculateTimeoutMs?: number;
  /**
   * Megabytes that the uploads in flight (projects, chat files, incognito) may hold in the
   * gateway's memory together, across all users (#386); an upload that does not fit is refused
   * with 503 `upload_busy`. validateProjects always sets it; absent only in configurations that
   * specs build by hand, which then get DEFAULT_PROJECT_MAX_UPLOAD_MEMORY_MB.
   */
  maxUploadMemoryMb?: number;
  /**
   * Milliseconds a client has to send the whole body of one upload once it was admitted to the
   * memory budget (#386); a slower one is cut off and its reservation released. Below Node's
   * request timeout (300 s), which bounds every request. validateProjects always sets it; absent
   * only in configurations that specs build by hand, which then get
   * DEFAULT_PROJECT_UPLOAD_TIMEOUT_MS.
   */
  uploadTimeoutMs?: number;
}

/**
 * Incognito sessions (ADR 0020, #252): kept in the gateway's memory only; their files live in
 * the filesystem agent's ephemeral directory until the session ends. They depend on projects
 * (the agent's project machinery and token), so `projects.enabled: false` turns them off too.
 */
export interface IncognitoConfig {
  /** false: every /api/incognito route answers 404 `incognito_disabled`, no capability. */
  enabled: boolean;
  /** Minutes without a question or upload before a session ends. */
  idleMinutes: number;
  /** Most bytes of files one session holds. */
  maxBytes: number;
  /** Most sessions open at once, across all users. */
  maxSessions: number;
  /** How often the web app sends a heartbeat while a session is open, in seconds. */
  heartbeatSeconds: number;
  /** A session without a heartbeat for this many seconds ends (a closed tab, a crash). */
  heartbeatGraceSeconds: number;
}

/** Ratings of answers (#299, ADR 0031). */
export interface FeedbackConfig {
  /** Default of the runtime setting `feedback.enabled`; false: every feedback route answers 404. */
  enabled: boolean;
}

/** The `settings` section: how the runtime settings and the single-user admin behave. */
export interface SettingsConfig {
  /** true: GET /api/settings still answers, every PUT gets a 409 and the web form is read-only. */
  locked: boolean;
  /** Lifetime of the `polder_admin` cookie set by the claim URL (single-user mode), in ms. */
  adminSessionMaxAgeMs: number;
}

export interface ApiConfig {
  host: string;
  port: number;
  /** pino level; POLDER_LOG_LEVEL wins. */
  logLevel: string;
  /**
   * Explicit CORS origin list: credentials:true cannot be combined with '*', so the list is
   * always explicit.
   */
  corsOrigins: string[];
  /**
   * TLS bundle (PEM files, absolute paths). When present the gateway serves HTTPS, and only
   * then may api.host be a non-loopback address.
   */
  tls?: { certPath: string; keyPath: string };
  /**
   * Public https origin behind a reverse proxy (e.g. https://polder.example.test), where the web
   * app and the API share one origin on :443. In prod mode, requests for this hostname get
   * port-less OIDC redirect URLs; every other host keeps the api.port / web.port URLs. The bare
   * origin, without a trailing slash.
   */
  publicUrl?: string;
  /**
   * The built web app the gateway serves on its own origin (absolute; a relative path in the
   * file starts at the project root). Default: the Angular build output in the repository.
   * Without an index.html in it the gateway serves the API only (see web-app/).
   */
  webRoot: string;
  /** How long a question about every source waits for a slow one (#537). */
  sources: SourceWaitConfig;
}

/** Where `pnpm --filter @polder-ai/web build` writes the web app (angular.json outputPath). */
export const DEFAULT_WEB_ROOT = 'apps/web/dist/web/browser';

export interface PolderConfig {
  /** From POLDER_MODE at boot, not a file key. */
  mode: RuntimeMode;
  /** The project root that relative paths resolved against, not a file key. */
  root: string;
  /** The platform file that was read (null: none was found), not a file key. */
  configPath: string | null;
  /**
   * Top-level `language`, shared with fusion: the language of the gateway's fixed answers
   * (see common/answer-texts.ts).
   */
  language: Language;
  /**
   * Top-level `assistant` section, shared with fusion: the assistant's name and gender (see
   * common/assistant.ts).
   */
  assistant: AssistantConfig;
  /**
   * Top-level `branding` section: product name, brand colors and the mascot, the defaults of the
   * runtime settings (see common/branding.ts).
   */
  branding: BrandingConfig;
  /** Top-level `settings` section, see SettingsConfig. */
  settings: SettingsConfig;
  api: ApiConfig;
  web: { host: string; port: number };
  fusion: FusionConfig;
  rerank: RerankConfig;
  /**
   * The enabled agents only, in registry order (the built-in agents in BUILTIN_AGENT_IDS order,
   * then the others by id): an agent with a discovered manifest and either `enabled: true` in its
   * `agents.<id>` block, or a built-in id with a block without `enabled: false`, or a built-in id
   * without a block and `default_enabled: true` in its manifest.
   */
  agents: Partial<Record<AgentSource, AgentConfig>>;
  threads: ThreadsConfig;
  identity: IdentityConfig;
  rateLimit: RateLimitConfig;
  observability: ObservabilityConfig;
  persistence: PersistenceConfig;
  documentTools: DocumentToolsConfig;
  media: MediaConfig;
  access: AccessConfig;
  projects: ProjectsConfig;
  incognito: IncognitoConfig;
  /** Checks on every retrieved snippet (ADR 0028), see guards/guards.config.ts. */
  guards: GuardsConfig;
  feedback: FeedbackConfig;
}

/* ---- schema: the keys the API knows, for unknown-key checks and env overrides ---------- */

type Leaf = 'string' | 'number' | 'boolean' | 'strings';
interface Branch {
  [key: string]: Leaf | Branch;
}

const AGENT: Branch = {
  enabled: 'boolean',
  endpoint: 'string',
  timeoutMs: 'number',
  topK: 'number',
  scoreFloor: 'number',
};

/** The `agents` section for these agent ids: one AGENT block each. */
export function agentsSchema(ids: Iterable<string>): Branch {
  return Object.fromEntries([...ids].map((id) => [id, AGENT]));
}

const KEYCLOAK_OVERLAY: Branch = {
  issuer: 'string',
  clientId: 'string',
  jwksUri: 'string',
  authorizationEndpoint: 'string',
  tokenEndpoint: 'string',
  endSessionEndpoint: 'string',
  requiredGroup: 'string',
  adminGroup: 'string',
  autoLogin: 'boolean',
  sessionCookieName: 'string',
  sessionMaxAgeMs: 'number',
  redirectUri: 'string',
  postLoginRedirect: 'string',
  clientSecretEnv: 'string',
  tokenAlgorithms: 'strings',
  clockToleranceSeconds: 'number',
};

/** Sections the API owns: every key is known, an unknown one is a boot error. */
export const API_SECTIONS: Readonly<Record<string, Branch>> = {
  api: {
    host: 'string',
    port: 'number',
    logLevel: 'string',
    corsOrigins: 'strings',
    publicUrl: 'string',
    webRoot: 'string',
    tls: { certPath: 'string', keyPath: 'string' },
    sources: { extraWaitMs: 'number', pauseAfterTimeouts: 'number', pauseMs: 'number' },
    services: {
      fusion: {
        timeoutMs: 'number',
        streamTimeoutMs: 'number',
        streamIdleTimeoutMs: 'number',
        maxQuestionsPerUser: 'number',
      },
      rerank: { timeoutMs: 'number' },
      documentTools: { timeoutMs: 'number', pollIntervalMs: 'number' },
    },
  },
  // The built-in agents; validate() and loadConfig() add the discovered ones (agentsSchema).
  agents: agentsSchema(BUILTIN_AGENT_IDS),
  threads: {
    databasePath: 'string',
    lastN: 'number',
    followupContextTurns: 'number',
    autoTitleMaxChars: 'number',
    followupRelevanceThreshold: 'number',
    followupRewrite: { enabled: 'boolean', timeoutMs: 'number' },
  },
  identity: {
    cookieName: 'string',
    cookieMaxAgeMs: 'number',
    requireHttps: 'boolean',
    allowAnonymousIdentity: 'boolean',
    keycloak: { enabled: 'boolean', ...KEYCLOAK_OVERLAY },
    keycloakProd: KEYCLOAK_OVERLAY,
  },
  rateLimit: { ttl: 'number', limit: 'number' },
  observability: {
    slowRequestThresholdMs: 'number',
    logRotation: {
      enabled: 'boolean',
      file: 'string',
      maxSize: 'string',
      maxFiles: 'number',
      interval: 'string',
    },
  },
  persistence: { autoMigrate: 'boolean', allowUnlimitedDataFolder: 'boolean' },
  media: { allowedSources: 'strings', timeoutMs: 'number' },
  access: {
    enabled: 'boolean',
    admission: 'string',
    roleGroupPrefixes: 'strings',
    sessionsNotBefore: 'string',
  },
  projects: {
    enabled: 'boolean',
    maxFileSizeMb: 'number',
    allowedExtensions: 'strings',
    maxDocumentsPerProject: 'number',
    maxProjectsPerUser: 'number',
    maxBytesPerUser: 'number',
    timeoutMs: 'number',
    topK: 'number',
    maxSources: 'number',
    scoreFloor: 'number',
    calculateTimeoutMs: 'number',
    maxUploadMemoryMb: 'number',
    uploadTimeoutMs: 'number',
  },
  incognito: {
    enabled: 'boolean',
    idleMinutes: 'number',
    maxBytes: 'number',
    maxSessions: 'number',
    heartbeatSeconds: 'number',
    heartbeatGraceSeconds: 'number',
  },
  guards: {
    injection: { mode: 'string' },
    stripHiddenText: 'boolean',
    pii: { redact: 'strings' },
  },
  feedback: { enabled: 'boolean' },
  // Shared with fusion, which validates it the same way; listed here so the gateway rejects an
  // unknown key too.
  assistant: { name: 'string', gender: 'string' },
  branding: {
    productName: 'string',
    colors: {
      light: { accent: 'string', secondary: 'string' },
      dark: { accent: 'string', secondary: 'string' },
    },
    mascot: 'boolean',
  },
  settings: { locked: 'boolean', adminSessionMaxAgeMs: 'number' },
};

/** Platform-wide top-level keys the API reads (single values, not sections). */
export const TOP_LEVEL_KEYS: Readonly<Branch> = { language: 'string' };

/** Keys the API reads from sections other components own; the rest of those sections is theirs. */
export const SHARED_READS: Readonly<Record<string, Branch>> = {
  web: { host: 'string', port: 'number' },
  fusion: { host: 'string', port: 'number', tokenBudgetPerSource: 'number', language: 'string' },
  rerank: {
    enabled: 'boolean',
    host: 'string',
    port: 'number',
    topKAfterRerank: 'number',
    modelName: 'string',
    maxScoreGap: 'number',
    minSnippetScore: 'number',
    minSnippetsKept: 'number',
    dropRepeatedSnippets: 'boolean',
  },
  documentTools: {
    host: 'string',
    port: 'number',
    maxFileSizeMb: 'number',
    allowedMimeTypes: 'strings',
  },
};

/**
 * camelCase or a section name → SCREAMING_SNAKE_CASE, like pydantic's to_snake().upper(). A
 * hyphen, which only an agent id has (`team-wiki`), becomes an underscore: a variable name with
 * a hyphen cannot be set from most shells. Agent ids hold no underscore and the keys of an agent
 * block do not end in another key's name, so two paths never share a variable (applyEnvOverrides
 * checks it anyway).
 */
function envSegment(key: string): string {
  return key
    .replace(/([a-z0-9])([A-Z])/g, '$1_$2')
    .replace(/([A-Z])([A-Z][a-z])/g, '$1_$2')
    .replace(/-/g, '_')
    .toUpperCase();
}

/** The override variable of a key path, e.g. ['api', 'port'] → POLDER_API_PORT. */
export function envOverrideName(path: readonly string[]): string {
  return ['POLDER', ...path.map(envSegment)].join('_');
}

/**
 * Every section the API reads, with an `agents` block for the built-in agents and for each id in
 * `agentIds` (the discovered agents).
 */
function readSchema(agentIds: Iterable<string> = []): Record<string, Branch | Leaf> {
  return {
    ...TOP_LEVEL_KEYS,
    ...API_SECTIONS,
    agents: agentsSchema(new Set([...BUILTIN_AGENT_IDS, ...agentIds])),
    ...SHARED_READS,
  };
}

/** Every leaf of the schema with its kind, as [path, kind]. */
export function schemaLeaves(
  sections: Readonly<Record<string, Branch | Leaf>> = readSchema(),
): [string[], Leaf][] {
  const out: [string[], Leaf][] = [];
  const walk = (node: Branch, path: string[]): void => {
    for (const [key, child] of Object.entries(node)) {
      if (typeof child === 'string') out.push([[...path, key], child]);
      else walk(child, [...path, key]);
    }
  };
  walk(sections as Branch, []);
  return out;
}

const TRUE_WORDS = new Set(['1', 'true', 'yes', 'on']);
const FALSE_WORDS = new Set(['0', 'false', 'no', 'off']);

function parseEnvValue(name: string, kind: Leaf, raw: string): unknown {
  const text = raw.trim();
  switch (kind) {
    case 'string':
      return raw;
    case 'number': {
      const value = Number(text);
      if (text.length === 0 || !Number.isFinite(value)) {
        throw new Error(`${name} must be a number, got ${JSON.stringify(raw)}`);
      }
      return value;
    }
    case 'boolean':
      if (TRUE_WORDS.has(text.toLowerCase())) return true;
      if (FALSE_WORDS.has(text.toLowerCase())) return false;
      throw new Error(`${name} must be true or false, got ${JSON.stringify(raw)}`);
    case 'strings': {
      let value: unknown;
      try {
        value = JSON.parse(text);
      } catch {
        value = undefined;
      }
      if (!Array.isArray(value)) {
        throw new Error(
          `${name} must be a JSON array, e.g. ["a", "b"], got ${JSON.stringify(raw)}`,
        );
      }
      return value;
    }
  }
}

function isMapping(value: unknown): value is Record<string, unknown> {
  return (
    value !== null && typeof value === 'object' && !Array.isArray(value) && !(value instanceof Date)
  );
}

/**
 * Applies `POLDER_<SECTION>_<KEY>` overrides to the raw sections, in place. An empty variable
 * counts as unset. Intermediate mappings are created as needed. `agentIds` are the agents with
 * a discovered manifest: they get `POLDER_AGENTS_<ID>_<KEY>` variables like the built-in ones.
 * An id that is not a valid agent id gets none.
 */
export function applyEnvOverrides(
  raw: Record<string, unknown>,
  env: NodeJS.ProcessEnv = process.env,
  agentIds: Iterable<string> = [],
): void {
  const seen = new Map<string, string>();
  for (const [path, kind] of schemaLeaves(readSchema([...agentIds].filter(isValidAgentId)))) {
    const name = envOverrideName(path);
    const other = seen.get(name);
    if (other !== undefined) {
      // Cannot happen with today's keys (see envSegment); refuse rather than guess.
      throw new Error(`${path.join('.')} and ${other} would share the variable ${name}`);
    }
    seen.set(name, path.join('.'));
    const value = env[name];
    if (value === undefined || value === '') continue;
    let node = raw;
    for (const key of path.slice(0, -1)) {
      if (!isMapping(node[key])) node[key] = {};
      node = node[key] as Record<string, unknown>;
    }
    node[path[path.length - 1]] = parseEnvValue(name, kind, value);
  }
}

/** Throws on the first key of `value` that `schema` does not know, depth first. */
function checkKnownKeys(value: unknown, schema: Branch, path: string): void {
  if (value === undefined || value === null) return;
  if (!isMapping(value)) {
    throw new Error(`${path} must be a mapping`);
  }
  for (const [key, child] of Object.entries(value)) {
    const spec = schema[key];
    if (spec === undefined) {
      throw new Error(
        `${path}.${key} is not a known key (allowed: ${Object.keys(schema).join(', ')})`,
      );
    }
    if (typeof spec !== 'string') checkKnownKeys(child, spec, `${path}.${key}`);
  }
}

/**
 * The keys of `agents` are agent ids (any id, not only the built-in ones: ADR 0025 step 4b), and
 * each block has the AGENT keys. An id that breaks the agent id rule or is reserved is a boot
 * error; whether an agent with that id exists is validate()'s warning.
 */
function checkAgentKeys(value: unknown): void {
  if (value === undefined || value === null) return;
  if (!isMapping(value)) throw new Error('agents must be a mapping');
  for (const [id, block] of Object.entries(value)) {
    if (!isValidAgentId(id)) {
      throw new Error(
        `agents.${id} is not a valid agent id: it must match ${MANIFEST_ID_PATTERN.source}, be ` +
          `at most ${MAX_AGENT_ID_LENGTH} characters and not be one of the reserved ids ` +
          `(${RESERVED_AGENT_IDS.join(', ')})`,
      );
    }
    checkKnownKeys(block, AGENT, `agents.${id}`);
  }
}

/* ---- typed reads -------------------------------------------------------------------------- */

/** A numeric constraint and how an error message describes it. */
interface NumberRule {
  test: (value: number) => boolean;
  what: string;
}

const PORT: NumberRule = {
  test: (v) => Number.isInteger(v) && v >= 1 && v <= 65535,
  what: 'an integer between 1 and 65535',
};
const POSITIVE: NumberRule = { test: (v) => v > 0, what: 'a positive number' };
const POSITIVE_INT: NumberRule = {
  test: (v) => Number.isInteger(v) && v > 0,
  what: 'a positive integer',
};
/** The agents answer 422 above 50 hits per search. */
export const AGENT_TOP_K_MAX = 50;
const AGENT_TOP_K: NumberRule = {
  test: (v) => Number.isInteger(v) && v >= 1 && v <= AGENT_TOP_K_MAX,
  what: `an integer between 1 and ${AGENT_TOP_K_MAX}`,
};
const NON_NEGATIVE: NumberRule = { test: (v) => v >= 0, what: 'a number >= 0' };
const NON_NEGATIVE_INT: NumberRule = {
  test: (v) => Number.isInteger(v) && v >= 0,
  what: 'a non-negative integer',
};
const ANY_NUMBER: NumberRule = { test: () => true, what: 'a finite number' };
/** Clock skew allowed on token times: more than five minutes would hide a real clock problem. */
const CLOCK_TOLERANCE_SECONDS: NumberRule = {
  test: (v) => Number.isInteger(v) && v >= 0 && v <= 300,
  what: 'an integer between 0 and 300',
};

/** The wait for a follow-up rewrite (#433): fusion's `/rewrite` accepts the same range. */
const REWRITE_TIMEOUT_MS: NumberRule = {
  test: (v) => Number.isInteger(v) && v >= 100 && v <= 10_000,
  what: 'an integer between 100 and 10000',
};

/** `api.sources` (#537). The upper bounds keep a typo from turning a limit off unnoticed. */
const EXTRA_WAIT_MS: NumberRule = {
  test: (v) => Number.isInteger(v) && v >= 0 && v <= 600_000,
  what: 'an integer between 0 and 600000',
};
const PAUSE_AFTER_TIMEOUTS: NumberRule = {
  test: (v) => Number.isInteger(v) && v >= 0 && v <= 100,
  what: 'an integer between 0 and 100',
};
const PAUSE_MS: NumberRule = {
  test: (v) => Number.isInteger(v) && v >= 1000 && v <= 3_600_000,
  what: 'an integer between 1000 and 3600000',
};

/** Reads one mapping of the raw config with type checks; absent or null keys get the default. */
class Section {
  readonly raw: Record<string, unknown>;

  constructor(
    readonly path: string,
    raw: unknown,
  ) {
    if (raw !== undefined && raw !== null && !isMapping(raw)) {
      throw new Error(`${path} must be a mapping`);
    }
    this.raw = isMapping(raw) ? raw : {};
  }

  /** Own keys only: an agent id such as `constructor` must not find Object.prototype. */
  private value(key: string): unknown {
    const v = Object.hasOwn(this.raw, key) ? this.raw[key] : undefined;
    return v === null ? undefined : v;
  }

  fail(key: string, why: string): never {
    throw new Error(`${this.path}.${key} ${why}`);
  }

  has(key: string): boolean {
    return this.value(key) !== undefined;
  }

  sub(key: string): Section {
    return new Section(`${this.path}.${key}`, this.value(key));
  }

  str(key: string, fallback: string): string {
    const v = this.value(key);
    if (v === undefined) return fallback;
    if (typeof v !== 'string' || v.trim().length === 0) {
      return this.fail(key, `must be a non-empty string, got ${JSON.stringify(v)}`);
    }
    return v;
  }

  optStr(key: string): string | undefined {
    return this.has(key) ? this.str(key, '') : undefined;
  }

  num(key: string, fallback: number, rule: NumberRule = ANY_NUMBER): number {
    const v = this.value(key);
    if (v === undefined) return fallback;
    if (typeof v !== 'number' || !Number.isFinite(v) || !rule.test(v)) {
      return this.fail(key, `must be ${rule.what}, got ${JSON.stringify(v)}`);
    }
    return v;
  }

  bool(key: string, fallback: boolean): boolean {
    const v = this.value(key);
    if (v === undefined) return fallback;
    if (typeof v !== 'boolean') {
      return this.fail(key, `must be true or false, got ${JSON.stringify(v)}`);
    }
    return v;
  }

  strs(key: string, fallback: string[]): string[] {
    const v = this.value(key);
    if (v === undefined) return [...fallback];
    if (
      !Array.isArray(v) ||
      v.length === 0 ||
      !v.every((item) => typeof item === 'string' && item.trim().length > 0)
    ) {
      return this.fail(key, `must be a non-empty array of strings, got ${JSON.stringify(v)}`);
    }
    return v as string[];
  }
}

const LOOPBACK_HOSTS = new Set(['127.0.0.1', 'localhost', '::1']);

/** True for the loopback bind addresses the gateway may serve plain HTTP on. */
export function isLoopbackHost(host: string): boolean {
  return LOOPBACK_HOSTS.has(host.trim().toLowerCase());
}

function httpOrigin(host: string, port: number): string {
  return `http://${host.includes(':') ? `[${host}]` : host}:${port}`;
}

/** Names of this machine: loopback, and the wildcard binds that include it. */
const LOCAL_HOSTS = new Set(['localhost', '::1', '0.0.0.0', '::']);

/**
 * `url` as the address it reaches, `host:port`: the host in lower case, the scheme's default
 * port filled in, and every loopback or wildcard name as `local`, so `http://localhost:8001`
 * and a fusion bound to 127.0.0.1:8001 compare equal. The scheme does not count: one port
 * serves one protocol. Null for a URL that does not parse or is not http(s).
 */
function addressKey(url: string): string | null {
  let parsed: URL;
  try {
    parsed = new URL(url);
  } catch {
    return null;
  }
  if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') return null;
  const host = parsed.hostname.replace(/^\[|\]$/g, '').toLowerCase();
  const port = parsed.port || (parsed.protocol === 'https:' ? '443' : '80');
  const local = LOCAL_HOSTS.has(host) || /^127\.\d+\.\d+\.\d+$/.test(host);
  return `${local ? 'local' : host}:${port}`;
}

/** An addressKey as an error message shows it, never the configured URL (it may hold a secret). */
function describeAddress(key: string): string {
  return key.startsWith('local:') ? `this machine, port ${key.slice('local:'.length)}` : key;
}

/**
 * Throws when two enabled agents resolve to one address, or an agent to the address of the
 * gateway itself or of a platform service (`services`: what it is, and its origin): the gateway
 * would send one agent's searches and media requests to another process.
 */
function checkAgentAddresses(
  agents: PolderConfig['agents'],
  services: readonly (readonly [string, string])[],
): void {
  const taken = new Map<string, string>();
  for (const [what, origin] of services) {
    const key = addressKey(origin);
    if (key !== null && !taken.has(key)) taken.set(key, what);
  }
  for (const agent of Object.values(agents)) {
    if (agent === undefined) continue;
    const key = addressKey(agent.endpoint);
    if (key === null) continue;
    const other = taken.get(key);
    if (other !== undefined) {
      throw new Error(
        `agents.${agent.id}.endpoint and ${other} resolve to the same address ` +
          `(${describeAddress(key)}): each agent needs a port of its own. Set ` +
          `agents.${agent.id}.endpoint, or change the port in its manifest.`,
      );
    }
    taken.set(key, `agents.${agent.id}.endpoint`);
  }
}

/** Levenshtein distance of `a` and `b`; ids are short, so the plain table is cheap. */
function editDistance(a: string, b: string): number {
  let previous = Array.from({ length: b.length + 1 }, (_, j) => j);
  for (let i = 1; i <= a.length; i++) {
    const current = [i];
    for (let j = 1; j <= b.length; j++) {
      const cost = a[i - 1] === b[j - 1] ? 0 : 1;
      current[j] = Math.min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + cost);
    }
    previous = current;
  }
  return previous[b.length];
}

/** The most an `agents` key may differ from a discovered id and still count as its typo. */
const AGENT_TYPO_DISTANCE = 2;

/** The discovered id closest to `id` within AGENT_TYPO_DISTANCE, or undefined. */
function likelyAgentTypo(id: string, discovered: Iterable<string>): string | undefined {
  let best: string | undefined;
  let bestDistance = AGENT_TYPO_DISTANCE + 1;
  for (const candidate of discovered) {
    const distance = editDistance(id, candidate);
    if (distance > 0 && distance < bestDistance) {
      best = candidate;
      bestDistance = distance;
    }
  }
  return best;
}

function fromRoot(root: string, path: string): string {
  return path === ':memory:' || isAbsolute(path) ? path : resolve(root, path);
}

/* ---- access ------------------------------------------------------------------------------- */

const ACCESS_KEYS = ['enabled', 'admission', 'roleGroupPrefixes', 'sessionsNotBefore'] as const;

// Local rather than a runtime import from shared-types: the TypeORM CLI also loads this file
// (via data-source.ts), so its shared-types imports stay type-only. `satisfies` rejects an
// entry the shared type does not know.
const ACCESS_ADMISSIONS = [
  'requiredGroup',
  'requiredGroupOrRole',
] as const satisfies readonly AccessAdmission[];

/** Active Directory's CN limit: a longer prefix could never match a group. */
const ACCESS_PREFIX_MAX_LENGTH = 64;

/** Group-name prefixes a custom role may be bound to when access.roleGroupPrefixes is absent. */
export const DEFAULT_ROLE_GROUP_PREFIXES: readonly string[] = ['Polder_'];

/** YYYY-MM-DDTHH:mm[:ss[.fff]] followed by Z or ±HH:mm; the offset is mandatory. */
const ISO_WITH_OFFSET =
  /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})(?::(\d{2})(?:\.(\d{1,3}))?)?(?:Z|([+-])(\d{2}):(\d{2}))$/;

/**
 * access.sessionsNotBefore → epoch ms. Stricter than Date.parse, which accepts "2026-02-30" and
 * rolls it over to March: a mistyped emergency date must fail the boot, not silently sign
 * everyone out on another day.
 */
function parseSessionsNotBefore(value: unknown, fail: (why: string) => never): number | null {
  if (value === undefined || value === null || value === '') {
    return null;
  }
  const example = 'e.g. "2026-10-01T06:00:00+02:00"';
  // The config file always yields a string here (js-yaml 5 keeps timestamps as strings). A Date
  // can only come from code that builds the config itself, and it no longer shows whether the
  // source had an offset, so the offset rule could not be checked.
  if (value instanceof Date) {
    return fail(
      `sessionsNotBefore must be a string (${example}), not a Date: a Date does not show ` +
        'whether the offset was given',
    );
  }
  const bad = (): never =>
    fail(
      `sessionsNotBefore must be an ISO-8601 date-time with an offset (${example}), ` +
        `got ${JSON.stringify(value)}`,
    );
  if (typeof value !== 'string') {
    return bad();
  }
  const m = ISO_WITH_OFFSET.exec(value);
  if (!m) {
    return bad();
  }
  const [year, month, day, hour, minute, second, ms, offHour, offMinute] = [
    m[1],
    m[2],
    m[3],
    m[4],
    m[5],
    m[6] ?? '0',
    (m[7] ?? '0').padEnd(3, '0'),
    m[9] ?? '0',
    m[10] ?? '0',
  ].map(Number);
  const daysInMonth = new Date(Date.UTC(year, month, 0)).getUTCDate();
  if (
    month < 1 ||
    month > 12 ||
    day < 1 ||
    day > daysInMonth ||
    hour > 23 ||
    minute > 59 ||
    second > 59 ||
    offHour > 14 ||
    offMinute > 59
  ) {
    return bad();
  }
  const offsetMinutes = (m[8] === '-' ? -1 : 1) * (offHour * 60 + offMinute);
  return Date.UTC(year, month - 1, day, hour, minute, second, ms) - offsetMinutes * 60_000;
}

/**
 * The access block. Validated hard: an unknown key is a boot error (a typo such as
 * `enable: true` must not leave the policy off unnoticed), and so is every out-of-range value.
 * Absent block = disabled with the defaults; a present key is never replaced by a default.
 *
 * Exported so specs elsewhere can build an AccessConfig from a partial block.
 */
export function validateAccess(raw: unknown): AccessConfig {
  const defaults: AccessConfig = {
    enabled: false,
    admission: 'requiredGroupOrRole',
    roleGroupPrefixes: [...DEFAULT_ROLE_GROUP_PREFIXES],
    sessionsNotBefore: null,
  };
  // `access:` with nothing under it parses as null.
  if (raw === undefined || raw === null) {
    return defaults;
  }
  if (!isMapping(raw)) {
    throw new Error('access must be a mapping when set');
  }
  const fail = (why: string): never => {
    throw new Error(`access.${why}`);
  };
  const a = raw;

  for (const key of Object.keys(a)) {
    if (!(ACCESS_KEYS as readonly string[]).includes(key)) {
      fail(`${key} is not a known key (allowed: ${ACCESS_KEYS.join(', ')})`);
    }
  }

  let enabled = defaults.enabled;
  if (a['enabled'] !== undefined) {
    if (typeof a['enabled'] !== 'boolean') {
      fail(`enabled must be true or false, got ${JSON.stringify(a['enabled'])}`);
    }
    enabled = a['enabled'] as boolean;
  }

  let admission = defaults.admission;
  if (a['admission'] !== undefined) {
    const value = a['admission'];
    if (!(ACCESS_ADMISSIONS as readonly unknown[]).includes(value)) {
      fail(
        `admission must be one of ${ACCESS_ADMISSIONS.join(', ')}, got ${JSON.stringify(value)}`,
      );
    }
    admission = value as AccessAdmission;
  }

  let roleGroupPrefixes = defaults.roleGroupPrefixes;
  if (a['roleGroupPrefixes'] !== undefined) {
    const list = a['roleGroupPrefixes'];
    // Empty would make every custom role impossible to bind; the operator meant something
    // else, so say so instead of accepting it.
    if (!Array.isArray(list) || list.length === 0) {
      fail(
        'roleGroupPrefixes must be a non-empty list of group-name prefixes, e.g. [Polder_], ' +
          `got ${JSON.stringify(list)}`,
      );
    }
    roleGroupPrefixes = (list as unknown[]).map((prefix, i) => {
      if (
        typeof prefix !== 'string' ||
        prefix.length === 0 ||
        prefix.trim() !== prefix ||
        prefix.length > ACCESS_PREFIX_MAX_LENGTH
      ) {
        return fail(
          `roleGroupPrefixes[${i}] must be a non-empty string of at most ` +
            `${ACCESS_PREFIX_MAX_LENGTH} characters without surrounding spaces, ` +
            `got ${JSON.stringify(prefix)}`,
        );
      }
      return prefix;
    });
  }

  return {
    enabled,
    admission,
    roleGroupPrefixes,
    sessionsNotBefore: parseSessionsNotBefore(a['sessionsNotBefore'], fail),
  };
}

/**
 * The boot-log line for roles and permissions: `access: enabled=<bool> admission=<…>
 * roles=<n>`, plus the emergency re-login moment when one is set. The count comes from the
 * caller (roles stored in the database); group names and prefixes stay out of the log.
 */
export function accessStatusLine(access: AccessConfig, counts: { roles: number }): string {
  const line =
    `access: enabled=${access.enabled} admission=${access.admission} ` + `roles=${counts.roles}`;
  return access.sessionsNotBefore === null
    ? line
    : `${line} sessionsNotBefore=${new Date(access.sessionsNotBefore).toISOString()}`;
}

/* ---- api ---------------------------------------------------------------------------------- */

/**
 * api.publicUrl must be a bare absolute https origin: the auth flow appends `/api/auth/callback`
 * and `/` to it, so a path, query, fragment or userinfo would produce broken redirect URLs.
 * Absent/null means "not configured".
 */
function validatePublicUrl(raw: unknown): string | undefined {
  if (raw === undefined || raw === null) {
    return undefined;
  }
  const fail = (why: string): never => {
    throw new Error(`api.publicUrl ${why} (e.g. https://polder.example.test)`);
  };
  if (typeof raw !== 'string' || raw.trim().length === 0) {
    return fail('must be a non-empty string when set');
  }
  let url: URL;
  try {
    url = new URL(raw.trim());
  } catch {
    return fail('must be an absolute URL');
  }
  if (url.protocol !== 'https:') {
    fail('must use https://');
  }
  if (url.username || url.password) {
    fail('must not contain credentials');
  }
  if (url.pathname !== '/' || url.search || url.hash || /[?#]/.test(raw)) {
    fail('must be a bare origin without path, query or fragment');
  }
  // URL.origin lower-cases the host and drops the trailing slash.
  return url.origin;
}

/* ---- identity ----------------------------------------------------------------------------- */

const DEFAULT_CLIENT_SECRET_ENV = 'POLDER_KEYCLOAK_CLIENT_SECRET';
const ENV_NAME = /^[A-Za-z_][A-Za-z0-9_]*$/;

/** Asymmetric JWS algorithms an identity provider may sign tokens with (RFC 7518, RFC 8037). */
const TOKEN_ALGORITHMS = new Set([
  'RS256',
  'RS384',
  'RS512',
  'PS256',
  'PS384',
  'PS512',
  'ES256',
  'ES384',
  'ES512',
  'EdDSA',
  'Ed25519',
]);

function validateKeycloak(identity: Section, mode: RuntimeMode): KeycloakConfig | undefined {
  const dev = identity.sub('keycloak');
  if (!dev.bool('enabled', false)) {
    return undefined;
  }
  // Prod signs in against its own realm or client; without an overlay it would silently sign
  // users in through the dev one, so require it.
  let kc = dev;
  if (mode === 'prod') {
    if (!isMapping(identity.raw['keycloakProd'])) {
      throw new Error(
        'identity.keycloakProd is required when POLDER_MODE=prod and identity.keycloak.enabled is true',
      );
    }
    const overlay = identity.raw['keycloakProd'] as KeycloakOverlay;
    kc = new Section('identity.keycloak(+keycloakProd)', { ...dev.raw, ...overlay });
  }
  const required = (key: string): string => {
    const v = kc.raw[key];
    if (typeof v !== 'string' || v.trim().length === 0) {
      return kc.fail(key, 'is required when enabled=true');
    }
    return v;
  };
  const issuer = required('issuer');
  // Keycloak's endpoint layout under the issuer; other providers set the endpoints explicitly.
  const oidc = `${issuer.replace(/\/+$/, '')}/protocol/openid-connect`;
  const clientSecretEnv = kc.str('clientSecretEnv', DEFAULT_CLIENT_SECRET_ENV);
  if (!ENV_NAME.test(clientSecretEnv)) {
    kc.fail(
      'clientSecretEnv',
      `must be an environment variable name, got ${JSON.stringify(clientSecretEnv)}`,
    );
  }
  const adminGroup = kc.raw['adminGroup'];
  if (adminGroup !== undefined && adminGroup !== null && typeof adminGroup !== 'string') {
    kc.fail('adminGroup', `must be a string, got ${JSON.stringify(adminGroup)}`);
  }
  const tokenAlgorithms = kc.strs('tokenAlgorithms', ['RS256']);
  const unknown = tokenAlgorithms.filter((alg) => !TOKEN_ALGORITHMS.has(alg));
  if (unknown.length > 0) {
    kc.fail(
      'tokenAlgorithms',
      `must list asymmetric JWS algorithms (${[...TOKEN_ALGORITHMS].join(', ')}), got ${JSON.stringify(unknown)}`,
    );
  }
  return {
    enabled: true,
    issuer,
    clientId: required('clientId'),
    jwksUri: kc.str('jwksUri', `${oidc}/certs`),
    authorizationEndpoint: kc.str('authorizationEndpoint', `${oidc}/auth`),
    tokenEndpoint: kc.str('tokenEndpoint', `${oidc}/token`),
    endSessionEndpoint: kc.str('endSessionEndpoint', `${oidc}/logout`),
    requiredGroup: required('requiredGroup'),
    ...(typeof adminGroup === 'string' && adminGroup.trim().length > 0 ? { adminGroup } : {}),
    // A quoted "false" would otherwise read as "on" and sign users in anyway.
    autoLogin: kc.bool('autoLogin', true),
    sessionCookieName: kc.str('sessionCookieName', 'polder_session'),
    sessionMaxAgeMs: kc.num('sessionMaxAgeMs', 28_800_000, POSITIVE_INT),
    redirectUri: required('redirectUri'),
    postLoginRedirect: required('postLoginRedirect'),
    clientSecretEnv,
    tokenAlgorithms,
    clockToleranceSeconds: kc.num('clockToleranceSeconds', 30, CLOCK_TOLERANCE_SECONDS),
  };
}

/* ---- the whole config --------------------------------------------------------------------- */

/**
 * Validates the raw sections (as js-yaml parses the file, env overrides applied) and fills in
 * the defaults. Exported for tests: `loadConfig()` reads the real file off disk, so pinning
 * boot-time guards means driving the validator directly. `data` is `POLDER_DATA_DIR` (null in
 * checkout mode): the writable paths move under it (data-dir.ts). `discovery` holds the agent
 * manifests found under the root (agent-manifests.ts); without it no agent is enabled. `warn`
 * receives the notices that do not stop the boot (an agent block without a manifest, a media
 * source that is dropped).
 */
export function validate(
  cfg: unknown,
  mode: RuntimeMode = runtimeMode(),
  root: string = projectRoot(),
  configPath: string | null = null,
  data: string | null = null,
  discovery: AgentDiscovery = NO_DISCOVERY,
  warn: (message: string) => void = warnOnce,
): PolderConfig {
  if (!isMapping(cfg)) {
    throw new Error('the platform config must be a mapping at the top level');
  }
  for (const [name, schema] of Object.entries(API_SECTIONS)) {
    // access has its own messages, see validateAccess; agents is keyed by agent id, see below.
    if (name !== 'access' && name !== 'agents') checkKnownKeys(cfg[name], schema, name);
  }
  checkAgentKeys(cfg['agents']);

  // ---- language (top level, shared with fusion) ----
  const languageRaw = cfg['language'] ?? DEFAULT_LANGUAGE;
  if (!isLanguage(languageRaw)) {
    throw new Error(
      `language must be one of ${LANGUAGES.join(', ')}, got ${JSON.stringify(languageRaw)}`,
    );
  }
  const language: Language = languageRaw;
  // fusion.language (or POLDER_FUSION_LANGUAGE) is the fusion service's own setting; when it
  // names another language the gateway's fixed texts and fusion's would be in two languages in
  // one answer (#461). One setting decides: the check refuses a mismatch.
  const fusionLanguage = isMapping(cfg['fusion']) ? cfg['fusion']['language'] : undefined;
  if (fusionLanguage !== undefined && fusionLanguage !== null && fusionLanguage !== language) {
    throw new Error(
      `fusion.language (${JSON.stringify(fusionLanguage)}) differs from language ` +
        `(${JSON.stringify(language)}): the gateway and fusion would answer in different ` +
        'languages. Remove fusion.language (fusion then follows language), or set both to the ' +
        'same value.',
    );
  }

  // ---- assistant (top-level section, shared with fusion) ----
  const assistant = validateAssistant(cfg['assistant']);

  // ---- branding and settings (runtime-settings defaults, see settings/settings.service.ts) ----
  const branding = validateBranding(cfg['branding']);
  const settingsRaw = new Section('settings', cfg['settings']);
  const settings: SettingsConfig = {
    locked: settingsRaw.bool('locked', false),
    adminSessionMaxAgeMs: settingsRaw.num('adminSessionMaxAgeMs', 43_200_000, POSITIVE_INT),
  };

  // ---- api ----
  const api = new Section('api', cfg['api']);
  const host = api.str('host', '127.0.0.1');
  const tlsRaw = api.raw['tls'];
  let tls: ApiConfig['tls'];
  if (tlsRaw !== undefined && tlsRaw !== null) {
    const t = api.sub('tls');
    for (const key of ['certPath', 'keyPath']) {
      if (!t.has(key)) t.fail(key, 'is required when api.tls is set');
    }
    tls = {
      certPath: fromRoot(root, t.str('certPath', '')),
      keyPath: fromRoot(root, t.str('keyPath', '')),
    };
  }
  // Loopback may run plain HTTP. Any other bind (network access) must use TLS: the gateway
  // never serves sessions or answers to the network in cleartext.
  if (!isLoopbackHost(host) && !tls) {
    throw new Error(
      `api.host is ${host}, which is not a loopback address, but api.tls is not set. ` +
        'Configure api.tls (certPath and keyPath) or bind api.host to 127.0.0.1.',
    );
  }
  const sources = api.sub('sources');
  const apiConfig: ApiConfig = {
    host,
    port: api.num('port', 3000, PORT),
    logLevel: api.str('logLevel', 'info'),
    // No cross-origin caller by default: the gateway serves the web app on its own origin. Dev
    // mode (`ng serve` on :4200) sets POLDER_API_CORS_ORIGINS (run-all --dev does).
    corsOrigins: api.strs('corsOrigins', []),
    webRoot: fromRoot(root, api.str('webRoot', DEFAULT_WEB_ROOT)),
    sources: {
      extraWaitMs: sources.num('extraWaitMs', DEFAULT_SOURCE_WAIT.extraWaitMs, EXTRA_WAIT_MS),
      pauseAfterTimeouts: sources.num(
        'pauseAfterTimeouts',
        DEFAULT_SOURCE_WAIT.pauseAfterTimeouts,
        PAUSE_AFTER_TIMEOUTS,
      ),
      pauseMs: sources.num('pauseMs', DEFAULT_SOURCE_WAIT.pauseMs, PAUSE_MS),
    },
    ...(tls ? { tls } : {}),
  };
  const publicUrl = validatePublicUrl(api.raw['publicUrl']);
  if (publicUrl !== undefined) apiConfig.publicUrl = publicUrl;
  const services = api.sub('services');

  // ---- web (the web app's section; the API reads its address only) ----
  const webRaw = new Section('web', cfg['web']);
  const web = { host: webRaw.str('host', '127.0.0.1'), port: webRaw.num('port', 4200, PORT) };

  // ---- platform services: address from their own section, client limits from api.services ----
  const fusionRaw = new Section('fusion', cfg['fusion']);
  const fusionClient = services.sub('fusion');
  const fusionHost = fusionRaw.str('host', '127.0.0.1');
  const fusionPort = fusionRaw.num('port', 8001, PORT);
  const fusion: FusionConfig = {
    host: fusionHost,
    port: fusionPort,
    endpoint: httpOrigin(fusionHost, fusionPort),
    timeoutMs: fusionClient.num('timeoutMs', 120_000, POSITIVE),
    streamTimeoutMs: fusionClient.num('streamTimeoutMs', 600_000, POSITIVE),
    streamIdleTimeoutMs: fusionClient.num('streamIdleTimeoutMs', 30_000, POSITIVE),
    tokenBudgetPerSource: fusionRaw.num('tokenBudgetPerSource', 2000, POSITIVE_INT),
  };

  const rerankRaw = new Section('rerank', cfg['rerank']);
  const rerank: RerankConfig = {
    enabled: rerankRaw.bool('enabled', true),
    endpoint: httpOrigin(rerankRaw.str('host', '127.0.0.1'), rerankRaw.num('port', 8004, PORT)),
    timeoutMs: services.sub('rerank').num('timeoutMs', 5000, POSITIVE),
    topKAfterRerank: rerankRaw.num('topKAfterRerank', 5, POSITIVE_INT),
    modelName: rerankRaw.str('modelName', 'cross-encoder/mmarco-mMiniLMv2-L12-H384-v1'),
    maxScoreGap: rerankRaw.has('maxScoreGap')
      ? rerankRaw.num('maxScoreGap', 0, NON_NEGATIVE)
      : null,
    minSnippetScore: rerankRaw.has('minSnippetScore') ? rerankRaw.num('minSnippetScore', 0) : null,
    minSnippetsKept: rerankRaw.num('minSnippetsKept', 1, POSITIVE_INT),
    dropRepeatedSnippets: rerankRaw.bool('dropRepeatedSnippets', false),
  };

  const docRaw = new Section('documentTools', cfg['documentTools']);
  const docClient = services.sub('documentTools');
  const documentTools: DocumentToolsConfig = {
    endpoint: httpOrigin(docRaw.str('host', '127.0.0.1'), docRaw.num('port', 8007, PORT)),
    timeoutMs: docClient.num('timeoutMs', 60_000, POSITIVE),
    pollIntervalMs: docClient.num('pollIntervalMs', 1000, POSITIVE),
    maxFileSizeMb: docRaw.num('maxFileSizeMb', 25, POSITIVE),
    allowedMimeTypes: docRaw.strs('allowedMimeTypes', ['application/pdf']),
  };

  // ---- agents (ADR 0025: the manifests say which exist, the blocks which are queried) ----
  const agentsRaw = new Section('agents', cfg['agents']);
  const manifests = new Map(discovery.manifests.map((m) => [m.id, m]));
  const agents: PolderConfig['agents'] = {};
  // Registry order; ids with a block but no manifest are visited too, for their checks.
  const ids = registryOrder([
    ...BUILTIN_AGENT_IDS,
    ...manifests.keys(),
    ...Object.keys(agentsRaw.raw),
  ]);
  for (const id of ids) {
    // Every block is checked, an enabled one or not, so a typo still stops the boot.
    const a = agentsRaw.sub(id);
    const hasBlock = Object.hasOwn(agentsRaw.raw, id);
    const enabledInBlock = a.bool('enabled', true);
    const manifest = manifests.get(id);
    const spec: AgentEndpointConfig = {
      // The manifest names a port, never a host: the default stays on loopback.
      endpoint: a.str('endpoint', manifest ? `http://127.0.0.1:${manifest.port}` : ''),
      timeoutMs: a.num('timeoutMs', 90_000, POSITIVE),
      topK: a.num('topK', 10, AGENT_TOP_K),
    };
    if (a.has('scoreFloor')) spec.scoreFloor = a.num('scoreFloor', 0);
    if (manifest === undefined) {
      // A block for an id next to a discovered one is a typo: the agent the operator meant
      // would silently keep its defaults (or stay off), so stop the boot. A built-in id is
      // never a typo.
      const meant = isBuiltinAgentId(id) ? undefined : likelyAgentTypo(id, manifests.keys());
      if (hasBlock && meant !== undefined) {
        throw new Error(
          `agents.${id} matches no discovered agent manifest: did you mean ${meant}? Rename ` +
            `the block to agents.${meant}, or remove it.`,
        );
      }
      if (hasBlock && enabledInBlock) {
        warn(
          `agents.${id} is configured, but no manifest ${id}/agent.yaml was discovered under ` +
            `${root}: the ${id} agent is not queried`,
        );
      }
      continue;
    }
    if (!isBuiltinAgentId(id)) {
      // default_enabled counts for the built-in ids only, and a block alone does not enable
      // another agent either: an override such as POLDER_AGENTS_<ID>_TOP_K creates one. Only an
      // explicit `enabled: true` does.
      if (!(a.has('enabled') && enabledInBlock)) {
        if (!a.has('enabled')) {
          warn(
            `agent ${id} was discovered (${id}/agent.yaml), but polder.yaml does not set ` +
              `agents.${id}.enabled: true: the ${id} agent is not queried. Set ` +
              `agents.${id}.enabled: true (or ${envOverrideName(['agents', id, 'enabled'])}=true) ` +
              'to enable it.',
          );
        }
        continue;
      }
    } else if (hasBlock ? !enabledInBlock : !manifest.defaultEnabled) {
      continue;
    }
    agents[id] = {
      id,
      displayName: manifest.displayName,
      contract: manifest.contract,
      capabilities: manifest.capabilities,
      authTokenEnv: manifest.auth?.tokenEnv ?? null,
      ...spec,
    };
  }
  const enabledAgents = Object.keys(agents) as AgentSource[];
  checkAgentAddresses(agents, [
    ['the gateway (api.host, api.port)', httpOrigin(host, apiConfig.port)],
    ...(publicUrl !== undefined ? [['the gateway (api.publicUrl)', publicUrl] as const] : []),
    ['fusion (fusion.host, fusion.port)', fusion.endpoint],
    ['rerank (rerank.host, rerank.port)', rerank.endpoint],
    ['documentTools (documentTools.host, documentTools.port)', documentTools.endpoint],
  ]);
  warnWhenCoverageNoteCannotAppear(agents, rerank.topKAfterRerank);

  // ---- threads ----
  const t = new Section('threads', cfg['threads']);
  const threads: ThreadsConfig = {
    // Writable: under <data>/db with POLDER_DATA_DIR set, else the project root (data-dir.ts).
    databasePath: relocate(t.str('databasePath', 'data/threads.db'), root, dbDir(data), 'data'),
    lastN: t.num('lastN', 20, POSITIVE_INT),
    followupContextTurns: t.num('followupContextTurns', 1, NON_NEGATIVE_INT),
    autoTitleMaxChars: t.num('autoTitleMaxChars', 60, POSITIVE_INT),
    followupRelevanceThreshold: t.num('followupRelevanceThreshold', 0),
    followupRewrite: {
      // Off until the gain is measured on hardware (docs/operations/evaluation.md).
      enabled: t.sub('followupRewrite').bool('enabled', false),
      timeoutMs: t.sub('followupRewrite').num('timeoutMs', 1000, REWRITE_TIMEOUT_MS),
    },
  };

  // ---- identity ----
  const id = new Section('identity', cfg['identity']);
  const keycloak = validateKeycloak(id, mode);
  const allowAnonymousIdentity = id.bool('allowAnonymousIdentity', false);
  const identity: IdentityConfig = {
    cookieName: id.str('cookieName', 'polder_uid'),
    cookieMaxAgeMs: id.num('cookieMaxAgeMs', 31_536_000_000, POSITIVE_INT),
    requireHttps: id.bool('requireHttps', false),
    ...(allowAnonymousIdentity ? { allowAnonymousIdentity: true } : {}),
    ...(keycloak ? { keycloak } : {}),
  };
  // Read either way, so that a wrong value stops the boot before sign-in is turned on.
  const maxQuestionsPerUser = fusionClient.num('maxQuestionsPerUser', 3, POSITIVE_INT);
  if (identity.keycloak?.enabled) fusion.maxQuestionsPerUser = maxQuestionsPerUser;

  // Fail closed when there is no authenticated subject. With OIDC sign-in off, AuthModule (and
  // with it the global AuthGuard) is never loaded, so /api/* is open and `req.userId` comes from
  // a cookie or header the client controls: anyone can act as any user. That is fine on a
  // single-user loopback setup and unacceptable anywhere else, so the combination must be
  // stated explicitly and can never reach the network.
  if (!keycloak) {
    if (!allowAnonymousIdentity) {
      throw new Error(
        'identity.keycloak.enabled is not true, which leaves /api/* unauthenticated and keys ' +
          'every thread and rate limit on a browser-supplied cookie or header. Enable Keycloak ' +
          'sign-in, or set identity.allowAnonymousIdentity: true to run single-user on loopback.',
      );
    }
    if (!isLoopbackHost(host)) {
      throw new Error(
        `identity.allowAnonymousIdentity is true while api.host is ${host}. Anonymous identity is ` +
          'a single-user loopback mode and must never be reachable from the network: every ' +
          'visitor could act as any user. Bind api.host to 127.0.0.1, or enable Keycloak sign-in.',
      );
    }
    // A loopback bind is not enough behind a reverse proxy (api.publicUrl, POLDER_MODE=prod):
    // the proxy forwards the network to the gateway over loopback.
    if (apiConfig.publicUrl !== undefined || mode === 'prod') {
      const why = mode === 'prod' ? 'POLDER_MODE is prod' : 'api.publicUrl is set';
      throw new Error(
        `identity.allowAnonymousIdentity is true while ${why}. Behind a reverse proxy the ` +
          'gateway is reachable from the network, and anonymous identity would let every ' +
          'visitor act as any user. Enable Keycloak sign-in, or remove api.publicUrl and run ' +
          'single-user on loopback without POLDER_MODE=prod.',
      );
    }
  }

  // ---- rate limit, observability, persistence ----
  const rl = new Section('rateLimit', cfg['rateLimit']);
  const rateLimit: RateLimitConfig = {
    ttl: rl.num('ttl', 60_000, POSITIVE_INT),
    limit: rl.num('limit', 30, POSITIVE_INT),
  };

  const obs = new Section('observability', cfg['observability']);
  const rot = obs.sub('logRotation');
  const observability: ObservabilityConfig = {
    slowRequestThresholdMs: obs.num('slowRequestThresholdMs', 5000, NON_NEGATIVE),
    logRotation: {
      enabled: rot.bool('enabled', false),
      file: relocate(rot.str('file', 'data/api.log'), root, logsDir(data, 'api'), 'data'),
      maxSize: rot.str('maxSize', '20M'),
      maxFiles: rot.num('maxFiles', 14, POSITIVE_INT),
      interval: rot.str('interval', '1d'),
    },
  };

  const ps = new Section('persistence', cfg['persistence']);
  const persistence: PersistenceConfig = {
    autoMigrate: ps.bool('autoMigrate', true),
    allowUnlimitedDataFolder: ps.bool('allowUnlimitedDataFolder', false),
  };

  // ---- media ----
  // Default: every enabled agent with the media capability. An id the gateway does not know is
  // a typo and fails at boot rather than on first use; a known agent that is not enabled, or
  // serves no images, is dropped with a warning, so disabling an agent needs no second edit.
  const mediaRaw = new Section('media', cfg['media']);
  // Own keys only: an id such as `constructor` must not find Object.prototype.
  const enabledAgent = (id: AgentSource): AgentConfig | undefined =>
    Object.hasOwn(agents, id) ? agents[id] : undefined;
  const servesMedia = (id: AgentSource): boolean =>
    enabledAgent(id)?.capabilities.includes('media') ?? false;
  const listedSources = mediaRaw.strs('allowedSources', enabledAgents.filter(servesMedia));
  const allowedSources: AgentSource[] = [];
  // Known: a built-in agent or one with a discovered manifest, enabled or not.
  const knownAgents = registryOrder([...BUILTIN_AGENT_IDS, ...manifests.keys()]);
  for (const source of listedSources) {
    if (!knownAgents.includes(source)) {
      throw new Error(
        `media.allowedSources entry "${source}" is not an agent this gateway knows ` +
          `(${knownAgents.join(', ')})`,
      );
    }
    const id: AgentSource = source;
    if (enabledAgent(id) === undefined) {
      warn(`media.allowedSources entry "${id}" is not an enabled agent: ignored`);
    } else if (!servesMedia(id)) {
      warn(`media.allowedSources entry "${id}" does not declare the media capability: ignored`);
    } else if (!allowedSources.includes(id)) {
      allowedSources.push(id);
    }
  }
  const media: MediaConfig = {
    allowedSources,
    timeoutMs: mediaRaw.num('timeoutMs', 15_000, POSITIVE),
  };

  // ---- projects (stored by the agent that declares `projects`, the filesystem agent) ----
  const projects = validateProjects(new Section('projects', cfg['projects']));
  const incognito = validateIncognito(new Section('incognito', cfg['incognito']));
  const guards = validateGuards(new Section('guards', cfg['guards']));
  const feedback: FeedbackConfig = {
    enabled: new Section('feedback', cfg['feedback']).bool('enabled', false),
  };

  return {
    mode,
    root,
    configPath,
    language,
    assistant,
    branding,
    settings,
    api: apiConfig,
    web,
    fusion,
    rerank,
    agents,
    threads,
    identity,
    rateLimit,
    observability,
    persistence,
    documentTools,
    media,
    // Roles and permissions: off unless the block says otherwise, see validateAccess.
    access: validateAccess(cfg['access']),
    projects,
    incognito,
    guards,
    feedback,
  };
}

/** The `guards` section (ADR 0028): every key has a default, and `pii.redact` may be empty. */
function validateGuards(g: Section): GuardsConfig {
  const injection = g.sub('injection');
  const mode = injection.str('mode', DEFAULT_GUARDS.injection.mode);
  if (!isOneOf(INJECTION_MODES, mode)) {
    return injection.fail(
      'mode',
      `must be one of ${INJECTION_MODES.join(', ')}, got ${JSON.stringify(mode)}`,
    );
  }
  const pii = g.sub('pii');
  const listed = pii.raw['redact'];
  const empty = Array.isArray(listed) && listed.length === 0;
  const redact = empty ? [] : pii.strs('redact', DEFAULT_GUARDS.pii.redact);
  if (!redact.every((kind): kind is PiiKind => isOneOf(PII_KINDS, kind))) {
    return pii.fail(
      'redact',
      `must list only ${PII_KINDS.join(', ')}, got ${JSON.stringify(redact)}`,
    );
  }
  return {
    injection: { mode },
    stripHiddenText: g.bool('stripHiddenText', DEFAULT_GUARDS.stripHiddenText),
    pii: { redact },
  };
}

function isOneOf<T extends string>(values: readonly T[], value: string): value is T {
  return (values as readonly string[]).includes(value);
}

/** Default of incognito.maxBytes: 100 MiB. */
export const DEFAULT_INCOGNITO_MAX_BYTES = 100 * 1024 * 1024;

/**
 * The `incognito` section: every key has a default. The heartbeat grace must leave room for
 * at least two heartbeats, so one late timer in a background tab does not end a session.
 */
function validateIncognito(p: Section): IncognitoConfig {
  const heartbeatSeconds = p.num('heartbeatSeconds', 30, POSITIVE_INT);
  const heartbeatGraceSeconds = p.num('heartbeatGraceSeconds', 180, POSITIVE_INT);
  if (heartbeatGraceSeconds < 2 * heartbeatSeconds) {
    p.fail('heartbeatGraceSeconds', 'must be at least twice incognito.heartbeatSeconds');
  }
  return {
    enabled: p.bool('enabled', true),
    idleMinutes: p.num('idleMinutes', 30, POSITIVE),
    maxBytes: p.num('maxBytes', DEFAULT_INCOGNITO_MAX_BYTES, POSITIVE_INT),
    maxSessions: p.num('maxSessions', 20, POSITIVE_INT),
    heartbeatSeconds,
    heartbeatGraceSeconds,
  };
}

/**
 * The highest projects.maxFileSizeMb, in MiB. Local rather than a runtime import from
 * shared-types (see ACCESS_ADMISSIONS); a spec pins that it equals
 * PROJECT_MAX_FILE_SIZE_MB_CEILING there.
 */
export const PROJECT_MAX_FILE_SIZE_MB_CEILING = 100;

/**
 * Default of projects.calculateTimeoutMs: 150 s, 30 s above the agent's own limit (120 s) and
 * well below Node's request timeout (300 s).
 */
export const DEFAULT_PROJECT_CALCULATE_TIMEOUT_MS = 150_000;

/**
 * Default of projects.maxUploadMemoryMb: 256 MiB, room for two uploads of the largest file
 * (PROJECT_MAX_FILE_SIZE_MB_CEILING) or ten of the default 25 MB at once.
 */
export const DEFAULT_PROJECT_MAX_UPLOAD_MEMORY_MB = 256;

/**
 * Default of projects.uploadTimeoutMs: 120 s, enough for the largest file
 * (PROJECT_MAX_FILE_SIZE_MB_CEILING) at about 7 Mbit/s, and well below Node's request timeout.
 */
export const DEFAULT_PROJECT_UPLOAD_TIMEOUT_MS = 120_000;

/** Default of projects.maxBytesPerUser: 1 GiB. */
export const DEFAULT_PROJECT_MAX_BYTES_PER_USER = 1024 * 1024 * 1024;

/**
 * projects.allowedExtensions as polder.example.yaml shipped it in 0.1.0-beta.1 and beta.2. First
 * setup copied that file, and updates keep it, so this exact list (same entries, same order)
 * counts as never edited and gets the current default. Any other list is the administrator's.
 */
const SHIPPED_PROJECT_EXTENSIONS_BETA_2: readonly string[] = [
  'pdf',
  'docx',
  'xlsx',
  'txt',
  'md',
  'html',
];

/** Set once the shipped-list notice is logged: loadConfig runs several times per boot. */
let shippedExtensionsNoticeLogged = false;
/** The same for the notice that projects.maxFileSizeMb was lowered to the ceiling. */
let fileSizeCeilingNoticeLogged = false;

/** The same for the notice that no agent asks for more hits than rerank keeps. */
let coverageNoteNoticeLogged = false;

/**
 * The All-sources coverage note (#418) needs rerank to leave out a document that was found. When
 * no agent asks for more hits than `rerank.topKAfterRerank` keeps, that never happens: say so once.
 */
function warnWhenCoverageNoteCannotAppear(
  agents: PolderConfig['agents'],
  topKAfterRerank: number,
): void {
  const topKs = Object.values(agents).flatMap((a) => (a ? [a.topK] : []));
  if (topKs.length === 0) return;
  const highest = Math.max(...topKs);
  if (highest > topKAfterRerank || coverageNoteNoticeLogged) return;
  coverageNoteNoticeLogged = true;
  logger.warn(
    `No agent asks for more hits (agents.*.topK, at most ${highest}) than rerank.topKAfterRerank ` +
      `keeps (${topKAfterRerank}): the All-sources coverage note cannot appear. Raise agents.*.topK.`,
  );
}

/**
 * projects.maxFileSizeMb: a positive number, lowered to PROJECT_MAX_FILE_SIZE_MB_CEILING with a
 * notice rather than refused, so an install whose file holds a larger value still starts.
 */
function projectMaxFileSizeMb(p: Section): number {
  const value = p.num('maxFileSizeMb', 25, POSITIVE);
  if (value <= PROJECT_MAX_FILE_SIZE_MB_CEILING) return value;
  if (!fileSizeCeilingNoticeLogged) {
    fileSizeCeilingNoticeLogged = true;
    logger.warn(
      `projects.maxFileSizeMb is above ${PROJECT_MAX_FILE_SIZE_MB_CEILING}: using ` +
        `${PROJECT_MAX_FILE_SIZE_MB_CEILING} MB, the most a file can have.`,
    );
  }
  return PROJECT_MAX_FILE_SIZE_MB_CEILING;
}

/** The `projects` section: every key has a default; an unknown file type stops the boot. */
function validateProjects(p: Section): ProjectsConfig {
  let extensions = p.strs('allowedExtensions', [...PROJECT_EXTENSIONS]);
  if (
    extensions.length === SHIPPED_PROJECT_EXTENSIONS_BETA_2.length &&
    extensions.every((ext, i) => ext === SHIPPED_PROJECT_EXTENSIONS_BETA_2[i])
  ) {
    extensions = [...PROJECT_EXTENSIONS];
    if (!shippedExtensionsNoticeLogged) {
      shippedExtensionsNoticeLogged = true;
      logger.log(
        'projects.allowedExtensions is the list an earlier release shipped: using the current ' +
          `default (${PROJECT_EXTENSIONS.join(', ')}). Reorder the list to keep it as written.`,
      );
    }
  }
  for (const ext of extensions) {
    if (!(PROJECT_EXTENSIONS as readonly string[]).includes(ext)) {
      p.fail(
        'allowedExtensions',
        `must only hold ${PROJECT_EXTENSIONS.join(', ')} (lowercase, without the dot), ` +
          `got ${JSON.stringify(ext)}`,
      );
    }
  }
  return {
    enabled: p.bool('enabled', true),
    maxFileSizeMb: projectMaxFileSizeMb(p),
    allowedExtensions: [...new Set(extensions)] as ProjectDocumentExtension[],
    maxDocumentsPerProject: p.num('maxDocumentsPerProject', 200, POSITIVE_INT),
    maxProjectsPerUser: p.num('maxProjectsPerUser', 50, POSITIVE_INT),
    maxBytesPerUser: p.num('maxBytesPerUser', DEFAULT_PROJECT_MAX_BYTES_PER_USER, POSITIVE_INT),
    timeoutMs: p.num('timeoutMs', 30_000, POSITIVE),
    topK: p.num('topK', 8, AGENT_TOP_K),
    maxSources: p.num('maxSources', 16, AGENT_TOP_K),
    scoreFloor: p.has('scoreFloor') ? p.num('scoreFloor', 0) : null,
    calculateTimeoutMs: p.num(
      'calculateTimeoutMs',
      DEFAULT_PROJECT_CALCULATE_TIMEOUT_MS,
      POSITIVE_INT,
    ),
    maxUploadMemoryMb: p.num('maxUploadMemoryMb', DEFAULT_PROJECT_MAX_UPLOAD_MEMORY_MB, POSITIVE),
    uploadTimeoutMs: p.num('uploadTimeoutMs', DEFAULT_PROJECT_UPLOAD_TIMEOUT_MS, POSITIVE_INT),
  };
}

/** The `assistant` section: a valid, NFC-normalized name and a known gender, else the defaults. */
export function validateAssistant(raw: unknown): AssistantConfig {
  const section = new Section('assistant', raw);
  let name = DEFAULT_ASSISTANT.name;
  if (section.has('name')) {
    try {
      name = normalizeAssistantName(section.raw['name']);
    } catch (err) {
      return section.fail('name', err instanceof Error ? err.message : String(err));
    }
  }
  const gender = section.has('gender') ? section.raw['gender'] : DEFAULT_ASSISTANT.gender;
  if (!isAssistantGender(gender)) {
    return section.fail(
      'gender',
      `must be one of ${ASSISTANT_GENDERS.join(', ')}, got ${JSON.stringify(gender)}`,
    );
  }
  return { name, gender };
}

/** The `branding` section: a valid product name, `#rrggbb` colors, `mascot`; else the defaults. */
export function validateBranding(raw: unknown): BrandingConfig {
  const section = new Section('branding', raw);
  let productName = DEFAULT_BRANDING.productName;
  if (section.has('productName')) {
    try {
      productName = normalizeProductName(section.raw['productName']);
    } catch (err) {
      return section.fail('productName', err instanceof Error ? err.message : String(err));
    }
  }
  const colors = section.sub('colors');
  const theme = (name: 'light' | 'dark'): BrandingConfig['colors']['light'] => {
    const t = colors.sub(name);
    const color = (key: 'accent' | 'secondary'): string => {
      if (!t.has(key)) return DEFAULT_BRANDING.colors[name][key];
      try {
        return normalizeHexColor(t.raw[key]);
      } catch (err) {
        return t.fail(key, err instanceof Error ? err.message : String(err));
      }
    };
    return { accent: color('accent'), secondary: color('secondary') };
  };
  return {
    productName,
    colors: { light: theme('light'), dark: theme('dark') },
    mascot: section.bool('mascot', DEFAULT_BRANDING.mascot),
  };
}

/** Picks the keys of `section` that `schema` names, recursively; the rest is not ours to read. */
function pick(section: unknown, schema: Branch): unknown {
  if (!isMapping(section)) return section;
  const out: Record<string, unknown> = {};
  for (const [key, spec] of Object.entries(schema)) {
    if (!(key in section)) continue;
    out[key] = typeof spec === 'string' ? section[key] : pick(section[key], spec);
  }
  return out;
}

/**
 * A `${VAR}` reference always resolves to a string. In a number, boolean or list key it is
 * parsed like an override variable, so `port: ${POLDER_PORT:-3000}` works; a literal quoted
 * "3000" in the file stays a type error.
 */
function coerceResolvedRefs(
  original: unknown,
  resolved: unknown,
  schema: Branch,
  path: string[],
): void {
  if (!isMapping(original) || !isMapping(resolved)) return;
  for (const [key, spec] of Object.entries(schema)) {
    const before = original[key];
    if (typeof spec !== 'string') {
      coerceResolvedRefs(before, resolved[key], spec, [...path, key]);
    } else if (spec !== 'string' && typeof before === 'string' && before.includes('${')) {
      resolved[key] = parseEnvValue([...path, key].join('.'), spec, String(resolved[key]));
    }
  }
}

const logger = new Logger('Config');

/** Notices already logged: loadConfig runs more than once per boot (main.ts, app.module.ts). */
const loggedNotices = new Set<string>();

/** Logs `message` at `level` once per process. */
function logOnce(level: 'warn' | 'error', message: string): void {
  const key = `${level}:${message}`;
  if (loggedNotices.has(key)) return;
  loggedNotices.add(key);
  logger[level](message);
}

function warnOnce(message: string): void {
  logOnce('warn', message);
}

const ONCE_LOG: ManifestLog = { warn: warnOnce, error: (m) => logOnce('error', m) };

/**
 * Finds, reads and validates the platform file. Errors name the file they came from.
 *
 * Without any file (no POLDER_CONFIG, polder.yaml or polder.example.yaml) the boot fails: the
 * API cannot pick an identity mode on the operator's behalf.
 *
 * It also discovers the agent manifests under the project root (agent-manifests.ts) and
 * enables agents from them. Discovery and agent notices go to `options.warn` when given, else
 * to the log, once per process.
 */
export function loadConfig(options: LookupOptions = {}): PolderConfig {
  const env = options.env ?? process.env;
  const cwd = options.cwd ?? process.cwd();
  const path = platformConfigPath({
    env,
    cwd,
    warn: options.warn ?? ((message) => logger.warn(message)),
  });
  const resolved = resolveProjectRoot({ env, cwd });
  const root = resolved.root;
  if (path === null) {
    throw new Error(
      `no platform config found: neither POLDER_CONFIG nor ${root}/polder.yaml or ` +
        `${root}/polder.example.yaml exists. Copy polder.example.yaml to polder.yaml, or set ` +
        'POLDER_CONFIG or POLDER_ROOT.',
    );
  }
  const file = readPlatformFile(path);
  try {
    const raw: Record<string, unknown> = {};
    for (const name of Object.keys(TOP_LEVEL_KEYS)) {
      if (file[name] !== undefined) raw[name] = resolveEnvRefs(file[name], env, name);
    }
    const fileAgents = isMapping(file['agents']) ? Object.keys(file['agents']) : [];
    const sections = {
      ...API_SECTIONS,
      agents: agentsSchema(new Set([...BUILTIN_AGENT_IDS, ...fileAgents])),
      ...SHARED_READS,
    };
    for (const [name, schema] of Object.entries(sections)) {
      if (file[name] === undefined) continue;
      // Shared sections: only the keys the API reads, so a reference elsewhere stays theirs.
      const section = name in SHARED_READS ? pick(file[name], schema) : file[name];
      raw[name] = resolveEnvRefs(section, env, name);
      coerceResolvedRefs(section, raw[name], schema, [name]);
    }
    const data = dataDir(env);
    // A caller that passes `warn` (a test, a tool) gets the agent notices there too.
    const log: ManifestLog = options.warn ? { warn: options.warn, error: options.warn } : ONCE_LOG;
    const discovery = discoverAgentManifests(root, { origin: resolved.origin, dataDir: data, log });
    // After discovery: a discovered agent gets its POLDER_AGENTS_<ID>_* variables too.
    applyEnvOverrides(
      raw,
      env,
      discovery.manifests.map((m) => m.id),
    );
    return validate(raw, runtimeMode(env), root, path, data, discovery, log.warn);
  } catch (err) {
    const reason = err instanceof Error ? err.message : String(err);
    throw new Error(`${path}: ${reason}`, { cause: err });
  }
}
