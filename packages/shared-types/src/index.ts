/**
 * Shared DTOs between the NestJS API gateway, the Angular web app, and the
 * Python services (fusion, document tools). Single source of truth for the
 * wire contract.
 *
 * User-facing texts the API produces itself (error messages, fixed answers)
 * are English and always come with a stable machine-readable code. The web
 * app shows its own translation for a known code and falls back to the
 * English text.
 */

/**
 * The agents that ship with Polder, in display order. The gateway lists them
 * first, then any other enabled agent by id (ADR 0025). Every other part of
 * the platform reads the enabled agents from the registry
 * (CapabilitiesResponse.agents, AccessStatusResponse.agents) instead of a
 * fixed list, so a new agent needs no change here.
 */
export const BUILTIN_AGENT_IDS = ['confluence', 'jira', 'filesystem'] as const;

/** One of BUILTIN_AGENT_IDS. */
export type BuiltinAgentId = (typeof BUILTIN_AGENT_IDS)[number];

/**
 * @deprecated Since ADR 0025 step 4b the agents come from the registry; use
 * BUILTIN_AGENT_IDS for the agents that ship with Polder, and
 * CapabilitiesResponse.agents for the enabled ones.
 */
export const AGENT_SOURCES = BUILTIN_AGENT_IDS;

/**
 * Agent ids are lowercase: a letter, then letters, digits, and hyphens. Same
 * rule as `AGENT_ID_PATTERN` in services/fusion.
 */
export const AGENT_ID_PATTERN = /^[a-z][a-z0-9-]*$/;

/**
 * The longest agent id, so a snippet id built from it (`<id>-<n>-<i>`) stays
 * well below MAX_SNIPPET_ID_LENGTH.
 */
export const AGENT_ID_MAX_LENGTH = 40;

/**
 * Ids no agent may take: the retrieval sources that are not agents
 * (RetrievalSource), their snippet id prefixes (`prj-1-4`, `inc-1-4`,
 * `cnv-1-4`), and the non-agent origins of an ErrorEvent. An agent with one
 * of these ids would be mistaken for them in snippets, stream phases, and
 * errors, so the gateway skips its manifest. `manifests` is a key the
 * gateway keeps for its own `agents` section, and `constructor` is the one
 * Object.prototype name the id pattern admits.
 */
export const RESERVED_SOURCE_IDS = [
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
] as const;

/**
 * True when `value` can be an agent id: it matches AGENT_ID_PATTERN, is at
 * most AGENT_ID_MAX_LENGTH characters, and is not reserved.
 */
export function isAgentId(value: unknown): value is AgentSource {
  return (
    typeof value === 'string' &&
    value.length <= AGENT_ID_MAX_LENGTH &&
    AGENT_ID_PATTERN.test(value) &&
    !(RESERVED_SOURCE_IDS as readonly string[]).includes(value)
  );
}

/**
 * An agent id (isAgentId): one of BUILTIN_AGENT_IDS or the id of any other
 * agent with a manifest. Which ids are valid depends on the installation, so
 * it is a string checked against the registry at runtime, not a fixed union.
 */
export type AgentSource = string;

/**
 * Where a snippet came from: an agent source, `project` for a user's own
 * project documents (see "Projects" below), `incognito` for the files of
 * the caller's incognito session (ADR 0020), or `conversation` for the files
 * added to the chat (thread) the question belongs to (#413; see "Files of a
 * chat" below). None of the last three is an agent (RESERVED_SOURCE_IDS):
 * none is something a role grants, so role forms, the access import/export
 * and EffectiveAccess keep using AgentSource.
 */
export type RetrievalSource = AgentSource | 'project' | 'incognito' | 'conversation';

/** A registry entry as the web app gets it: the id and the manifest's display name. */
export interface AgentInfo {
  /** The agent id (isAgentId). */
  id: AgentSource;
  /** The manifest's `display_name`. */
  displayName: string;
}

/**
 * Shape of a snippet id, and so of a `[id]` citation marker in an answer: an
 * id prefix in agent-id form, a hyphen, optional alphanumeric segments, and a
 * numeric tail (`confluence-1-0`, `filesystem-2-19`, `jira-3-0`). Any prefix matches, so
 * a new agent needs no change here. Same rule as `CITATION_ID` in
 * services/fusion (citations.py).
 */
export const SNIPPET_ID_PATTERN = /^[a-z][a-z0-9-]*-(?:[A-Za-z0-9]+-)*[0-9]+$/;

/** Longer bracketed tokens are never citations; keeps the shape check cheap. */
export const MAX_SNIPPET_ID_LENGTH = 200;

/** True when `token` (without brackets) has the shape of a snippet id. */
export function isSnippetId(token: string): boolean {
  return token.length <= MAX_SNIPPET_ID_LENGTH && SNIPPET_ID_PATTERN.test(token);
}

export interface Snippet {
  /**
   * Synthetic id assigned by the gateway, e.g. "confluence-1-0", "jira-3-0",
   * "filesystem-2-19", "prj-1-4", "inc-1-4", "cnv-1-4". Always matches SNIPPET_ID_PATTERN.
   */
  id: string;
  source: RetrievalSource;
  /**
   * For `project` and `conversation`: the document's display name
   * (ProjectDocument.name). For `incognito`: the upload's display name
   * (Upload.name).
   */
  title: string;
  /**
   * For `project`, `incognito` and `conversation`: '' (no link to the
   * original in beta.1; never a local path).
   */
  url: string;
  /** Relevance score as returned by the source agent (not normalized across sources). */
  score: number;
  /** The snippet/chunk text used as evidence in the fusion prompt. */
  text: string;
  /**
   * Source-specific extras: issue_key for jira, page_id+space_key for
   * confluence, projectId+documentId for project and for conversation (the
   * chat's own project), uploadId for incognito.
   */
  metadata: Record<string, string | number | null>;
  /**
   * Set when a guard of the gateway changed the link or path (ADR 0028), so that two documents can
   * look the same and the path leads nowhere. Equal for the snippets of one document within one
   * answer and one source; it means nothing outside that answer and says nothing about the text
   * that is gone.
   */
  documentKey?: string;
  /** Images that belong to this evidence chunk, served via the API media proxy. Absent for text-only snippets and for pre-existing persisted messages. */
  images?: SnippetImage[];
}

/**
 * An image belonging to a snippet's source location (e.g. a Confluence page
 * screenshot or a Jira attachment). The fusion LLM never sees these; they are
 * rendered deterministically by the web UI next to citations and sources.
 */
export interface SnippetImage {
  /** sha256 of the image bytes — the media id at the owning agent. */
  id: string;
  /** Proxy URL relative to the API origin: /api/media/{source}/{id}. */
  url: string;
  fileName?: string;
  /** Short description (OCR excerpt or, later, a local VLM caption). */
  caption?: string | null;
  mime?: string;
  width?: number | null;
  height?: number | null;
  /** Deep link to the image in its source system, e.g. the Confluence
   *  attachment preview (`…?preview=/{pageId}/{attachmentId}/{fileName}`).
   *  The UI prefers this over the owning snippet's url for its "open in
   *  source" link. */
  sourceUrl?: string;
}

/**
 * Widths a media thumbnail may be requested at, via `?w=` on the media proxy.
 *
 * An allow-list, not a free parameter: the width reaches the agent's store,
 * which renders and caches a file per width, so an open range would let one
 * crawler fill the disk. Keep in sync with VARIANT_WIDTHS in
 * `polder_sdk.mediastore` (packages/sdk) — the agent silently serves the
 * original for anything it does not recognize, so a mismatch here shows up as
 * thumbnails that are quietly full-size rather than as an error.
 */
export const MEDIA_VARIANT_WIDTHS = [256, 512] as const;

export type MediaVariantWidth = (typeof MEDIA_VARIANT_WIDTHS)[number];

/**
 * How the gateway answers an AskRequest:
 *   - `answer` (the default when `mode` is omitted): retrieval, rerank and
 *     fusion, as always;
 *   - `calculate` (#319, ADR 0023): a calculation over every document of the
 *     project `projectId` (average, sum, min, max, change). The filesystem
 *     agent reads the values and computes the figures in code; the answer is
 *     Markdown with the figures, a table of the value per document with a
 *     citation per row, and which documents were not used. Needs `projectId`:
 *     without one the gateway answers 400 `calculation_requires_project`, while
 *     the agent does not calculate 409 `calculation_unavailable`, and while
 *     another calculation runs 429 `calculation_busy`, all before any SSE
 *     header. Only POST /api/chat/stream takes it; POST /api/ask answers 400
 *     `invalid_request` (`field` `mode`), never an ordinary answer.
 */
export const ASK_MODES = ['answer', 'calculate'] as const;
export type AskMode = (typeof ASK_MODES)[number];

/** True when `value` is an AskMode. */
export function isAskMode(value: unknown): value is AskMode {
  return typeof value === 'string' && (ASK_MODES as readonly string[]).includes(value);
}

/**
 * A source the user picked for one question with `@` in the chat box (#480):
 * an agent, or `conversation` for the files of the chat. `conversation` is no
 * agent (RESERVED_SOURCE_IDS), so the two never collide.
 */
export type SourcePick = AgentSource | 'conversation';

export interface AskRequest {
  question: string;
  /** Per-agent top-K override; defaults from the configuration when omitted. */
  topK?: number;
  /** Which agents to query; defaults to all when omitted. */
  sources?: AgentSource[];
  /** When set, persist messages on this thread and feed prior turns as threadSummary to fusion. Omit to auto-create a thread. */
  threadId?: string;
  /**
   * Answer from this project only (a Project.id of the caller, UUIDv4): the
   * gateway searches that project's documents and queries no agent.
   * Mutually exclusive with `sources`: sending both is a 400
   * `project_sources_conflict`. An unknown project, or one of another user,
   * is a 404 `project_not_found`. Both are answered before any SSE header.
   */
  projectId?: string;
  /** See AskMode; `answer` when omitted. `calculate` needs `projectId`. */
  mode?: AskMode;
  /**
   * The language of the page that asks (#319). Only a calculation (`mode`
   * `calculate`) uses it, for its fixed texts and its number notation (`0,214`
   * in `nl`), and only while no answer language is saved (Administration →
   * Settings, or the setup wizard): a saved one wins, and without either the
   * platform `language` of polder.yaml applies. A fixed answer of `mode`
   * `answer` is shown in the page language by its `answerCode` already. One of
   * APP_LANGUAGES, else a 400 `invalid_request` (`field` `language`). An older
   * gateway ignores it.
   */
  language?: AppLanguage;
  /**
   * The sources the user picked for this question (#480). The gateway checks
   * every pick again and searches exactly these: it refuses a pick, and never
   * widens the search to the other sources. Before any SSE header:
   *   - an unknown pick, or `picks` together with `sources`: 400
   *     `invalid_request` (`field` `picks`);
   *   - an agent the user's role does not grant: 403 `source_not_granted`
   *     (AccessDeniedBody);
   *   - together with `projectId`: 400 `project_sources_conflict`;
   *   - `conversation` in a chat without files: 409 `source_pick_unavailable`.
   * `conversation` is for POST /api/chat/stream and an incognito session
   * only; POST /api/ask answers 400 `invalid_request`. The question itself
   * never holds the typed prefix. Omitted: every source, as before.
   */
  picks?: SourcePick[];
}

/**
 * The options a question was asked with, stored with the user message
 * (ThreadMessage.ask, #458), so that a retry after a reload asks the same
 * thing. Only what differs from an ordinary question is present.
 */
export interface StoredAsk {
  /** `calculate`; absent for an ordinary question (AskMode `answer`). */
  mode?: AskMode;
  /** AskRequest.projectId. The project may be gone by now: asking again is then a 404 `project_not_found`. */
  projectId?: string;
  /** AskRequest.picks. */
  picks?: SourcePick[];
}

export interface Citation {
  /** Refers to a Snippet.id from the same response. */
  snippetId: string;
  /** Character offsets in the answer where this citation appears. */
  positions: number[];
}

export interface AskMeta {
  requestId: string;
  durationMs: number;
  /**
   * Per-source wall-clock; null means the source was skipped or failed. With
   * a projectId, the only key is `project`, plus `conversation` when the
   * chat has files (#413; POST /api/chat/stream only).
   */
  agentLatencies: Partial<Record<RetrievalSource, number | null>>;
  fusionLatencyMs: number;
  /** Sources that returned an error (with reason). */
  agentErrors?: Partial<Record<RetrievalSource, string>>;
}

/**
 * Codes of the fixed answers the gateway writes itself instead of a model
 * answer. The code is the stable signal: the web app shows its own text for a
 * known code. `answer` (or the streamed tokens) holds the gateway's text in the
 * platform-wide `language` of polder.yaml (`en` by default), which is also what
 * the thread stores.
 *   - `no_results`: no agent returned a usable snippet.
 *   - `identity`: the question asked who the assistant is ("what is your
 *     name?"); the gateway answers with the configured `assistant.name`
 *     without retrieval, so the answer has no citations and no snippets.
 */
export const ANSWER_CODES = ['no_results', 'identity'] as const;
export type AnswerCode = (typeof ANSWER_CODES)[number];

/**
 * A period or file type one agent read from the question and searched with
 * (#479): the agent's AgentQuestionFilter, checked by the gateway
 * (isAgentQuestionFilter), with the agent it came from. At least one of the
 * dates and file types is set.
 */
export interface QuestionFilter {
  source: AgentSource;
  /**
   * False when nothing matched the filter: the agent then searched everything,
   * and its snippets are unfiltered.
   */
  applied: boolean;
  /** `YYYY-MM-DD`, the first day (inclusive); null for an open start. */
  dateFrom: string | null;
  /** `YYYY-MM-DD`, the last day (inclusive); null for an open end. */
  dateTo: string | null;
  /** Extensions, lowercase without the dot; empty for every type. */
  fileTypes: string[];
}

export interface AskResponse {
  answer: string;
  /** Set when `answer` is a fixed gateway answer rather than a model answer. */
  answerCode?: AnswerCode;
  citations: Citation[];
  snippets: Snippet[];
  meta: AskMeta;
  /**
   * True when the answer is a model answer that ended up without a single
   * valid citation (fusion's `uncited`): the web app warns that it could not
   * be linked to a source. Absent (or false) for cited answers, for an answer
   * that only says the sources do not hold what was asked, and for fixed
   * gateway answers (`answerCode`).
   */
  uncited?: boolean;
  /**
   * True when the model answered only that the sources do not hold what was
   * asked (see FusionResponse.declined). Absent otherwise.
   */
  declined?: boolean;
  /**
   * The question filters the agents searched with, at most one per agent, in
   * no particular order; also on a `no_results` answer. Absent when no agent
   * read one, and from a gateway that predates it.
   */
  questionFilters?: QuestionFilter[];
  /**
   * The sources whose hits this answer lacks (#537): they did not answer in
   * time, or failed. Agents, and `conversation` or `incognito` for the files
   * of the chat. A count or a total may then be too low. The answer text
   * ends with a note that names them, also a `no_results` one, for which the
   * web app shows its own text and so its own line. An agent that never ran
   * since the gateway started is left out, unless the user picked it.
   * Absent when none is missing, and from a gateway that predates it.
   */
  missingSources?: AgentSource[];
}

/** Capabilities surface — read by the web app on bootstrap. */
export interface CapabilitiesResponse {
  /**
   * Effective access of THIS user.
   * Absent when config access.enabled is false: the web app then keeps its
   * pre-RBAC behavior. Because the response is per user, the API sends it
   * with `Cache-Control: no-store`.
   */
  access?: EffectiveAccess;
  /**
   * The assistant's name (`assistant.name` in polder.yaml, default "Berta"),
   * for UI texts that refer to the assistant. Optional: a gateway that
   * predates it omits it.
   */
  assistantName?: string;
  /**
   * True only in single-user mode (sign-in off) when this browser holds a
   * valid `polder_admin` cookie, set by opening the admin claim URL the
   * gateway logs at startup. Absent otherwise; with sign-in on, the admin
   * flag of GET /api/auth/me applies. A UX hint: the gateway's RoleGuard
   * decides.
   */
  admin?: boolean;
  /**
   * Projects (user-uploaded document collections) for THIS user. Absent when
   * `projects.enabled` is false in polder.yaml, or from a gateway that
   * predates projects. `available` is false while the user lacks the
   * `documents` feature or the filesystem agent cannot serve projects; the web
   * app then hides the project picker. A UX hint: the gateway's guards decide.
   */
  projects?: ProjectsCapability;
  /**
   * Uploads from the chat input outside a chosen project (ADR 0020) for THIS
   * user. Sent only together with `projects`, whose `maxFileSizeMb` and
   * `allowedExtensions` apply to every upload target; absent from a gateway
   * that predates them. A UX hint: the gateway's guards decide.
   */
  uploads?: UploadsCapability;
  /**
   * Incognito sessions (ADR 0020) for THIS user. Sent only together with
   * `projects`, whose upload limits apply to a session's files too. Absent
   * when `incognito.enabled` is false in polder.yaml, or from a gateway that
   * predates them; the web app then offers no incognito chat.
   */
  incognito?: IncognitoCapability;
  /**
   * The enabled agents (ADR 0025), in registry order: the built-in agents in
   * BUILTIN_AGENT_IDS order, then the others by id. The web app orders and
   * names sources by it: its own text for a built-in id, else `displayName`.
   * Every enabled agent, whatever this user's role grants (EffectiveAccess
   * says that). Absent from a gateway that predates it.
   */
  agents?: AgentInfo[];
  /**
   * Present only while users may rate answers (#299, off by default): the web
   * app then shows the controls. Absent otherwise, and from a gateway that
   * predates it.
   */
  feedback?: { enabled: true };
}

/**
 * A topic the example questions on the start screen can be about: what an agent says one of its
 * shards holds (AgentTopic), checked by the gateway and without the document count.
 */
export interface SuggestionTopic {
  source: AgentSource;
  name: string;
  names?: Partial<Record<AppLanguage, string>>;
  /** `YYYY-MM-DD`; present only when a question about a period makes sense for this source. */
  latest?: string;
}

/**
 * Answer of GET /api/suggestions, per user: topics of the sources this user may search, the
 * sources taking turns, at most SUGGESTION_TOPICS_MAX. Empty when nothing is known, which the web
 * app shows as no example questions: it never makes one up.
 */
export interface SuggestionsResponse {
  topics: SuggestionTopic[];
}

/** Most topics in a SuggestionsResponse. */
export const SUGGESTION_TOPICS_MAX = 12;

/** CapabilitiesResponse.projects: whether projects can be used, and the upload limits. */
export interface ProjectsCapability {
  available: boolean;
  /**
   * The largest upload in MiB: the runtime setting `projects.maxFileSizeMb`
   * (AppSettings.projects), else polder.yaml, else
   * PROJECT_DEFAULT_MAX_FILE_SIZE_MB; at most PROJECT_MAX_FILE_SIZE_MB_CEILING.
   */
  maxFileSizeMb: number;
  /**
   * `projects.allowedExtensions` in polder.yaml: lowercase, without the dot,
   * a subset of PROJECT_DOCUMENT_EXTENSIONS (default all of them).
   */
  allowedExtensions: ProjectDocumentExtension[];
  /**
   * True when a project question can be a calculation (AskMode `calculate`):
   * `available` is true and the filesystem agent reports `calculate: true` in
   * its `GET /projects/status` (`projects.calculation.enabled` on, a local
   * model configured). Absent otherwise, and from a gateway that predates
   * calculations; the web app then does not offer "Calculate", and the
   * gateway refuses the mode with 409 `calculation_unavailable`.
   */
  calculate?: boolean;
}

/**
 * Where a file from the chat input goes when the user chose no project
 * (ADR 0020):
 *   - `documents-folder`: the shared documents folder, so everyone can ask
 *     about it, through POST /api/uploads; only for an administrator
 *     (single-user admin or OIDC admin) while the filesystem agent can write
 *     to its first root; the folder's path is in IndexStatus.uploadsFolder;
 *   - `personal`: the caller's personal inbox project (Project.inbox), found
 *     or created with POST /api/projects/inbox; only the caller can ask about
 *     it; for other users while projects are available;
 *   - null: neither, e.g. an administrator whose documents folder is read-only.
 */
export type UploadAutoTarget = 'documents-folder' | 'personal' | null;

/**
 * CapabilitiesResponse.uploads. Size and type limits are those of
 * CapabilitiesResponse.projects, which is always present next to it.
 */
export interface UploadsCapability {
  autoTarget: UploadAutoTarget;
}

/** CapabilitiesResponse.incognito: whether incognito sessions can be used, and their limits. */
export interface IncognitoCapability {
  /**
   * False while the user lacks the access an incognito session needs or the
   * filesystem agent cannot hold one; the web app then hides the toggle.
   */
  available: boolean;
  /** `incognito.idleMinutes` in polder.yaml: a session without a question or upload for this long ends. */
  idleMinutes: number;
  /** `incognito.maxBytes` in polder.yaml: the most bytes of files one session holds. */
  maxBytes: number;
}

export interface HealthResponse {
  status: 'ok' | 'degraded' | 'error';
  service: string;
  version: string;
}

/* ------------------------------------------------------------------ */
/* Threads, identity, persistence                                      */
/* ------------------------------------------------------------------ */

export interface Thread {
  id: string;
  title: string;
  /** Epoch millis. */
  createdAt: number;
  updatedAt: number;
  messageCount: number;
}

export interface ThreadMessage {
  id: string;
  threadId: string;
  /**
   * `error`: the answer to the question before it failed before its first
   * token (#389); `content` is the StreamErrorCode of the stream's `error`
   * event (`fusion_unavailable`, `stream_failed`, ...), never upstream text.
   * A question with neither an answer nor this row was stopped, is still
   * being answered, or predates the row: it is no failure.
   */
  role: 'user' | 'assistant' | 'error';
  content: string;
  createdAt: number;
  citations?: Citation[];
  snippets?: Snippet[];
  /**
   * True when generation stopped before the model finished (fusion timeout,
   * stalled model, client disconnect): `content` is a partial answer. Absent
   * for complete answers and for messages persisted before the flag existed.
   */
  interrupted?: boolean;
  /**
   * True when `content` is a model answer without a single valid citation
   * (see AskResponse.uncited). Absent otherwise and for messages persisted
   * before the flag existed.
   */
  uncited?: boolean;
  /**
   * On a `user` message: the options of the question (#458). Absent for an
   * ordinary question and for messages persisted before it existed.
   */
  ask?: StoredAsk;
  /**
   * On an `assistant` message: AskResponse.questionFilters of the answer.
   * Absent when there were none and for messages persisted before it existed.
   */
  questionFilters?: QuestionFilter[];
  /**
   * On an `assistant` message: the caller's own rating (#299). Absent without
   * one. While feedback is off, only a shared rating is present, without its
   * preview, so that the user can take it back.
   */
  feedback?: MessageFeedback;
}

export interface ListThreadsResponse {
  threads: Thread[];
}

export interface ThreadDetailResponse {
  thread: Thread;
  messages: ThreadMessage[];
}

export interface CreateThreadRequest {
  title?: string;
}

export interface CreateThreadResponse {
  thread: Thread;
}

export interface RenameThreadRequest {
  title: string;
}

/**
 * DELETE /api/threads/:id answers 204. When the chat has files (#413, see
 * "Files of a chat"), the gateway deletes them at the filesystem agent first.
 * If the agent cannot be reached, the route answers 503
 * `project_agent_unavailable` and nothing is deleted: not the files, not the
 * chat. The caller may try again. While projects are turned off the chat is
 * deleted anyway, and the gateway removes its files later.
 */

/** Identity surface — read by the web app on bootstrap to learn the current user id. The API may issue a fresh UUID when none is present. */
export interface WhoAmIResponse {
  userId: string;
  /** True when the API just minted a new identity for this client. */
  newIdentity: boolean;
}

/**
 * OIDC login through the API (backend for frontend). A failed
 * GET /api/auth/callback sends the browser back
 * to `/?auth_error=<code>`; the web app maps the code to a fixed text and
 * never renders the query value itself.
 */
export const AUTH_CALLBACK_ERRORS = ['forbidden', 'failed', 'cancelled'] as const;
export type AuthCallbackError = (typeof AUTH_CALLBACK_ERRORS)[number];

/**
 * Codes on the 401 of the auth guards: sign in (again).
 *   - `session_missing`: no session cookie;
 *   - `session_invalid`: the session cookie is invalid or expired;
 *   - `session_outdated`: the session predates a policy change (roles and
 *     permissions switched on, or access.sessionsNotBefore); with autoLogin
 *     the web app may sign in again by itself.
 */
export const SESSION_ERROR_CODES = [
  'session_missing',
  'session_invalid',
  'session_outdated',
] as const;
export type SessionErrorCode = (typeof SESSION_ERROR_CODES)[number];

/**
 * Codes on the 403 of the auth guards: signed in, but no access.
 *   - `group_required`: not a member of a group this route requires;
 *   - `admin_not_configured`: an admin-only route while no admin group is
 *     configured;
 *   - `admin_required`: an admin-only route in single-user mode (sign-in
 *     off) without a valid admin cookie (claimed through the admin token);
 *   - `untrusted_request`: a request with a Host header the gateway does not
 *     serve (DNS rebinding), on any route, or a write (any method but GET and
 *     HEAD) from an Origin it does not trust (cross-site form or fetch). The
 *     settings routes and the admin sign-in check the Origin of reads too.
 */
export const AUTH_FORBIDDEN_CODES = [
  'group_required',
  'admin_not_configured',
  'admin_required',
  'untrusted_request',
] as const;
export type AuthForbiddenCode = (typeof AUTH_FORBIDDEN_CODES)[number];

/** Every code an auth guard puts on its 401 or 403. */
export const AUTH_ERROR_CODES = [...SESSION_ERROR_CODES, ...AUTH_FORBIDDEN_CODES] as const;
export type AuthErrorCode = (typeof AUTH_ERROR_CODES)[number];

/**
 * JSON body of an auth guard's 401 or 403: Nest's error shape plus `code`.
 * The English `message` is for logs and API clients; the web app shows its
 * own text for `code`.
 */
export interface AuthErrorBody {
  statusCode: 401 | 403;
  error: 'Unauthorized' | 'Forbidden';
  message: string;
  code: AuthErrorCode;
}

/** Body of the 401 from GET /api/auth/me: Nest's error shape plus the auto-login switch. */
export interface AuthMeUnauthorizedBody {
  statusCode: number;
  message: string | string[];
  error?: string;
  /** Set by the auth guards; see SESSION_ERROR_CODES. */
  code?: SessionErrorCode;
  /** The identity provider's `autoLogin` setting: may the web app start the SSO login by itself? */
  autoLogin: boolean;
}

/** Code of the rate limiter's 429. */
export const RATE_LIMITED_CODE = 'rate_limited';

/** JSON body of a 429 from the per-user rate limiter; the response also carries `Retry-After`. */
export interface RateLimitedBody {
  statusCode: 429;
  error: 'Too Many Requests';
  message: string;
  code: typeof RATE_LIMITED_CODE;
}

/** Streaming `done` payloads also carry threadId so the web app can file the persisted message under the right thread. */
export interface DonePayloadWithThread {
  threadId: string;
  messageId: string;
}

/**
 * Wire contract between the API gateway and the fusion service
 * (services/fusion, `POST /synthesize` and `POST /synthesize/stream`).
 */
export interface FusionRequest {
  question: string;
  snippets: Snippet[];
  /** Optional consolidated context from previous thread turns. */
  threadSummary?: string;
  /**
   * The assistant persona the prompt introduces. Optional: without it fusion
   * uses its own configured `assistant.name`.
   */
  persona?: FusionPersona;
  /**
   * The language an admin saved in the runtime settings (ADR 0011). Fusion
   * uses its catalog for the prompt, the abstain answer and the uncited
   * check. Optional: absent, fusion uses its configured language. The
   * gateway sends it only while a language is saved, so it wins over
   * `fusion.language`. Any other value is a 422.
   */
  language?: AppLanguage;
  /**
   * True for a question about a project's documents as a whole ("list all
   * documents with one sentence each", #455): fusion then asks the model even
   * when the best rerank score is below `fusion.minRerankScore`, because such a
   * question scores low against every chunk. The gateway sends it only for a
   * project question it recognizes as one, never for All sources, a
   * conversation or incognito. Optional: absent or false, the gate applies.
   * Anything but a boolean is a 422.
   */
  inventory?: boolean;
  /**
   * How long the caller waits for the answer, in whole milliseconds (1 or
   * more, else a 422), counted from when fusion reads the request (#300).
   * Fusion then stops waiting for the model or cancels it. Optional: absent,
   * or longer than `fusion.requestDeadlineS`, that limit applies.
   */
  timeoutMs?: number;
}

/**
 * The assistant persona sent to fusion. Only the name: the configured gender
 * never reaches a prompt. Both the gateway and fusion validate the name
 * (NFC, 1 to 24 characters, letters and digits plus space . ' -).
 */
export interface FusionPersona {
  name: string;
}

export interface FusionResponse {
  answer: string;
  citations: Citation[];
  /** Snippet ids referenced by the model that did NOT match any provided snippet; the fusion service strips them from `answer`. */
  invalidCitations?: string[];
  /**
   * True when `answer` is not empty, is not a decline (see `declined`), and
   * kept no valid citation after fusion's repairs. Optional: a fusion service
   * that predates the flag omits it, which reads as false.
   */
  uncited?: boolean;
  /**
   * True when the whole `answer` says only that the sources do not hold what
   * was asked: the abstain answer, or a decline in the model's own words
   * (#519). Fusion decides; the gateway then adds no note about the documents
   * the answer used. Absent from a fusion service that predates the field,
   * which reads as false.
   */
  declined?: boolean;
  /**
   * Ids of the snippets fusion left out of the prompt (#381): the last ones
   * of `snippets` (the lowest-ranked), when its context budget could not give
   * each snippet `fusion.minTokenBudgetPerSource` tokens. The model never read
   * them, so the answer cites none of them and the gateway counts the
   * documents the answer used without them. Absent or null when every snippet
   * was read, and from a fusion service that predates the field.
   */
  droppedSnippetIds?: string[] | null;
  /**
   * Why the model stopped (#447): see FusionFinishReason. Absent or null when
   * the inference server reported no reason, on the relevance-gate answer,
   * and from a fusion service that predates the field.
   */
  finishReason?: FusionFinishReason | null;
}

/**
 * Why the fusion model stopped (#447), as the inference server reports it:
 *   - `length`: the answer reached fusion's `maxTokens` (or the end of the
 *     context) and is cut off; the gateway adds a note under it;
 *   - `stop`: the answer ended by itself or at a stop string.
 * Mirrors `FinishReason` in services/fusion (llm.py).
 */
export type FusionFinishReason = 'stop' | 'length';

/* ------------------------------------------------------------------ */
/* Streaming SSE event contract for /api/chat/stream                   */
/* ------------------------------------------------------------------ */

/** The steps of one retrieval source in the stream. */
export const AGENT_PHASE_STEPS = ['fetching', 'done', 'skipped'] as const;
export type AgentPhaseStep = (typeof AGENT_PHASE_STEPS)[number];

/**
 * The phase of one retrieval source: `agent.<source>.<step>`, with an agent
 * id from the registry (ADR 0025) or `project`, `incognito`, `conversation`.
 */
export type AgentStreamPhase = `agent.${string}.${AgentPhaseStep}`;

/**
 * Stable phase identifiers emitted by the gateway during a streaming
 * /api/chat/stream call. `agent.<source>.*` follows the RetrievalSource: with
 * a projectId the gateway emits `agent.project.*` instead of the agent phases.
 * On POST /api/incognito/sessions/:sid/chat/stream (ADR 0020) it emits
 * `agent.incognito.*` for the session's files next to the agent phases.
 * When the request's thread has files (#413, see "Files of a chat"), it
 * emits `agent.conversation.*` for the chat's files next to the other
 * retrieval phases.
 *
 * A calculation (AskRequest.mode `calculate`, ADR 0023) emits only the
 * `calculation.*` phases: `calculation.start` once, `calculation.reading`
 * per document read with meta `{done, total}` (numbers), and
 * `calculation.explaining` once every document is read.
 *
 * The agent phases follow the registry, not a fixed list: an enabled agent
 * `wiki` streams `agent.wiki.fetching` and so on (AgentStreamPhase). The web
 * app names a source it has no text for by its CapabilitiesResponse.agents
 * display name.
 */
export type StreamPhase =
  | 'gateway.start'
  | AgentStreamPhase
  | 'agent.project.fetching'
  | 'agent.project.done'
  | 'agent.project.skipped'
  | 'agent.incognito.fetching'
  | 'agent.incognito.done'
  | 'agent.incognito.skipped'
  | 'agent.conversation.fetching'
  | 'agent.conversation.done'
  | 'agent.conversation.skipped'
  | 'fusion.start'
  | 'fusion.streaming'
  | 'calculation.start'
  | 'calculation.reading'
  | 'calculation.explaining';

export interface PhaseEvent {
  type: 'phase';
  phase: StreamPhase;
  /**
   * Free-form metadata: snippet counts, latency, error reason for `*.skipped`;
   * `done` and `total` (documents read so far, of how many) for
   * `calculation.reading`.
   */
  meta?: Record<string, string | number>;
}

/** Incremental token from the fusion model. The consumer concatenates these into the final answer. */
export interface TokenEvent {
  type: 'token';
  text: string;
}

/** Terminal event with the validated citations, snippets, and full meta. The accumulated tokens form the answer. */
export interface DoneEvent {
  type: 'done';
  citations: Citation[];
  snippets: Snippet[];
  meta: AskMeta;
  invalidCitations?: string[];
  /** Set when the accumulated tokens are a fixed gateway answer (see AnswerCode). */
  answerCode?: AnswerCode;
  /**
   * Identifiers of the persisted thread and assistant message. Absent for
   * calls without a thread, and always absent in an incognito session
   * (ADR 0020), which persists nothing.
   */
  thread?: DonePayloadWithThread;
  /**
   * True when the fusion stream failed after tokens had already arrived. The
   * accumulated tokens are a partial answer, persisted as such; `citations`
   * is empty because fusion only computes them on a finished answer. The web
   * app keeps the partial text and marks it incomplete instead of replacing it
   * with an error. Absent on normal completion.
   */
  interrupted?: boolean;
  /**
   * True when the answer is a model answer that ended up without a single
   * valid citation (fusion's `uncited`): the web app warns that it could not
   * be linked to a source. Absent (or false) for cited answers, for an answer
   * that only says the sources do not hold what was asked, and for fixed
   * gateway answers (`answerCode`).
   */
  uncited?: boolean;
  /**
   * The figures of a calculation (AskRequest.mode `calculate`), next to the
   * Markdown answer the tokens carry. Not stored with the thread in v1: a
   * reloaded thread has the Markdown answer only.
   */
  calculation?: CalculationSummary;
  /**
   * The question filters the agents searched with, at most one per agent, in
   * no particular order; also on a `no_results` answer. Absent when no agent
   * read one, and from a gateway that predates it.
   */
  questionFilters?: QuestionFilter[];
  /**
   * The sources whose hits this answer lacks (#537): they did not answer in
   * time, or failed. Agents, and `conversation` or `incognito` for the files
   * of the chat. A count or a total may then be too low. The answer text
   * ends with a note that names them, also a `no_results` one, for which the
   * web app shows its own text and so its own line. An agent that never ran
   * since the gateway started is left out, unless the user picked it.
   * Absent when none is missing, and from a gateway that predates it.
   */
  missingSources?: AgentSource[];
}

/* ------------------------------------------------------------------ */
/* Calculations over a project's documents (#319, ADR 0023)            */
/* ------------------------------------------------------------------ */

/**
 * What a calculation computes. `change` goes from the first to the last
 * document with a value, in the order of the period (a period word with a
 * number, or a date) in the documents' display names; when that order is not
 * unambiguous it is left out (`change_order_unclear`).
 */
export const CALCULATION_OPERATIONS = ['average', 'sum', 'min', 'max', 'change'] as const;
export type CalculationOperation = (typeof CALCULATION_OPERATIONS)[number];

/** True when `value` is a CalculationOperation. */
export function isCalculationOperation(value: unknown): value is CalculationOperation {
  return typeof value === 'string' && (CALCULATION_OPERATIONS as readonly string[]).includes(value);
}

/**
 * What became of one document:
 *   - `used`: exactly one value was found and counted;
 *   - `not_found`: no row or line names the item with a value for the measure;
 *   - `ambiguous`: more than one candidate value (two rows, two columns, two
 *     numbers), so none was counted;
 *   - `ambiguous_number`: the value reads as two numbers (`1.234`) and the
 *     document's notation does not tell which;
 *   - `currency_unknown`, `unit_unknown`: the value names no currency (unit)
 *     where the other documents name one, so it is not counted;
 *   - `scaled`: the value is given in thousands or millions ("x 1.000",
 *     "kEUR", "mln", a scaled number format), so it is not added to plain
 *     figures;
 *   - `unsupported_type`: this file type is not read for calculations yet;
 *   - `unreadable`: the document failed, has no text, could not be opened, or
 *     the item's row holds a formula without a saved result;
 *   - `truncated`: the document is larger than one calculation reads (text or
 *     sheet size), so a value in the part not read could be missed;
 *   - `not_ready`: the document is still being read or indexed;
 *   - `not_selected`: the question asks for some periods (#353) and the
 *     document's name puts it outside them; it was not read;
 *   - `period_unknown`: the question asks for some periods and the document's
 *     name does not tell whether it is in them (no period or date in the name,
 *     a period that only partly overlaps, or no order of periods for "the
 *     first six"); it was not read, so the result may be incomplete.
 */
export const CALCULATION_ROW_STATUSES = [
  'used',
  'not_found',
  'ambiguous',
  'ambiguous_number',
  'currency_unknown',
  'unit_unknown',
  'scaled',
  'unsupported_type',
  'unreadable',
  'truncated',
  'not_ready',
  'not_selected',
  'period_unknown',
] as const;
export type CalculationRowStatus = (typeof CALCULATION_ROW_STATUSES)[number];

/** True when `value` is a CalculationRowStatus. */
export function isCalculationRowStatus(value: unknown): value is CalculationRowStatus {
  return (
    typeof value === 'string' && (CALCULATION_ROW_STATUSES as readonly string[]).includes(value)
  );
}

/**
 * Why `change` was left out of a calculation (CalculationSummary.notes):
 *   - `change_order_unclear`: the documents' names do not put them in one
 *     order of periods or dates;
 *   - `change_needs_two_values`: fewer than two documents gave a value.
 */
export const CALCULATION_NOTES = ['change_order_unclear', 'change_needs_two_values'] as const;
export type CalculationNote = (typeof CALCULATION_NOTES)[number];

/** True when `value` is a CalculationNote. */
export function isCalculationNote(value: unknown): value is CalculationNote {
  return typeof value === 'string' && (CALCULATION_NOTES as readonly string[]).includes(value);
}

/**
 * What a calculation's unit stands for (CalculationSummary.unitKind):
 *   - `per`: the values are given per that unit, such as a price per kg
 *     ("2.40 per kg");
 *   - `quantity`: the values are an amount of that unit, such as a weight in
 *     kg ("2.40 kg").
 */
export const CALCULATION_UNIT_KINDS = ['per', 'quantity'] as const;
export type CalculationUnitKind = (typeof CALCULATION_UNIT_KINDS)[number];

/** True when `value` is a CalculationUnitKind. */
export function isCalculationUnitKind(value: unknown): value is CalculationUnitKind {
  return typeof value === 'string' && (CALCULATION_UNIT_KINDS as readonly string[]).includes(value);
}

/**
 * Why a calculation gave no result:
 *   - `request_unclear`: the question did not say clearly what to calculate;
 *   - `mixed_currency`, `mixed_unit`: the values are in different currencies
 *     or units, which are never mixed;
 *   - `no_values`: no document had a value for the item;
 *   - `measure_missing`: the question named no measure ("the average of X"),
 *     and documents hold more than one value for the item (a price per kg and
 *     a price per ton), so none could be chosen; the answer asks to name it;
 *   - `period_unsupported`: the question may limit the calculation to some
 *     periods, and it could not be told which ("since the 2nd list", "the
 *     summer", "the first six periods" of four); a question that counts
 *     every document, "over the four periods" of four, is not such a limit;
 *   - `period_no_match`: the question selects some periods (#353) and no
 *     document's name puts it in them;
 *   - `too_many_documents`: the project holds more documents than one
 *     calculation reads (the agent's limit);
 *   - `change_order_unclear`, `change_needs_two_values`: only `change` was
 *     asked, and it could not be computed (see CALCULATION_NOTES).
 */
export const CALCULATION_REFUSALS = [
  'request_unclear',
  'mixed_currency',
  'mixed_unit',
  'no_values',
  'measure_missing',
  'period_unsupported',
  'period_no_match',
  'too_many_documents',
  'change_order_unclear',
  'change_needs_two_values',
] as const;
export type CalculationRefusal = (typeof CALCULATION_REFUSALS)[number];

/** True when `value` is a CalculationRefusal. */
export function isCalculationRefusal(value: unknown): value is CalculationRefusal {
  return typeof value === 'string' && (CALCULATION_REFUSALS as readonly string[]).includes(value);
}

/** One computed figure. */
export interface CalculationResult {
  operation: CalculationOperation;
  /** The exact decimal, as a string ("0.214"): never rounded by a float. */
  value: string;
  /** The value rounded for display, in the answer's notation ("0,214"), without currency. */
  display: string;
  /** For `min` and `max`: every document with that value, in order. */
  documentIds?: string[];
  /** For `change`: the first and the last document with a value. */
  fromDocumentId?: string;
  toDocumentId?: string;
  /** For `change`: the change in percent of the first value, as a decimal string ("3.4"). */
  percent?: string;
}

/** What one document contributed. Rows keep the order the documents were read in. */
export interface CalculationRow {
  /** A ProjectDocument.id of the project. */
  documentId: string;
  status: CalculationRowStatus;
  /** The exact decimal the document gave, for a `used` row. */
  value?: string;
  /** The Snippet.id that cites this row's excerpt in the answer, for a `used` row. */
  snippetId?: string;
}

/** DoneEvent.calculation: the figures behind a calculation answer. */
export interface CalculationSummary {
  /** What was calculated over, as the question named it; null when the request was unclear. */
  item: string | null;
  operations: CalculationOperation[];
  /** Empty with a `refusal`. */
  results: CalculationResult[];
  currency: string | null;
  unit: string | null;
  /** With a `unit`: whether the values are per that unit or an amount of it. Absent: not known. */
  unitKind?: CalculationUnitKind;
  documentsUsed: number;
  documentsTotal: number;
  /**
   * When the question selects some periods (#353): how many documents are in
   * them. Absent: every document counts.
   */
  documentsSelected?: number;
  rows: CalculationRow[];
  /** Operations left out, and why. */
  notes: CalculationNote[];
  /** Set when the calculation gave no result; the answer says why. */
  refusal?: CalculationRefusal;
}

/**
 * Codes of the stream `error` event:
 *   - `no_sources_reached` (source `gateway`, non-fatal): no agent returned a
 *     snippet; a `no_results` answer follows;
 *   - `fusion_error` (source `fusion`): the fusion service reported an error
 *     before the first token;
 *   - `fusion_unavailable` (source `fusion`, ends the stream): the fusion call
 *     failed (connection, HTTP status, timeout) before the first token;
 *   - `fusion_context_overflow` (source `fusion`): the question draws on more
 *     text than the answer model's context holds, even after fusion cut the
 *     snippets (fusion's `context_overflow`, #318); asking about fewer
 *     documents, or a larger context, helps, trying again does not;
 *   - `fusion_busy` (source `fusion`, ends the stream): the answer model is
 *     busy with other questions and was not asked (fusion's `busy`, #300);
 *     trying again in a moment helps;
 *   - `stream_failed` (source `fatal`, ends the stream): setup or the agent
 *     fan-out failed;
 *   - `calculation_busy` (source `fatal`, ends the stream): the filesystem
 *     agent was already running a calculation (the gateway's own check before
 *     the stream answers 429 instead; this is the agent's);
 *   - `calculation_time_limit` (source `fatal`, ends the stream): the
 *     calculation took longer than its time limit (120 s by default);
 *   - `calculation_unavailable` (source `fatal`, ends the stream): the agent
 *     could not calculate after all: its model did not answer, calculations
 *     were turned off meanwhile, or the agent cannot be reached.
 */
export const STREAM_ERROR_CODES = [
  'no_sources_reached',
  'fusion_error',
  'fusion_unavailable',
  'fusion_context_overflow',
  'fusion_busy',
  'stream_failed',
  'calculation_busy',
  'calculation_time_limit',
  'calculation_unavailable',
] as const;
export type StreamErrorCode = (typeof STREAM_ERROR_CODES)[number];

/** Terminal error event. Either a per-agent failure (gateway can still continue with partial results) or a fatal error that ends the stream. */
export interface ErrorEvent {
  type: 'error';
  /**
   * Origin of the error. `'fatal'` ends the stream; non-fatal sources are
   * warnings the stream survives.
   */
  source: AgentSource | 'gateway' | 'fusion' | 'fatal';
  /** Stable code; the web app shows its own text for it. */
  code: StreamErrorCode;
  /** English fallback text or a technical reason; the web app prefers its own text for `code`. */
  message: string;
  /**
   * On an error that ends the stream after the question was stored: the
   * thread it was stored in, a new one included. No `done` follows to carry
   * DoneEvent.thread, so the web app binds to the thread from here.
   */
  threadId?: string;
}

export type StreamEvent = PhaseEvent | TokenEvent | DoneEvent | ErrorEvent;

/**
 * Why the fusion model gave no answer (#318), on a FusionStreamChunk `error`
 * and as `detail.code` of a 502 or a 429 from fusion:
 *   - `context_overflow`: the prompt does not fit the model's context, even
 *     after fusion cut the snippets and tried again;
 *   - `inference_failed`: the model answered with an error, took longer than
 *     fusion's `inferenceTimeoutS`, or the request reached its deadline;
 *   - `inference_unavailable`: the inference server went away;
 *   - `busy`: the model was not asked, because too many questions wait or no
 *     turn came in time (#300). A 429 with `Retry-After` and
 *     `detail.retryAfterS` from both endpoints, or an `error` event with
 *     `retryAfterS` once the stream has started; never a 502.
 * Mirrors `FusionErrorCode` in services/fusion (schema.py).
 */
export const FUSION_ERROR_CODES = [
  'context_overflow',
  'inference_failed',
  'inference_unavailable',
  'busy',
] as const;
export type FusionErrorCode = (typeof FUSION_ERROR_CODES)[number];

/** One SSE event of the fusion service's `POST /synthesize/stream`. */
export interface FusionStreamChunk {
  type: 'token' | 'done' | 'error';
  /** Present on `token`. */
  text?: string;
  /** Present on `done`. */
  citations?: Citation[];
  invalidCitations?: string[];
  /** On `done`: see FusionResponse.uncited. */
  uncited?: boolean;
  /** On `done`, only when true: see FusionResponse.declined. */
  declined?: boolean;
  /** On `done`, only when snippets were left out: see FusionResponse.droppedSnippetIds. */
  droppedSnippetIds?: string[];
  /** On `done`, when the inference server reported one: see FusionResponse.finishReason. */
  finishReason?: FusionFinishReason;
  /** Present on `error`: fixed text, never the inference server's reply. */
  message?: string;
  /** On an `error` the model caused; absent on other errors. */
  code?: FusionErrorCode;
  /** On an `error` with code `busy`: whole seconds after which trying again makes sense. */
  retryAfterS?: number;
}

/* ------------------------------------------------------------------ */
/* Document tools                                                      */
/* ------------------------------------------------------------------ */

/**
 * Single source of truth for the wire contract between the web app, the API
 * gateway (proxy), and the document-tools service (services/document-tools).
 *
 * The service binds 127.0.0.1:8007 by default and exposes:
 *   GET  /healthz           → service + version
 *   GET  /tools             → DocumentToolsRegistryResponse
 *   POST /extract  (multipart: file + form-field `tool_id` + optional
 *                   `options` JSON form-field)        → DocumentExtractResponse
 *   GET  /jobs/{jobId}                               → DocumentJobStatus
 *
 * The API gateway proxies the same surface under /api/documents/** behind
 * the auth guard and the per-user rate limit.
 *
 * The contract is the same for every tool: a result carries a tool-owned
 * `payload` object, and each registry entry describes that payload
 * (`DocumentTool.result`), so the web app renders any tool without code of
 * its own for it.
 */

/** Whether a tool runs purely on local CPU code (deterministic) or talks to
 *  a local inference server (LLM-backed). Only deterministic tools ship today. */
export type DocumentToolKind = 'deterministic' | 'llm';

/**
 * How a client renders one value of a tool's payload:
 *   - `text`: a string;
 *   - `number`: a number;
 *   - `boolean`: true or false;
 *   - `date`: an ISO 8601 date or date-time string;
 *   - `list`: an array of strings;
 *   - `countries`: an array of ISO 3166-1 alpha-2 codes, shown with the
 *     country names in the UI language;
 *   - `table`: an array of objects, shown with the field's `columns`.
 * A client treats a kind it does not know as `text`. Mirrors
 * `DocumentToolFieldKind` of the document-tools service.
 */
export const DOCUMENT_TOOL_FIELD_KINDS = [
  'text',
  'number',
  'boolean',
  'date',
  'list',
  'countries',
  'table',
] as const;
export type DocumentToolFieldKind = (typeof DOCUMENT_TOOL_FIELD_KINDS)[number];

/** The kinds a table cell can have. */
export type DocumentToolCellKind = Extract<
  DocumentToolFieldKind,
  'text' | 'number' | 'boolean' | 'date'
>;

export function isDocumentToolFieldKind(value: unknown): value is DocumentToolFieldKind {
  return (DOCUMENT_TOOL_FIELD_KINDS as readonly unknown[]).includes(value);
}

/** One column of a `table` field: the key in each row object and its label. */
export interface DocumentToolResultColumn {
  key: string;
  /** In the service's configured language (documentTools.language). */
  label: string;
  kind: DocumentToolCellKind;
}

/** One key of a tool's payload, with its label and how to render its value. */
export interface DocumentToolResultField {
  /** The key in `DocumentToolResult.payload`. */
  key: string;
  /** In the service's configured language (documentTools.language). */
  label: string;
  kind: DocumentToolFieldKind;
  /** Only for kind `table`. */
  columns?: DocumentToolResultColumn[];
}

/** What a tool's payload holds, in display order. */
export interface DocumentToolResultSpec {
  fields: DocumentToolResultField[];
}

export interface DocumentTool {
  /** Stable opaque id, e.g. "pdf-info". The web app never hardcodes this list. */
  id: string;
  /** Display name in the service's configured language (documentTools.language). */
  label: string;
  /** Short description in the service's configured language. */
  description: string;
  /** MIME types this tool can consume (e.g. ["application/pdf"]). */
  supportedMime: string[];
  kind: DocumentToolKind;
  /** Wall-clock estimate the web app shows in the picker. */
  estimatedSeconds: number;
  /** Bumped when extractor logic changes — surfaced in result payloads for audit. */
  extractionVersion: number;
  /** What the tool's payload holds. Absent from a service older than this contract. */
  result?: DocumentToolResultSpec;
}

/** Lists the tools the service offers (its `enabledTools` setting), in that order. */
export interface DocumentToolsRegistryResponse {
  tools: DocumentTool[];
}

export type DocumentJobStatusKind = 'queued' | 'running' | 'done' | 'error';

/** Acknowledgement returned by POST /extract. The actual work happens in the
 *  single-worker queue; the web app polls GET /jobs/{jobId}. */
export interface DocumentExtractResponse {
  jobId: string;
  toolId: string;
  status: DocumentJobStatusKind;
  /** Number of jobs still waiting in front of this one (0 once running). */
  position: number;
  /** Total queue depth when the job was accepted. */
  queueSize: number;
  /** English status text from the service; informational only. */
  message: string;
}

/** Per-page evidence row, surfaced in the collapsible evidence section of the UI. */
export interface DocumentEvidence {
  page: number;
  /** 0..1 — extractor's own confidence on this evidence row. */
  confidence: number;
  snippet: string;
}

/** The fields every tool result has. */
export interface DocumentToolResultBase {
  toolId: string;
  /** 0..1 — best confidence across all evidence rows for the primary answer. */
  bestConfidence: number;
  /** May be empty, for a tool that reads values instead of inferring them. */
  evidence: DocumentEvidence[];
  /** Bumped when extractor logic changes — surfaced for audit + cache busting. */
  extractionVersion: number;
}

/**
 * The result of any tool. `payload` belongs to the tool; the `result`
 * description of its registry entry names the keys and how to render them.
 */
export interface DocumentToolResult extends DocumentToolResultBase {
  payload: Record<string, unknown>;
}

export interface DocumentJobStatus {
  jobId: string;
  toolId: string;
  status: DocumentJobStatusKind;
  /** SHA-256 of the uploaded bytes — never the filename, never the content. */
  fileSha256: string;
  fileSizeBytes: number;
  /** Epoch millis. */
  createdAt: number;
  startedAt: number | null;
  finishedAt: number | null;
  /** Wall-clock breakdown — null until the job has reached the running phase. */
  queueSeconds: number | null;
  runSeconds: number | null;
  totalSeconds: number;
  /** Live queue snapshot — useful for the "you are #N in line" copy. */
  position: number;
  queueSize: number;
  isBusy: boolean;
  /** Populated when status === 'done'. */
  result: DocumentToolResult | null;
  /** Populated when status === 'error'. Free-form, never echoes filename or content. */
  error: string | null;
}

/* ------------------------------------------------------------------ */
/* Projects: private, user-uploaded document collections               */
/* ------------------------------------------------------------------ */

/**
 * A signed-in user creates named projects and uploads documents into them.
 * The filesystem agent parses and indexes each upload locally, in a shard of
 * its own per project. With `AskRequest.projectId` an answer draws only on
 * that project's documents. A project is private to its creator (`userId`:
 * the OIDC `sub`, or the browser identity in single-user mode); every route
 * answers 404 `project_not_found` for a project of another user.
 *
 * Gateway routes (feature `documents`; error bodies are ApiErrorBody):
 *   GET    /api/projects                          → ListProjectsResponse
 *   POST   /api/projects            CreateProjectRequest → 201 CreateProjectResponse
 *   POST   /api/projects/inbox  (no body; ADR 0020)     → 201 CreateProjectResponse
 *                                                   (200 when it exists)
 *   POST   /api/projects/conversations/:threadId  (no body; #413)
 *                                                 → 201 CreateProjectResponse
 *                                                   (200 when it exists)
 *   GET    /api/projects/conversations/:threadId  → ProjectDetailResponse
 *   GET    /api/projects/:pid                     → ProjectDetailResponse
 *   PATCH  /api/projects/:pid       RenameProjectRequest → RenameProjectResponse
 *   DELETE /api/projects/:pid                     → DeleteProjectResponse
 *   POST   /api/projects/:pid/documents  (multipart, one file in field
 *          PROJECT_UPLOAD_FIELD; optional query PROJECT_NAME_CONFLICT_PARAM
 *          and PROJECT_REPLACE_IDS_PARAM)
 *                                                 → 202 UploadProjectDocumentResponse
 *                                                   (200 for a `duplicate`)
 *   DELETE /api/projects/:pid/documents/:did      → DeleteProjectDocumentResponse
 *
 * The web app polls GET /api/projects/:pid until no document is in a
 * PROJECT_DOCUMENT_PENDING_STATUSES status. Ids are UUIDv4 strings
 * (PROJECT_ID_PATTERN) generated by the gateway; times are epoch millis.
 *
 * Files of a chat (#413): a file added to a normal (not incognito) chat is
 * stored in a hidden project bound to that chat's thread, at most one per
 * thread. POST /api/projects/conversations/:threadId finds or creates it
 * (201 when created, 200 when it already existed); its documents then go
 * through POST /api/projects/:pid/documents like any project upload, the
 * web app polls them with GET /api/projects/:pid, and removes one with
 * DELETE /api/projects/:pid/documents/:did. It is no ordinary project: it is
 * not listed, PATCH and DELETE /api/projects/:pid answer 404
 * `project_not_found` for it, and so does `projectId` on POST /api/ask and
 * /api/chat/stream. Once the chat is deleted, an upload to it answers 404
 * `thread_not_found`. GET
 * /api/projects/conversations/:threadId answers the chat's project and its
 * documents, or 404 `project_not_found` while the chat has no files. Both
 * routes answer like the other project routes: 404 `projects_disabled`
 * while projects are off, the policy 403 `feature_not_granted` without the
 * `documents` feature,
 * and 404 `thread_not_found` for an unknown thread or a thread of another
 * user. A question on that thread (AskRequest.threadId; AskRequest itself
 * does not change) searches the chat's files as RetrievalSource
 * `conversation` in addition to its usual sources.
 */

/** Shape of a project id and a project document id: a lowercase UUIDv4, as crypto.randomUUID() produces. */
export const PROJECT_ID_PATTERN =
  /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;

/** Longest project name, in characters, after trimming. */
export const PROJECT_NAME_MAX_LENGTH = 80;

/**
 * Allowed characters of a (trimmed, non-empty) project name: anything but
 * control characters and the bidirectional overrides and isolates, which
 * could make a name in a list look like another.
 */
export const PROJECT_NAME_PATTERN = /^[^\p{Cc}\u202A-\u202E\u2066-\u2069]+$/u;

/**
 * Longest document display name, in characters. The gateway takes the base
 * name of the uploaded file, drops the characters PROJECT_NAME_PATTERN
 * forbids, and cuts it to this length. The name never becomes part of a path
 * and is never logged.
 */
export const PROJECT_DOCUMENT_NAME_MAX_LENGTH = 255;

/**
 * Every file type a project can hold: lowercase extensions without the dot.
 * `projects.allowedExtensions` in polder.yaml picks from these (default: all).
 * The gateway and the agent both check that the leading bytes match the
 * extension (a `.doc` or `.xls` must hold a Word or Excel stream). No archives.
 */
export const PROJECT_DOCUMENT_EXTENSIONS = [
  'pdf',
  'docx',
  'xlsx',
  'txt',
  'md',
  'html',
  'doc',
  'xls',
] as const;
export type ProjectDocumentExtension = (typeof PROJECT_DOCUMENT_EXTENSIONS)[number];

export function isProjectDocumentExtension(value: unknown): value is ProjectDocumentExtension {
  return (PROJECT_DOCUMENT_EXTENSIONS as readonly unknown[]).includes(value);
}

/** Default of `projects.maxFileSizeMb` in polder.yaml: the largest upload, in MiB. */
export const PROJECT_DEFAULT_MAX_FILE_SIZE_MB = 25;

/**
 * The highest value `projects.maxFileSizeMb` may take, in MiB: the bound of the
 * runtime setting, of polder.yaml (a higher value there is lowered to it), and
 * of the filesystem agent, whose parsers apply no smaller cap of their own to
 * an upload. Reading a file takes many times its size in memory.
 */
export const PROJECT_MAX_FILE_SIZE_MB_CEILING = 100;

/** Name of the multipart field that carries the file on POST /api/projects/:pid/documents. */
export const PROJECT_UPLOAD_FIELD = 'file';

/**
 * Query parameter of POST /api/projects/:pid/documents: what to do when the
 * project already holds a document with the same name (compared without
 * regard to case) but different content. One of PROJECT_NAME_CONFLICT_CHOICES:
 *   - `ask` (also when absent): store nothing and answer 409
 *     `project_document_name_conflict` with the ids of those documents
 *     (ProjectDocumentNameConflictBody), so the client can ask the user;
 *   - `replace`: store the upload, then delete the documents named in
 *     PROJECT_REPLACE_IDS_PARAM, or every document of that name when that
 *     parameter is absent (as DELETE /api/projects/:pid/documents/:did does),
 *     so answers come from the new version only;
 *   - `keep`: store the upload next to the older one(s).
 * An upload whose content (SHA-256) is already in the project is a
 * `duplicate` whatever this parameter says, unless every document with that
 * content has the status `failed`: then the upload is stored and replaces
 * them (outcome `replaced`).
 */
export const PROJECT_NAME_CONFLICT_PARAM = 'onNameConflict';

/**
 * Query parameter of POST /api/projects/:pid/documents, only with
 * `onNameConflict=replace`: the comma-separated ids of the documents the user
 * agreed to replace, as the 409 `project_document_name_conflict` listed them
 * (ProjectDocumentNameConflictBody.conflictingDocumentIds). The gateway
 * deletes only these. A malformed list, or one sent without `replace`, is 400
 * `invalid_request` (`field` names this parameter); an id that is not a
 * document of this project with the upload's name and other content is 409
 * `project_document_name_conflict` again, with the current ids, and nothing
 * is stored. When the project no longer holds a document of that name, the
 * upload is simply added.
 */
export const PROJECT_REPLACE_IDS_PARAM = 'replaceIds';

/**
 * Body of the 409 `project_document_name_conflict`: the ids of the project's
 * documents with the upload's name and other content (oldest first). They
 * are documents of the caller's own project, as GET /api/projects/:pid lists
 * them. Older gateways leave `conflictingDocumentIds` out.
 */
export interface ProjectDocumentNameConflictBody extends ApiErrorBody {
  code: 'project_document_name_conflict';
  conflictingDocumentIds?: string[];
}

/** True for a ProjectDocumentNameConflictBody (an error body with that code). */
export function isProjectDocumentNameConflictBody(
  value: unknown,
): value is ProjectDocumentNameConflictBody {
  if (value === null || typeof value !== 'object') return false;
  const body = value as { code?: unknown; conflictingDocumentIds?: unknown };
  if (body.code !== 'project_document_name_conflict') return false;
  return (
    body.conflictingDocumentIds === undefined ||
    (Array.isArray(body.conflictingDocumentIds) &&
      body.conflictingDocumentIds.every((id) => typeof id === 'string'))
  );
}

export const PROJECT_NAME_CONFLICT_CHOICES = ['ask', 'replace', 'keep'] as const;
export type ProjectNameConflictChoice = (typeof PROJECT_NAME_CONFLICT_CHOICES)[number];

export function isProjectNameConflictChoice(value: unknown): value is ProjectNameConflictChoice {
  return (PROJECT_NAME_CONFLICT_CHOICES as readonly unknown[]).includes(value);
}

/**
 * What an upload did (UploadProjectDocumentResponse.outcome):
 *   - `added`: stored as a new document;
 *   - `replaced`: stored, and at least one older document was deleted: the
 *     ids are in `replacedDocumentIds`; those that could not be deleted are
 *     in `notReplacedDocumentIds`;
 *   - `duplicate`: the project already holds a document with exactly this
 *     content (SHA-256), so nothing was stored or indexed again; `document`
 *     is that earlier document (the oldest one that has not failed, when
 *     there are several).
 */
export const PROJECT_UPLOAD_OUTCOMES = ['added', 'replaced', 'duplicate'] as const;
export type ProjectUploadOutcome = (typeof PROJECT_UPLOAD_OUTCOMES)[number];

/**
 * Where a document is on its way to being searchable:
 *   - `queued`: stored by the agent, waiting for its job;
 *   - `parsing`: text (and OCR of images) is being extracted;
 *   - `indexing`: chunks are being embedded into the project's shard;
 *   - `ready`: searchable;
 *   - `failed`: will not become searchable; `errorCode` says why.
 * A document left in `parsing` or `indexing` by a crash is queued again when
 * the agent starts.
 */
export const PROJECT_DOCUMENT_STATUSES = [
  'queued',
  'parsing',
  'indexing',
  'ready',
  'failed',
] as const;
export type ProjectDocumentStatus = (typeof PROJECT_DOCUMENT_STATUSES)[number];

/** The statuses that still change by themselves: the web app keeps polling while any document has one. */
export const PROJECT_DOCUMENT_PENDING_STATUSES = [
  'queued',
  'parsing',
  'indexing',
] as const satisfies readonly ProjectDocumentStatus[];

export function isProjectDocumentStatus(value: unknown): value is ProjectDocumentStatus {
  return (PROJECT_DOCUMENT_STATUSES as readonly unknown[]).includes(value);
}

/**
 * Why a document `failed`. The web app shows its own text for each code:
 *   - `no_text`: no text could be extracted, e.g. a scanned PDF while OCR
 *     (Tesseract) is not installed, or an empty file;
 *   - `scanned`: no text could be extracted from a PDF whose pages hold images,
 *     and OCR is not available (the release bundle has none), so it is
 *     probably a scan;
 *   - `unsupported_type`: the agent's own content check does not recognize
 *     the file as its extension's type;
 *   - `too_large`: the content exceeds a parse limit (for example the
 *     unpacked size of a DOCX or XLSX, or an image's pixel count), although
 *     the file itself was within the upload limit;
 *   - `parse_failed`: the file could not be read: damaged, or protected with
 *     a password;
 *   - `index_failed`: the text was extracted but could not be indexed, e.g.
 *     the local embedding server was unreachable; deleting the document and
 *     uploading it again retries it;
 *   - `file_missing`: the agent no longer has the stored file (its data
 *     directory was restored or cleaned without it).
 */
export const PROJECT_DOCUMENT_ERROR_CODES = [
  'no_text',
  'scanned',
  'unsupported_type',
  'too_large',
  'parse_failed',
  'index_failed',
  'file_missing',
] as const;
export type ProjectDocumentErrorCode = (typeof PROJECT_DOCUMENT_ERROR_CODES)[number];

export function isProjectDocumentErrorCode(value: unknown): value is ProjectDocumentErrorCode {
  return (PROJECT_DOCUMENT_ERROR_CODES as readonly unknown[]).includes(value);
}

export interface Project {
  /** UUIDv4 (PROJECT_ID_PATTERN). */
  id: string;
  /** 1…PROJECT_NAME_MAX_LENGTH characters, trimmed, matches PROJECT_NAME_PATTERN. Not unique. */
  name: string;
  /** Epoch millis. */
  createdAt: number;
  /** Epoch millis: last rename, upload or document deletion. */
  updatedAt: number;
  documentCount: number;
  /** Sum of the documents' sizes, in bytes; counts toward `projects.maxBytesPerUser`. */
  totalBytes: number;
  /**
   * True for the caller's personal inbox (ADR 0020): the one project per
   * user that POST /api/projects/inbox finds or creates, so the web app can
   * name it in its own language. It does not count toward
   * `projects.maxProjectsPerUser` but does count toward
   * `projects.maxBytesPerUser`; renaming it is refused, deleting it is
   * allowed (the next POST /api/projects/inbox creates a new one). Absent for
   * other projects and from older gateways.
   */
  inbox?: boolean;
}

export interface ProjectDocument {
  /** UUIDv4 (PROJECT_ID_PATTERN). Also `metadata.documentId` of the snippets it yields. */
  id: string;
  projectId: string;
  /**
   * Display name: the uploaded file's base name, cleaned (see
   * PROJECT_DOCUMENT_NAME_MAX_LENGTH). Also the `title` of its snippets.
   */
  name: string;
  extension: ProjectDocumentExtension;
  sizeBytes: number;
  /** Epoch millis of the upload. */
  createdAt: number;
  /** Live status from the agent. */
  status: ProjectDocumentStatus;
  /** Set when `status` is `failed`, null otherwise. */
  errorCode: ProjectDocumentErrorCode | null;
}

/** Answer of GET /api/projects: the caller's projects, most recently updated first. */
export interface ListProjectsResponse {
  projects: Project[];
}

/** Body of POST /api/projects. The gateway trims `name`; see Project.name for the rules. */
export interface CreateProjectRequest {
  name: string;
}

export interface CreateProjectResponse {
  project: Project;
}

/** Body of PATCH /api/projects/:pid. Same rules as CreateProjectRequest.name. */
export interface RenameProjectRequest {
  name: string;
}

export interface RenameProjectResponse {
  project: Project;
}

/** Answer of GET /api/projects/:pid: the project and its documents, oldest upload first. */
export interface ProjectDetailResponse {
  project: Project;
  documents: ProjectDocument[];
}

/**
 * Answer (202) of POST /api/projects/:pid/documents: the stored document,
 * normally `queued`, and the project with its new counts. Parsing and
 * indexing run in the background; poll GET /api/projects/:pid.
 *
 * For a `duplicate` (status 200) nothing was stored: `document` is the
 * project's earlier document with the same content, with its live status, and
 * its `createdAt` says when it was added.
 */
export interface UploadProjectDocumentResponse {
  document: ProjectDocument;
  project: Project;
  /** What the upload did. Older gateways leave it out: read that as `added`. */
  outcome?: ProjectUploadOutcome;
  /**
   * With `replaced`: the ids of the documents the upload replaced and that are
   * now deleted. A document the agent could not delete stays, and is missing here.
   */
  replacedDocumentIds?: string[];
  /**
   * The ids of documents the upload was to replace but that could not be
   * deleted (the filesystem agent failed): they stay in the project, and the
   * user can delete them. Left out when there are none. The outcome is then
   * `added` when nothing was deleted, `replaced` when some were.
   */
  notReplacedDocumentIds?: string[];
}

/**
 * Answer of DELETE /api/projects/:pid. The agent removes the project's files
 * and index first; then the gateway removes the project and drops its
 * snippets from the caller's stored thread messages (the answer texts stay).
 */
export interface DeleteProjectResponse {
  /** The deleted project's id. */
  id: string;
  /** How many documents went with it. */
  deletedDocuments: number;
}

/**
 * Answer of DELETE /api/projects/:pid/documents/:did. The document is out of
 * search results at once; its index entries are compacted in the background.
 */
export interface DeleteProjectDocumentResponse {
  /** The deleted document's id. */
  id: string;
  /** The project with its new counts. */
  project: Project;
}

/* ------------------------------------------------------------------ */
/* Upload targets and incognito sessions (ADR 0020)                    */
/* ------------------------------------------------------------------ */

/**
 * A file from the chat input goes to exactly one target, each with its own
 * route:
 *   - a project of the caller: POST /api/projects/:pid/documents (ADR 0017,
 *     unchanged);
 *   - the caller's personal inbox: an ordinary project (Project.inbox) that
 *     POST /api/projects/inbox finds or creates; the file then goes through
 *     POST /api/projects/:pid/documents like any project upload;
 *   - the shared documents folder: POST /api/uploads; the filesystem agent
 *     writes the file into `uploads.subfolder` of its first root (the first
 *     in its configuration's order) under a name it generates, and queues a
 *     normal index run; administrators only;
 *   - the caller's incognito session: POST /api/incognito/sessions/:sid/uploads;
 *     the file lives in the agent's `ephemeral/` directory until the session
 *     ends.
 *
 * Gateway routes (error bodies are ApiErrorBody; /api/uploads exists since
 * #251, the others are proposed):
 *   POST   /api/uploads   (multipart, one file in field PROJECT_UPLOAD_FIELD)
 *                                           → 202 CreateUploadResponse
 *   GET    /api/uploads/:id                 → GetUploadResponse
 *   DELETE /api/uploads/:id                 → DeleteUploadResponse
 *   POST   /api/incognito/sessions          → 201 IncognitoSessionResponse
 *   GET    /api/incognito/sessions/:sid     → IncognitoSessionResponse
 *   POST   /api/incognito/sessions/:sid/heartbeat → IncognitoSessionResponse
 *   POST   /api/incognito/sessions/:sid/uploads  (multipart, one file in
 *          field PROJECT_UPLOAD_FIELD)     → 202 CreateUploadResponse
 *   DELETE /api/incognito/sessions/:sid/uploads/:id → IncognitoSessionResponse
 *   POST   /api/incognito/sessions/:sid/chat/stream  IncognitoAskRequest
 *                                           → SSE of StreamEvent, as
 *                                             /api/chat/stream; DoneEvent.thread
 *                                             is always absent
 *   POST   /api/incognito/sessions/:sid/end  (body ignored, so that
 *          navigator.sendBeacon can call it) → 204
 *   DELETE /api/incognito/sessions/:sid     → 204
 *
 * /api/uploads serves the documents folder only, for administrators. The web
 * app polls an incognito session's files with GET /api/incognito/sessions/:sid.
 * Every /api/incognito response carries `Cache-Control: no-store`. The error
 * codes come with the routes, together with the web app's texts for them
 * (ADR 0020 lists them). Size and type limits are those of
 * ProjectsCapability. Ids are UUIDv4 strings (PROJECT_ID_PATTERN) generated
 * by the gateway; times are epoch millis.
 */

// Types only, erased by Node's type stripping (see the setup import below).
import type { IndexStatus } from './index-status.js';

/**
 * Body of POST /api/incognito/sessions/:sid/chat/stream. The question
 * searches the shared sources the caller may read, read-only, plus the
 * session's files (source `incognito`), and goes through rerank and fusion
 * like any other. There is no `sources`, `threadId` or `projectId`: the
 * gateway answers 400 `invalid_request` for any other field, persists no
 * thread and no message, and keeps the follow-up history in memory. The only
 * pick is `conversation`: the session's files and no shared source.
 */
export type IncognitoAskRequest = Pick<AskRequest, 'question' | 'topK' | 'picks'>;

/**
 * Where an upload to the documents folder or an incognito session is on its
 * way to being searchable:
 *   - `waiting` (documents folder only): written, waiting for an index run
 *     to pick it up;
 *   - `queued`, `parsing`, `indexing`, `ready`, `failed`: as
 *     ProjectDocumentStatus. In the documents folder `indexing` covers the
 *     whole index run; GetUploadResponse.index says how far it is.
 */
export const UPLOAD_STATUSES = [
  'waiting',
  'queued',
  'parsing',
  'indexing',
  'ready',
  'failed',
] as const;
export type UploadStatus = (typeof UPLOAD_STATUSES)[number];

/** The statuses that still change by themselves: the web app keeps polling while an upload has one. */
export const UPLOAD_PENDING_STATUSES = [
  'waiting',
  'queued',
  'parsing',
  'indexing',
] as const satisfies readonly UploadStatus[];

export function isUploadStatus(value: unknown): value is UploadStatus {
  return (UPLOAD_STATUSES as readonly unknown[]).includes(value);
}

/**
 * One file uploaded to the documents folder or to an incognito session. An
 * upload to a project, the personal inbox included, is a ProjectDocument
 * instead.
 */
export interface Upload {
  /** UUIDv4 (PROJECT_ID_PATTERN). For `incognito` also `metadata.uploadId` of its snippets. */
  id: string;
  target: 'documents-folder' | 'incognito';
  /**
   * Display name: the uploaded file's base name, cleaned as
   * ProjectDocument.name. For `incognito` also the `title` of its snippets.
   */
  name: string;
  extension: ProjectDocumentExtension;
  sizeBytes: number;
  /** Epoch millis of the upload. */
  createdAt: number;
  status: UploadStatus;
  /** Set when `status` is `failed`, null otherwise. */
  errorCode: ProjectDocumentErrorCode | null;
  /**
   * Documents folder only: the file name the agent wrote, inside the uploads
   * folder (IndexStatus.uploadsFolder). It differs from `name` after
   * cleaning, or with a suffix such as " (2)" when the name was taken.
   */
  storedName?: string;
}

/**
 * Answer (202) of POST /api/uploads and of
 * POST /api/incognito/sessions/:sid/uploads: the stored upload, normally
 * `waiting` (documents folder) or `queued` (incognito).
 */
export interface CreateUploadResponse {
  upload: Upload;
}

/**
 * Answer of GET /api/uploads/:id: an upload to the documents folder by the
 * caller (404 otherwise). `index`: how far the shared index run is, so one
 * poll shows the run's progress; null when the filesystem agent did not
 * answer.
 */
export interface GetUploadResponse {
  upload: Upload;
  index?: Pick<IndexStatus, 'phase' | 'filesDone' | 'filesTotal'> | null;
}

/**
 * Answer of DELETE /api/uploads/:id. The agent removes the file it wrote,
 * only while its content is still what was uploaded (409 `upload_changed`
 * otherwise), and the next index run drops it from the shared index.
 */
export interface DeleteUploadResponse {
  /** The deleted upload's id. */
  id: string;
}

/**
 * An incognito session: kept in the gateway's memory only, never in its
 * database. It ends when the user leaves it, when no heartbeat arrives in
 * time, after IncognitoCapability.idleMinutes without a question or upload,
 * or when the gateway or the filesystem agent restarts. Ending it deletes
 * its files and its follow-up history.
 */
export interface IncognitoSession {
  /** UUIDv4 (PROJECT_ID_PATTERN); the `:sid` of the incognito routes. */
  id: string;
  /** Epoch millis. */
  createdAt: number;
  /**
   * Seconds until the session ends unless a question or upload comes first,
   * counted when the gateway answered. Relative, so a client whose clock is
   * off still shows the right time.
   */
  idleSecondsLeft: number;
  /** How often the web app sends a heartbeat while the session is open, in seconds. */
  heartbeatSeconds: number;
  /** The session's files (Upload.target `incognito`), oldest first. */
  uploads: Upload[];
  /** Sum of the files' sizes, in bytes; at most IncognitoCapability.maxBytes. */
  totalBytes: number;
}

/**
 * Answer of POST and GET on /api/incognito/sessions, of the heartbeat, and of
 * deleting one of the session's files.
 */
export interface IncognitoSessionResponse {
  session: IncognitoSession;
}

// ---------------------------------------------------------------------------
// Roles and permissions (RBAC).
//
// A role binds one identity-provider group (the OIDC `groups` claim) to a
// policy: which agent sources and which features its members get. Two system
// roles always exist:
//   - `admin` ("Administrator"): the configured adminGroup. All sources and
//     features; nothing about it is editable.
//   - `default` ("Standard"): members of the configured requiredGroup who
//     match no active custom role (everyone, when SSO is off).
// The web app can name the system roles by `kind` in its own language.
// Matched custom roles add up: union of sources and features. There are no
// explicit denials, and `default` does not count once a custom role matches,
// so a role can be stricter than default.
//
// All of it is inert while config access.enabled is false: the API then
// behaves as before and CapabilitiesResponse.access is absent. Roles live in
// the database. The admin API is /api/access-admin/** behind
// RoleGuard + @RequireAdmin(); its error bodies are AccessAdminErrorBody.
// ---------------------------------------------------------------------------

/**
 * Features a role can grant:
 *   - `localChat`: local questions (fan-out + fusion) — POST /api/chat/stream, POST /api/ask;
 *   - `documents`: document analysis — /api/documents/*.
 */
export const ACCESS_FEATURES = ['localChat', 'documents'] as const;
export type AccessFeature = (typeof ACCESS_FEATURES)[number];

/** `admin` and `default` are the system roles (exactly one row each); every other role is `custom`. */
export type AccessRoleKind = 'admin' | 'default' | 'custom';

/**
 * config access.admission — who may open the app while access.enabled
 * is true. `requiredGroupOrRole`: members of requiredGroup,
 * adminGroup or the group of an active custom role. `requiredGroup`: members
 * of requiredGroup or adminGroup only; roles then refine, never admit.
 */
export type AccessAdmission = 'requiredGroup' | 'requiredGroupOrRole';

/** Max length of a role's group name: the Active Directory limit for a CN. */
export const ACCESS_GROUP_NAME_MAX_LENGTH = 64;
/** Allowed characters of a role's group name; it must also start with an access.roleGroupPrefixes entry. */
export const ACCESS_GROUP_NAME_PATTERN = /^[A-Za-z0-9][A-Za-z0-9 _.-]*$/;
export const ACCESS_LABEL_MAX_LENGTH = 60;
export const ACCESS_DESCRIPTION_MAX_LENGTH = 500;
/** Most custom roles; bounds the group list in the session cookie. */
export const ACCESS_MAX_CUSTOM_ROLES = 100;
/**
 * Largest POST /api/access-admin/import body. Note: above Express's default
 * 100 kB JSON limit, so that route needs its own body-parser limit.
 */
export const ACCESS_IMPORT_MAX_BYTES = 262_144;
/** GET /api/access-admin/audit page size: the default, and the largest `limit` accepted. */
export const ACCESS_AUDIT_PAGE_SIZE = 50;
export const ACCESS_AUDIT_PAGE_MAX = 100;

/** Feature switches of a role, and of the effective access. */
export interface AccessRoleFeatures {
  localChat: boolean;
  documents: boolean;
}

/** A role as other contracts refer to it. */
export interface AccessRoleRef {
  id: string;
  label: string;
}

/* ---- effective access (enforcement, capabilities, preview) --------- */

/**
 * How a user got their access: `admin` (member of adminGroup),
 * `role` (at least one active custom role matched), `default` (requiredGroup
 * member without a matching role, or SSO off) or `none` (no access).
 */
export type AccessBasis = 'admin' | 'role' | 'default' | 'none';

/**
 * Why a feature the user's roles grant is switched off anyway:
 *   - `no_sources`: localChat granted, but none of the granted sources is a
 *     configured agent;
 *   - `no_chat`: documents granted, but localChat is not effectively on — a
 *     document is analyzed from the chat composer, so without chat there is
 *     no way to use it.
 */
export type AccessUnavailableReason = 'no_sources' | 'no_chat';

export interface AccessUnavailableFeature {
  feature: AccessFeature;
  reason: AccessUnavailableReason;
}

/**
 * The resolved access of one user — exactly what the server enforces. One
 * pure resolver produces it for enforcement, capabilities and the admin
 * preview, so the preview never promises more than the server allows.
 */
export interface EffectiveAccess {
  basis: AccessBasis;
  /**
   * The roles that contributed, for the "my access" view (own data only):
   * `admin` → the admin role plus any matched custom roles; `role` → the
   * matched custom roles; `default` → the default role; `none` → [].
   */
  roles: AccessRoleRef[];
  /** Granted sources that are enabled agents, in registry order (CapabilitiesResponse.agents). The admin role's 'all' is expanded here. */
  sources: AgentSource[];
  /**
   * Effective switches, after the corrections: localChat is false without a
   * source, documents is false when localChat is not left. The server
   * enforces exactly these.
   */
  features: AccessRoleFeatures;
  /**
   * Features a contributing role grants that the corrections switched off.
   * The web app greys these out with an explanation instead of hiding them.
   * Empty when nothing was corrected.
   */
  unavailable: AccessUnavailableFeature[];
}

/* ---- policy 403 (every enforced route) ------------------------------ */

/**
 * `no_access_role`: the resolution gave basis 'none' (e.g. admitted via a
 * role that has since been deleted). `feature_not_granted`,
 * `source_not_granted`: the request needs something the user's effective
 * access lacks; the matching field of AccessDeniedBody names it. A
 * granted-but-unavailable feature (AccessUnavailableFeature) is
 * `feature_not_granted` too.
 */
export const ACCESS_DENIED_CODES = [
  'no_access_role',
  'feature_not_granted',
  'source_not_granted',
] as const;
export type AccessDeniedCode = (typeof ACCESS_DENIED_CODES)[number];

/**
 * Body of a policy 403. Streaming routes send it as JSON before any SSE
 * header, so the web app can read it from a non-2xx response. The message
 * names only what was asked for, never other roles or groups.
 */
export interface AccessDeniedBody {
  statusCode: 403;
  code: AccessDeniedCode;
  /** English fallback text; the web app shows its own text for `code`. */
  message: string;
  /** Set with `feature_not_granted`. */
  feature?: AccessFeature;
  /** Set with `source_not_granted`. */
  source?: AgentSource;
}

/* ---- admin API: /api/access-admin/** -------------------------------- */

/**
 * A role as the admin API returns it (GET /roles, GET /roles/:id).
 *
 * System roles:
 *   - `admin`: bound to the configured adminGroup, never to a
 *     stored group. `sources` is always 'all', every feature is on and it is
 *     always enabled. Nothing about it is editable.
 *   - `default`: everything but the binding is editable; always enabled;
 *     cannot be deleted.
 */
export interface AccessRole {
  /** uuid v4. */
  id: string;
  kind: AccessRoleKind;
  /**
   * Custom roles: the identity-provider group as entered (case kept, matched
   * case-insensitively). System roles: null — their groups come from config,
   * see AccessStatusResponse.adminGroup / requiredGroup.
   */
  groupName: string | null;
  label: string;
  /** '' when none. */
  description: string;
  /** False = ignored by resolution and admission. Custom roles only; always true on system roles. */
  enabled: boolean;
  /** 'all' on the admin role only (includes agents added later); otherwise distinct configured agents. */
  sources: AgentSource[] | 'all';
  features: AccessRoleFeatures;
  /** Optimistic-concurrency token, +1 on every write. Send it back in the PUT body. */
  version: number;
  /** Epoch ms. */
  createdAt: number;
  /** Epoch ms. */
  updatedAt: number;
  /** OIDC `sub` of the last writer, or 'system' for the seed. */
  updatedBy: string;
}

/** GET /roles — system roles first (admin, default), then custom roles by label (case-insensitive). */
export interface AccessRolesResponse {
  roles: AccessRole[];
}

/**
 * Body of POST /roles (creates a custom role) and PUT /roles/:id (full
 * replacement). The server trims groupName, label and description, then
 * enforces every rule below; the admin UI checks the same rules up front.
 * The first broken rule is a 400 AccessAdminErrorBody with
 * `field` set, e.g. "groupName" or "sources[1]".
 *
 * - groupName — custom: required, 1…ACCESS_GROUP_NAME_MAX_LENGTH chars,
 *   matches ACCESS_GROUP_NAME_PATTERN, starts with an access.roleGroupPrefixes
 *   entry, is neither requiredGroup nor adminGroup, and is unique (409
 *   `duplicate`); all compared case-insensitively. System roles: null.
 * - label — required, ≤ ACCESS_LABEL_MAX_LENGTH chars, unique across all
 *   roles, case-insensitive (409 `duplicate`).
 * - description — ≤ ACCESS_DESCRIPTION_MAX_LENGTH chars; '' allowed.
 * - sources — distinct entries of AccessStatusResponse.agents, plus any
 *   source the stored role already holds whose agent is not enabled (any
 *   more): such a grant may stay, but cannot be added. At least one enabled
 *   agent when features.localChat is true. 'all' is valid only for, and
 *   required on, the admin role.
 * - features — both keys.
 * - admin role — any difference from the stored role is 400 `immutable`.
 * - default role — enabled must stay true.
 * - version — PUT: required, the AccessRole.version the edit started from; a
 *   stale one is 409 `version_conflict`. POST: must be absent.
 */
export interface UpsertAccessRoleRequest {
  groupName: string | null;
  label: string;
  description: string;
  enabled: boolean;
  sources: AgentSource[] | 'all';
  features: AccessRoleFeatures;
  version?: number;
}

/**
 * Non-blocking remarks after a save or an import:
 *   - `relogin_required`: the group binding is new or changed; users who are
 *     signed in now get the role only after signing in again (≤ 8 h).
 */
export type AccessRoleNoticeCode = 'relogin_required';

export interface AccessRoleNotice {
  code: AccessRoleNoticeCode;
  /** Set in import results: the role the notice is about. */
  roleLabel?: string;
}

/**
 * Answer of POST /roles (201) and PUT /roles/:id (200). DELETE /roles/:id
 * answers 204; on a system role it is 400 `system_role`.
 */
export interface AccessRoleSaveResponse {
  role: AccessRole;
  notices: AccessRoleNotice[];
}

/**
 * Body of POST /preview: "what would a user with these
 * memberships get?". Everything is optional; an empty body describes a user
 * in no relevant group.
 */
export interface AccessPreviewRequest {
  /** Custom-role ids from GET /roles: simulate membership of each role's group. System roles go via the flags below. */
  roleIds?: string[];
  /** Free group names, matched case-insensitively as at login. */
  groups?: string[];
  /** Member of the configured requiredGroup. */
  inRequiredGroup?: boolean;
  /** Member of the configured adminGroup. */
  inAdminGroup?: boolean;
}

/**
 * The gate that lets a user in, first match wins: `admin_group`, then
 * `required_group`, then `role` (the latter only under admission
 * requiredGroupOrRole).
 */
export type AccessAdmittedVia = 'admin_group' | 'required_group' | 'role';

/** Which roles grant a source. */
export interface AccessProvenanceSource {
  source: AgentSource;
  grantedBy: AccessRoleRef[];
}

/** Which roles grant a feature (listed even when the feature is in `unavailable`). */
export interface AccessProvenanceFeature {
  feature: AccessFeature;
  grantedBy: AccessRoleRef[];
}

/** A grant from a contributing role that the resolver dropped, with the reason. */
export interface AccessIgnoredGrant {
  kind: 'source';
  /** A string, not an AgentSource: it can be an agent that no longer exists. */
  source: string;
  reason: 'not_configured';
  grantedBy: AccessRoleRef[];
}

/** Per part of the effective access: which role supplies it. */
export interface AccessProvenance {
  sources: AccessProvenanceSource[];
  features: AccessProvenanceFeature[];
  ignored: AccessIgnoredGrant[];
}

/** Answer of POST /preview. Computed by the same resolver as enforcement, also while access.enabled is false. */
export interface AccessPreviewResponse {
  /** Whether the login gate under the configured access.admission would let this user in. */
  admitted: boolean;
  /** Null when not admitted. */
  admittedVia: AccessAdmittedVia | null;
  /** What enforcement would apply. When `admitted` is false: basis 'none' with nothing granted. */
  access: EffectiveAccess;
  /** Empty lists when not admitted. */
  provenance: AccessProvenance;
  /** Request groups that match no active custom role and are neither requiredGroup nor adminGroup — a typo hint. */
  unmatchedGroups: string[];
}

/**
 * GET /status: the config side of access control plus the live policy
 * version. The admin pages show a banner while `enabled` is false.
 */
export interface AccessStatusResponse {
  /** config access.enabled. */
  enabled: boolean;
  admission: AccessAdmission;
  roleGroupPrefixes: string[];
  /** The enabled agents, in registry order (CapabilitiesResponse.agents): the only sources a role can grant. */
  agents: AgentSource[];
  /** The configured requiredGroup; null when SSO is off. */
  requiredGroup: string | null;
  /** The configured adminGroup; null when not configured. */
  adminGroup: string | null;
  /** config access.sessionsNotBefore as ISO-8601 UTC, or null. */
  sessionsNotBefore: string | null;
  /** In-memory counter, +1 on every policy write since the API started. */
  policyVersion: number;
}

/* ---- audit log (GET /audit) ----------------------------------------- */

export type AccessAuditAction =
  'role.created' | 'role.updated' | 'role.deleted' | 'import.applied' | 'seed';

export interface AccessAuditEntryBase {
  id: string;
  /** Epoch ms; the UI shows it in the viewer's time zone. */
  createdAt: number;
  /** OIDC `sub`, or 'system' for the seed. */
  actorSub: string;
  /** preferred_username; '' for the seed. */
  actorName: string;
  /** Role id; '' for an import. */
  targetId: string;
  /** Role label at the time; '' for an import. */
  targetLabel: string;
  requestId: string;
}

/**
 * One append-only audit row, discriminated on `targetType`. `before`/`after`
 * are full snapshots; the UI derives the per-field diff client-side. Never
 * contains question or answer text.
 */
export type AccessAuditEntry =
  | (AccessAuditEntryBase & {
      targetType: 'role';
      action: 'role.created' | 'role.updated' | 'role.deleted' | 'seed';
      /** Null for role.created and seed. */
      before: AccessRole | null;
      /** Null for role.deleted. */
      after: AccessRole | null;
    })
  | (AccessAuditEntryBase & {
      targetType: 'import';
      action: 'import.applied';
      before: AccessPolicyData;
      after: AccessPolicyData;
    });

/** Query of GET /audit. */
export interface AccessAuditQuery {
  /** `nextCursor` of the previous page; omit for the newest page. */
  cursor?: string;
  /** 1…ACCESS_AUDIT_PAGE_MAX; default ACCESS_AUDIT_PAGE_SIZE. */
  limit?: number;
  /** Only rows about this role (targetType 'role'). */
  roleId?: string;
}

/** Answer of GET /audit, newest first. */
export interface AccessAuditPage {
  entries: AccessAuditEntry[];
  /** Opaque; pass as `cursor` for the next, older page. Null on the last page. */
  nextCursor: string | null;
}

/* ---- export / import (GET /export, POST /import) ------------------- */

/** A role in an export: the stored fields without id and bookkeeping, so exports diff cleanly. */
export interface AccessExportRole {
  kind: AccessRoleKind;
  groupName: string | null;
  label: string;
  description: string;
  enabled: boolean;
  sources: AgentSource[] | 'all';
  features: AccessRoleFeatures;
}

/** The whole policy: roles (admin, default, then custom by groupName, case-insensitive). */
export interface AccessPolicyData {
  roles: AccessExportRole[];
}

/** The export format: the roles of the policy. */
export interface AccessExportV1 extends AccessPolicyData {
  schemaVersion: 1;
  /** ISO-8601 UTC. */
  exportedAt: string;
}

/** Answer of GET /export and the `data` of POST /import. */
export type AccessExport = AccessExportV1;

/**
 * Body of POST /import (at most ACCESS_IMPORT_MAX_BYTES, else 413
 * `too_large`; strict schema: an unknown key at any level is 400 `invalid`).
 * An import REPLACES the policy:
 *   - system roles are matched on `kind`; `data` needs exactly one admin and
 *     one default role. The admin role must not differ (400 `immutable`
 *     otherwise);
 *   - custom roles are matched on groupName (case-insensitive): a match is
 *     updated in place (id kept, version +1), a new one is created, and a
 *     stored custom role missing from `data` is deleted.
 * Every role must pass the UpsertAccessRoleRequest rules. `dryRun: true`
 * writes nothing; `dryRun: false` applies everything in one transaction with
 * one `import.applied` audit row.
 */
export interface AccessImportRequest {
  dryRun: boolean;
  data: AccessExport;
}

/** A role the import changes. `before`/`after` feed the same diff formatter as the audit log. */
export interface AccessImportRoleChange {
  change: 'create' | 'update' | 'delete';
  kind: AccessRoleKind;
  /** The label after the import; for a delete, the current one. */
  label: string;
  /** Null for a create. */
  before: AccessExportRole | null;
  /** Null for a delete. */
  after: AccessExportRole | null;
}

/** Answer of POST /import, for a dry run and for an apply alike. */
export interface AccessImportResult {
  dryRun: boolean;
  /** Only roles that change; empty = nothing to do. */
  roles: AccessImportRoleChange[];
  unchangedRoles: number;
  notices: AccessRoleNotice[];
  /** Apply only: id of the `import.applied` audit row. Null on a dry run or when nothing changed. */
  auditId: string | null;
}

/**
 * Error codes of the admin API:
 *   - `invalid` (400): a validation rule failed, `field` names it;
 *   - `immutable` (400): a fixed part of a system role would change;
 *   - `duplicate` (409): group name or label already in use, `field` says which;
 *   - `version_conflict` (409): the role changed since it was loaded; reload it;
 *   - `not_found` (404): unknown role id;
 *   - `system_role` (400): DELETE on the admin or default role;
 *   - `too_many_roles` (400): POST beyond ACCESS_MAX_CUSTOM_ROLES;
 *   - `too_large` (413): import body above ACCESS_IMPORT_MAX_BYTES.
 */
export type AccessAdminErrorCode =
  | 'invalid'
  | 'immutable'
  | 'duplicate'
  | 'version_conflict'
  | 'not_found'
  | 'system_role'
  | 'too_many_roles'
  | 'too_large';

/** Error body of /api/access-admin/**. A non-admin gets the RoleGuard's plain 403 instead. */
export interface AccessAdminErrorBody {
  statusCode: number;
  code: AccessAdminErrorCode;
  /** English, admin-facing fallback; `code` and `field` identify the rule. */
  message: string;
  /** Dotted path of the offending field, e.g. "groupName" or "roles[3].sources[0]". */
  field?: string;
}

// ---------------------------------------------------------------------------
// Error bodies of the other routes (ask, chat, threads, documents, media,
// projects).
// ---------------------------------------------------------------------------

/**
 * Codes of `ApiErrorBody`:
 *   - `invalid_request` (400): a request field is missing or malformed;
 *     `field` names it (POST /api/ask, POST /api/chat/stream, /api/threads,
 *     and PROJECT_NAME_CONFLICT_PARAM or PROJECT_REPLACE_IDS_PARAM on
 *     POST /api/projects/:pid/documents);
 *   - `thread_not_found` (404): unknown thread id, or a thread of another user;
 *   - `access_policy_unavailable` (503): the role policy cannot be read;
 *   - `fusion_unavailable` (503): POST /api/ask while the fusion service cannot
 *     answer: it is still starting, restarting, or not running, or its
 *     inference server is not ready;
 *   - `fusion_context_overflow` (502): POST /api/ask whose question draws on
 *     more text than the answer model's context holds (#318);
 *   - `fusion_failed` (502): POST /api/ask whose answer model failed or timed
 *     out, so there is no answer (never an empty one);
 *   - `fusion_busy` (429): POST /api/ask while too many questions wait for the
 *     answer model (#300); `Retry-After` says when to try again;
 *   - `document_tool_missing` (400): POST /api/documents/extract without `tool_id`;
 *   - `document_file_missing` (400): no file, or an empty one;
 *   - `document_too_large` (413): above documentTools.maxFileSizeMb;
 *   - `document_type_not_allowed` (415): MIME type not in documentTools.allowedMimeTypes;
 *   - `document_content_mismatch` (415): the leading bytes do not match the MIME type;
 *   - `document_job_id_invalid` (400): the job id is not a UUIDv4;
 *   - `document_service_unavailable` (503): the document-tools service is unreachable;
 *   - `document_service_rejected` (4xx, status passed through): the service refused
 *     the request, e.g. an unknown tool or job; `message` carries its reason;
 *   - `document_service_error` (502): the service failed;
 *   - `media_invalid_request` (400): unknown media source or malformed media id;
 *   - `media_not_found` (404): the agent has no image with this id;
 *   - `media_source_unavailable` (502): the agent is unreachable;
 *   - `media_source_rejected` (502): the agent answered with something that is
 *     not a valid image;
 *   - `projects_disabled` (404): any /api/projects route while
 *     `projects.enabled` is false in polder.yaml;
 *   - `project_not_found` (404): unknown project id, or a project of another
 *     user (also for `projectId` on POST /api/ask and /api/chat/stream, and
 *     for GET /api/projects/conversations/:threadId while the chat has no
 *     files); also the hidden project of a chat (#413) as `projectId` and on
 *     PATCH and DELETE /api/projects/:pid;
 *   - `project_document_not_found` (404): unknown document id in this project;
 *   - `project_name_invalid` (400): the trimmed name is empty, longer than
 *     PROJECT_NAME_MAX_LENGTH, or does not match PROJECT_NAME_PATTERN;
 *   - `project_sources_conflict` (400): an ask or chat request with both
 *     `projectId` and `sources`;
 *   - `project_limit_reached` (409): the user already has
 *     `projects.maxProjectsPerUser` projects (the personal inbox and the
 *     hidden projects that hold the files of a chat, #413, do not count);
 *   - `project_inbox_rename_refused` (409): PATCH /api/projects/:pid on the
 *     caller's personal inbox (Project.inbox, ADR 0020); the web app names
 *     the inbox in its own language;
 *   - `project_document_limit_reached` (409): the project already holds
 *     `projects.maxDocumentsPerProject` documents;
 *   - `project_storage_limit_reached` (409): the upload would take the user's
 *     documents above `projects.maxBytesPerUser`;
 *   - `project_document_name_conflict` (409): the project already holds a
 *     document with the upload's name and different content, and the upload
 *     did not say what to do (PROJECT_NAME_CONFLICT_PARAM), or named other
 *     documents to replace (PROJECT_REPLACE_IDS_PARAM); nothing was stored.
 *     The body is a ProjectDocumentNameConflictBody;
 *   - `project_file_missing` (400): no file, or an empty one;
 *   - `project_file_too_large` (413): above the `projects.maxFileSizeMb`
 *     setting (AppSettings.projects);
 *   - `project_type_not_allowed` (415): the file name's extension is not in
 *     `projects.allowedExtensions`;
 *   - `project_content_mismatch` (415): the leading bytes do not match the
 *     extension;
 *   - `project_agent_unavailable` (503): the filesystem agent is unreachable
 *     or does not serve projects; nothing was changed;
 *   - `project_agent_error` (502): the filesystem agent failed or answered
 *     with something unexpected;
 *   - `upload_not_found` (404): unknown upload id on /api/uploads/:id, or an
 *     upload of another user;
 *   - `upload_target_forbidden` (403): /api/uploads for a user who is not an
 *     administrator (ADR 0020);
 *   - `upload_target_unavailable` (503): the filesystem agent has no
 *     documents folder it can write to (no reachable first root, or its
 *     `uploads.subfolder` is a link, outside the root, or read-only), or
 *     writing the file there failed (disk full, no permission); try again
 *     after the folder is fixed;
 *   - `upload_target_network_share` (409): the first folder of the index is
 *     on a network share, where the filesystem agent never writes uploads (on
 *     Windows; #251). Permanent: copy the file there by hand, or add it to a
 *     chat or a project instead;
 *   - `upload_changed` (409): DELETE /api/uploads/:id while the file in the
 *     documents folder no longer has the uploaded content; it is not deleted;
 *   - `upload_file_too_small` (422): POST /api/uploads with a file below the
 *     filesystem agent's `parsers.min_file_size_bytes`, which the index run
 *     would skip; nothing was written;
 *   - `upload_busy` (503): an upload to /api/projects/:pid/documents,
 *     /api/uploads, /api/incognito/sessions/:sid/uploads or
 *     /api/documents/extract while the uploads in flight already hold the
 *     gateway's memory budget for them (`projects.maxUploadMemoryMb`), or the
 *     caller's uploads already hold half of it; nothing was read or stored,
 *     try again in a moment. On those routes a request without a
 *     Content-Length is 411 `invalid_request`, and one whose Content-Length
 *     is far above the size cap is 413 before the body is read
 *     (`project_file_too_large`, on /api/documents/extract
 *     `document_too_large`). A body that does not arrive within
 *     `projects.uploadTimeoutMs` is cut off without an answer;
 *   - `incognito_disabled` (404): any /api/incognito route while
 *     `incognito.enabled` or `projects.enabled` is false (ADR 0020);
 *   - `incognito_session_not_found` (404): an unknown or ended incognito
 *     session, or a session of another user;
 *   - `incognito_session_limit_reached` (503): the gateway already holds
 *     `incognito.maxSessions` sessions; try again later;
 *   - `incognito_session_starting` (409): a session start of the same user
 *     is still on its way (another tab started one at the same moment);
 *     nothing was created, try again once it is done;
 *   - `incognito_storage_limit_reached` (409): the upload would take the
 *     session above `incognito.maxBytes`; nothing was stored;
 *   - `calculation_requires_project` (400): POST /api/chat/stream with
 *     `mode: 'calculate'` and no `projectId`; `field` is `mode`;
 *   - `calculation_unavailable` (409): POST /api/chat/stream with
 *     `mode: 'calculate'` while the filesystem agent does not calculate
 *     (`projects.calculation.enabled` off, no local model, or the agent not
 *     reachable); never answered as an ordinary question instead;
 *   - `calculation_busy` (429): POST /api/chat/stream with `mode: 'calculate'`
 *     while another calculation runs (one at a time); `Retry-After` says when
 *     to try again;
 *   - `source_pick_unavailable` (409): a picked source (AskRequest.picks) has
 *     nothing to search, such as `conversation` in a chat without files;
 *     never answered from the other sources instead; `field` is `picks`;
 *   - `feedback_disabled` (404): any feedback route while feedback is off
 *     (CapabilitiesResponse.feedback absent), except the DELETE of the
 *     user's own rating;
 *   - `feedback_message_not_found` (404): feedback on an unknown message, a
 *     message of another user, or one that is not an answer.
 *     The file checks of POST /api/uploads answer with the `project_file_*`,
 *     `project_type_not_allowed`, `project_content_mismatch` and
 *     `project_agent_*` codes, as on /api/projects.
 *
 * Multer's own 413 for an upload above the size cap carries no code; treat a
 * 413 without one as `document_too_large` on /api/documents and as
 * `project_file_too_large` on /api/projects and /api/uploads.
 */
export const API_ERROR_CODES = [
  'invalid_request',
  'thread_not_found',
  'access_policy_unavailable',
  'fusion_unavailable',
  'fusion_context_overflow',
  'fusion_failed',
  'fusion_busy',
  'document_tool_missing',
  'document_file_missing',
  'document_too_large',
  'document_type_not_allowed',
  'document_content_mismatch',
  'document_job_id_invalid',
  'document_service_unavailable',
  'document_service_rejected',
  'document_service_error',
  'media_invalid_request',
  'media_not_found',
  'media_source_unavailable',
  'media_source_rejected',
  'projects_disabled',
  'project_not_found',
  'project_document_not_found',
  'project_name_invalid',
  'project_sources_conflict',
  'project_limit_reached',
  'project_inbox_rename_refused',
  'project_document_limit_reached',
  'project_storage_limit_reached',
  'project_document_name_conflict',
  'project_file_missing',
  'project_file_too_large',
  'project_type_not_allowed',
  'project_content_mismatch',
  'project_agent_unavailable',
  'project_agent_error',
  'upload_not_found',
  'upload_target_forbidden',
  'upload_target_unavailable',
  'upload_target_network_share',
  'upload_changed',
  'upload_file_too_small',
  'upload_busy',
  'incognito_disabled',
  'incognito_session_not_found',
  'incognito_session_limit_reached',
  'incognito_session_starting',
  'incognito_storage_limit_reached',
  'calculation_requires_project',
  'calculation_unavailable',
  'calculation_busy',
  'source_pick_unavailable',
  'feedback_disabled',
  'feedback_message_not_found',
] as const;
export type ApiErrorCode = (typeof API_ERROR_CODES)[number];

/** Error body of the routes above. The web app shows its own text for `code`. */
export interface ApiErrorBody {
  statusCode: number;
  code: ApiErrorCode;
  /** English fallback text. */
  message: string;
  /** The offending request field, when one is to blame. */
  field?: string;
}

// ---------------------------------------------------------------------------
// Commands in the chat box (#480): `@` picks a source, `/` starts an action.
// ---------------------------------------------------------------------------

/** A text in every language of the web app. */
export type LocalizedText = Record<AppLanguage, string>;

/** `source` is typed with `@` and ends up in AskRequest.picks; `action` is typed with `/`. */
export const COMMAND_KINDS = ['source', 'action'] as const;
export type CommandKind = (typeof COMMAND_KINDS)[number];

/**
 * Why a command cannot be used now:
 *   - `role`: the user's role does not grant it;
 *   - `agent_unavailable`: the agent does not answer (a warning: the user may
 *     still pick it);
 *   - `model_unavailable`: the answer model is not loaded (a warning as well);
 *   - `projects_off`, `calculation_off`, `incognito_off`: switched off, or not
 *     available on this installation;
 *   - `single_user_only`: works only without sign-in (OIDC).
 */
export const COMMAND_UNAVAILABLE_REASONS = [
  'role',
  'agent_unavailable',
  'model_unavailable',
  'projects_off',
  'calculation_off',
  'incognito_off',
  'single_user_only',
] as const;
export type CommandUnavailableReason = (typeof COMMAND_UNAVAILABLE_REASONS)[number];

/** One entry of the menus and of `/help`. */
export interface CommandInfo {
  /** Stable id: a SourcePick for a `source`, the action's own id for an `action`. */
  id: string;
  kind: CommandKind;
  /** The name to type after the prefix, without the prefix. */
  names: LocalizedText;
  /** Other names that work too, without the prefix. */
  aliases: Record<AppLanguage, string[]>;
  description: LocalizedText;
  /** A complete example line, with the prefix. */
  example: LocalizedText;
  /** A UX hint, like every capability: the gateway checks each request again. */
  available: boolean;
  /** Present when `available` is false. */
  reason?: CommandUnavailableReason;
}

/** Answer of GET /api/commands: the commands for THIS user, sent with `Cache-Control: no-store`. */
export interface CommandsResponse {
  commands: CommandInfo[];
}

// ---------------------------------------------------------------------------
// Feedback on answers (#299): off by default, and it never leaves the machine.
// ---------------------------------------------------------------------------

export const FEEDBACK_RATINGS = ['up', 'down'] as const;
export type FeedbackRating = (typeof FEEDBACK_RATINGS)[number];

export const FEEDBACK_REASONS = [
  'wrong',
  'incomplete',
  'wrong_source',
  'no_answer',
  'other',
] as const;
export type FeedbackReason = (typeof FEEDBACK_REASONS)[number];

/** The caller's rating of one stored answer. No free text. */
export interface MessageFeedback {
  rating: FeedbackRating;
  reason?: FeedbackReason;
  /**
   * True when the user chose to share the question and the cited titles with
   * the administrators: a choice of its own, never implied by the rating.
   */
  shared: boolean;
  /**
   * In answers of the gateway only: exactly what an administrator sees next to the rating once it
   * is shared, for the user to read first. Absent when the answer cannot be shared: it came from
   * a project or from a chat with files, or the gateway does not know its origin.
   */
  preview?: FeedbackPreview;
}

/** What sharing a rating gives away. */
export interface FeedbackPreview {
  question: string;
  /** Titles of the documents the answer cited. */
  citedTitles: string[];
}

/** Body of PUT /api/threads/:id/messages/:mid/feedback. */
export type MessageFeedbackRequest = Omit<MessageFeedback, 'preview'>;

/** A shared rating as an administrator sees it: no user id and no answer text. */
export interface FeedbackItem {
  id: string;
  rating: FeedbackRating;
  reason?: FeedbackReason;
  question: string;
  /** Titles of the documents the answer cited. */
  citedTitles: string[];
  /** The agents those documents came from. */
  sources: AgentSource[];
  /**
   * ISO 8601 date and time, always midnight UTC: the day only, so that the list does not say
   * when the user was there (the request log can, see ADR 0031).
   */
  createdAt: string;
}

/**
 * One page of GET /api/feedback (admin only): shared ratings only, the newest day first. The order
 * within a day is random, so that it does not say who came first.
 */
export interface FeedbackListResponse {
  items: FeedbackItem[];
  /** Opaque; pass as `?cursor=` for the next, older page. Null on the last page. */
  nextCursor: string | null;
}

/** One question of an evaluation set, in the format tools/eval_citations.py reads. */
export interface EvalQuestion {
  id: string;
  question: string;
  /** Titles or paths a good answer cites; never together with `expect` `abstain`. */
  expected?: string[];
  /** `answer` when absent. */
  expect?: 'answer' | 'abstain';
  /**
   * The only agents to search, when the user picked them for the question (AskRequest.picks);
   * absent: every granted one, as the question was asked.
   */
  sources?: AgentSource[];
}

/**
 * Body of POST /api/feedback/export (admin only): per FeedbackItem.id what the
 * administrator expects of the answer. The question comes from the stored item.
 */
export interface FeedbackExportRequest {
  items: Pick<EvalQuestion, 'id' | 'expected' | 'expect'>[];
}

/** Answer of POST /api/feedback/export: a question set for tools/eval_citations.py. */
export interface FeedbackExport {
  questions: EvalQuestion[];
}

// ---------------------------------------------------------------------------
// Runtime settings (ADR 0011): values an admin changes in the web app without
// a restart. Stored in the gateway database as overrides; the effective value
// is the override, else polder.yaml, else the code default. `settings.locked`
// in polder.yaml makes them read-only (409 `locked`).
// ---------------------------------------------------------------------------

/** Every key GET/PUT /api/settings knows, as stored in the `app_settings` table. */
export const APP_SETTING_KEYS = [
  'branding.productName',
  'branding.colors.light.accent',
  'branding.colors.light.secondary',
  'branding.colors.dark.accent',
  'branding.colors.dark.secondary',
  'branding.mascot',
  'assistant.name',
  'assistant.gender',
  'language',
  'projects.maxFileSizeMb',
  'feedback.enabled',
] as const;
export type AppSettingKey = (typeof APP_SETTING_KEYS)[number];

/** Languages of the gateway's own answers. */
export const APP_LANGUAGES = ['en', 'nl'] as const;
export type AppLanguage = (typeof APP_LANGUAGES)[number];

/** The assistant's gender; never part of a prompt, texts use the name. */
export const ASSISTANT_GENDERS = ['female', 'male', 'neutral'] as const;
export type AssistantGender = (typeof ASSISTANT_GENDERS)[number];

/** Brand colors of one theme, each `#rrggbb`. */
export interface BrandingColors {
  accent: string;
  secondary: string;
}

/** The effective runtime settings, nested by key. */
export interface AppSettings {
  branding: {
    productName: string;
    colors: { light: BrandingColors; dark: BrandingColors };
    /**
     * Whether the web app shows the cow on the start screen. Only on or off: her looks are
     * fixed and take no brand color. Sent as `'true'` or `'false'` in AppSettingsUpdate.
     */
    mascot: boolean;
  };
  assistant: { name: string; gender: AssistantGender };
  language: AppLanguage;
  /**
   * The largest file a user may upload, in MiB: one value for the gateway's
   * check and the filesystem agent's (ProjectsCapability.maxFileSizeMb). Whole
   * MiB from 1 to PROJECT_MAX_FILE_SIZE_MB_CEILING when saved here; polder.yaml
   * may hold a fraction. Sent as a decimal string in AppSettingsUpdate, like
   * every other key.
   */
  projects: { maxFileSizeMb: number };
  /**
   * Whether users may rate answers (#299, CapabilitiesResponse.feedback). Sent as `'true'` or
   * `'false'` in AppSettingsUpdate.
   */
  feedback: { enabled: boolean };
}

/** Answer of GET and PUT /api/settings (admin only). */
export interface AppSettingsResponse {
  /** The effective values. */
  settings: AppSettings;
  /** Keys with a stored override; the rest comes from polder.yaml or the code default. */
  overridden: AppSettingKey[];
  /** `settings.locked` in polder.yaml: every PUT answers 409 `locked`. */
  locked: boolean;
  /** The uploaded logo's asset id (ADR 0012); absent while the default logo applies. */
  logoId?: string;
}

/**
 * Body of PUT /api/settings: a partial update by key. A string sets the
 * override, `null` removes it (back to polder.yaml). Keys not in the body
 * stay as they are; an unknown key is a 400.
 */
export type AppSettingsUpdate = Partial<Record<AppSettingKey, string | null>>;

/**
 * Codes of the settings API's own errors:
 *   - `invalid`: a PUT value breaks its key's rule (`fieldErrors` per key);
 *   - `locked`: `settings.locked` in polder.yaml;
 *   - `invalid_logo`: POST /api/settings/logo got a file set that is not the
 *     expected PNGs (`fieldErrors` per LogoVariant, or none for the request as
 *     a whole).
 */
export const SETTINGS_ERROR_CODES = ['invalid', 'locked', 'invalid_logo'] as const;
export type SettingsErrorCode = (typeof SETTINGS_ERROR_CODES)[number];

/**
 * Error body of PUT /api/settings and POST/DELETE /api/settings/logo: 400 `invalid` or
 * `invalid_logo` (with `fieldErrors`), or 409 `locked`.
 */
export interface SettingsErrorBody {
  statusCode: 400 | 409;
  error: string;
  code: SettingsErrorCode;
  /** English fallback text. */
  message: string;
  /** Per key, an English reason; present on `invalid`. */
  fieldErrors?: Record<string, string>;
}

/**
 * Answer of the public GET /api/branding: only what any visitor may see,
 * for the web app's start-up (product name, colors, the assistant's name).
 */
export interface BrandingResponse {
  productName: string;
  colors: { light: BrandingColors; dark: BrandingColors };
  assistantName: string;
  /** `branding.mascot`; a gateway that predates it omits it, which reads as true. */
  mascot?: boolean;
  /**
   * The uploaded logo's asset id, 32 lower-case hex digits; absent while the
   * default logo applies. Its files are at
   * `/api/branding/assets/<logoId>/<variant>.png` (LOGO_VARIANTS).
   */
  logoId?: string;
}

/**
 * The PNG files of an uploaded logo (ADR 0012), each a multipart field of
 * POST /api/settings/logo and a file of GET /api/branding/assets/<id>/<variant>.png.
 * One logo serves both themes.
 */
export const LOGO_VARIANTS = [
  'logo',
  'favicon-16',
  'favicon-32',
  'apple-touch-icon',
  'icon-192',
  'icon-512',
  'icon-maskable-512',
] as const;
export type LogoVariant = (typeof LOGO_VARIANTS)[number];

/**
 * The pixel size of each square variant (width = height). `logo` is the only
 * free-form one: any aspect ratio, its longest side at most LOGO_MAX_SIDE.
 */
export const LOGO_ICON_SIZES: Readonly<Record<Exclude<LogoVariant, 'logo'>, number>> = {
  'favicon-16': 16,
  'favicon-32': 32,
  'apple-touch-icon': 180,
  'icon-192': 192,
  'icon-512': 512,
  'icon-maskable-512': 512,
};

/** Longest side of the `logo` variant, in pixels. */
export const LOGO_MAX_SIDE = 1024;

/** An asset id: what `logoId` holds and the asset URL names. */
export const LOGO_ID_PATTERN = /^[0-9a-f]{32}$/;

// --- Agent HTTP contract v1 -------------------------------------------------------------
// See ADR 0025 (proposed) and docs/contracts/agent-api.openapi.yaml. The wire is snake_case;
// polder_sdk.agent_contract checks the same shapes in Python. Values in these shapes come from
// documents: data, never markup or instructions.

/**
 * Every capability an agent may declare in its `agent.yaml` manifest (ADR 0025, "The manifest").
 * HTTP: `search` (required), `ask`, `media`, `index-status`, `topics`, `admin`; gateway-only: `projects`,
 * `uploads`, `ephemeral`; not HTTP: `ingest`. A later minor version may add capabilities, so a
 * consumer ignores a manifest value it does not know instead of rejecting the manifest.
 */
export const AGENT_CAPABILITIES = [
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
] as const;

/** What an agent can do, as declared in its `agent.yaml` manifest. */
export type AgentCapability = (typeof AGENT_CAPABILITIES)[number];

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

/**
 * Who may see a document in its source system (ADR 0025): an allow-list. A user in `users`, or
 * a member of a group in `groups`, may see it; two empty lists mean nobody may. Names are those
 * of the source system. Filtering by them is #289; until then nothing filters.
 */
export interface AgentDocumentAccess {
  users: string[];
  groups: string[];
}

/**
 * The document an agent hit came from (ADR 0025, schema `Document` in
 * docs/contracts/agent-api.openapi.yaml; `polder_sdk.document.Document` in Python). Named
 * `AgentDocument` because `Document` is the DOM type. snake_case: this is the agent wire shape.
 *
 * Every field is present; `null` means the source does not record it. Values come from
 * documents: data, never markup or instructions. Check the scheme of `source_url` before
 * rendering it as a link.
 */
export interface AgentDocument {
  /** Stable within the agent; opaque to everyone else. Non-empty. */
  id: string;
  title: string;
  /** http(s) or file URI, or the UNC or drive path the filesystem agent's links select. */
  source_url: string | null;
  /** Human-readable location: a file path, a space and page title, an issue key. */
  path: string | null;
  /** The creator or reporter, as the source system records it. */
  author: string | null;
  /** RFC 3339 date-time with an offset, for example `2026-03-01T09:30:00Z`. */
  created_at: string | null;
  /** Same format as `created_at`. */
  modified_at: string | null;
  /** `null`: the source records no access list, and the gateway's per-source rule applies. */
  access: AgentDocumentAccess | null;
}

/**
 * RFC 3339 date-time with a time and an offset, uppercase `T` and `Z`. Matches the same strings
 * as `Timestamp` in the OpenAPI description and as polder_sdk.document (groups added here).
 */
export const AGENT_TIMESTAMP_PATTERN =
  /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(\.\d+)?(Z|[+-](\d{2}):(\d{2}))$/;

/** True for a string that matches AGENT_TIMESTAMP_PATTERN and names a real moment. */
export function isAgentTimestamp(value: unknown): value is string {
  if (typeof value !== 'string') return false;
  const match = AGENT_TIMESTAMP_PATTERN.exec(value);
  if (!match) return false;
  const [year, month, day, hour, minute, second] = match.slice(1, 7).map(Number) as [
    number,
    number,
    number,
    number,
    number,
    number,
  ];
  // Date.parse accepts 2026-02-30; the Python side does not, so check the calendar here.
  const daysInMonth = new Date(Date.UTC(year, month, 0)).getUTCDate();
  const offsetOk = match[9] === undefined || (Number(match[9]) <= 23 && Number(match[10]) <= 59);
  return (
    month >= 1 &&
    month <= 12 &&
    day >= 1 &&
    day <= daysInMonth &&
    hour <= 23 &&
    minute <= 59 &&
    second <= 59 &&
    offsetOk
  );
}

function isNameList(value: unknown): value is string[] {
  return Array.isArray(value) && value.every((v) => typeof v === 'string' && v.length > 0);
}

/** Runtime guard for an untrusted `access` value (not null). */
export function isAgentDocumentAccess(value: unknown): value is AgentDocumentAccess {
  return isRecord(value) && isNameList(value['users']) && isNameList(value['groups']);
}

/**
 * Runtime guard for an untrusted agent document. Every contract key must be present; keys a
 * later minor version adds are allowed.
 */
export function isAgentDocument(value: unknown): value is AgentDocument {
  if (!isRecord(value)) return false;
  const nullableString = (key: string): boolean =>
    key in value && (value[key] === null || typeof value[key] === 'string');
  const nullableTimestamp = (key: string): boolean =>
    key in value && (value[key] === null || isAgentTimestamp(value[key]));
  return (
    typeof value['id'] === 'string' &&
    value['id'].length > 0 &&
    typeof value['title'] === 'string' &&
    nullableString('source_url') &&
    nullableString('path') &&
    nullableString('author') &&
    nullableTimestamp('created_at') &&
    nullableTimestamp('modified_at') &&
    'access' in value &&
    (value['access'] === null || isAgentDocumentAccess(value['access']))
  );
}

/** A media id: the sha256 of the image bytes, as 64 lowercase hex digits. */
export const AGENT_MEDIA_ID_PATTERN = /^[a-f0-9]{64}$/;

/** A contract version, `MAJOR.MINOR` (for example `1.0`). */
export const AGENT_CONTRACT_PATTERN = /^[0-9]+\.[0-9]+$/;

/** An image from the document a hit came from (schema `SearchImage`). */
export interface AgentSearchImage {
  /** Matches AGENT_MEDIA_ID_PATTERN; served by `GET /v1/media/{media_id}`. */
  media_id: string;
  file_name?: string | null;
  mime?: string | null;
  /** A short description, such as an OCR excerpt. */
  caption?: string | null;
  /** Pixels, at least 1. */
  width?: number | null;
  height?: number | null;
  /** A link to the image in its source system; check its scheme before rendering it. */
  source_url?: string | null;
}

/** An agent-specific value in `extra`: a JSON scalar. */
export type AgentSearchHitExtraValue = string | number | boolean | null;

/** One retrieved chunk with the document it came from (schema `SearchHit`). */
export interface AgentSearchHit {
  /** 1-based rank in the response; the `[n]` of a citation. */
  n: number;
  /** Higher is more relevant. Comparable only within one agent. */
  score: number;
  /** The chunk text. */
  text: string;
  /** Position of the chunk within its document, from 0. */
  chunk_index: number;
  /** The shard the hit came from, in the unit the manifest's `shard_unit` names. */
  shard: string;
  document: AgentDocument;
  /** Always present; empty when the document has no images. */
  images: AgentSearchImage[];
  /** Always present; empty when the agent has nothing to add (issue_key, space_key, ...). */
  extra: Record<string, AgentSearchHitExtraValue>;
}

/**
 * A period or file type an agent read from the question and searched with (schema
 * `QuestionFilter`). Dates are `YYYY-MM-DD`, both inclusive; `null` is an open end.
 */
export interface AgentQuestionFilter {
  /** False when the filter would have left no hits: the hits are then unfiltered. */
  applied: boolean;
  date_from: string | null;
  date_to: string | null;
  /** Extensions, lowercase without the dot; empty for every type. */
  file_types: string[];
}

/** Response of `POST /v1/search` (schema `SearchResponse`): the hits, best first. */
export interface AgentSearchResponse {
  hits: AgentSearchHit[];
  /** Absent when the question names no period or file type, or the agent reads no filters. */
  question_filter?: AgentQuestionFilter;
}

/**
 * What one shard is about, from `GET /v1/topics` (schema `Topic`). A topic is a label an operator
 * or the source system gave the shard (a taxonomy name, a space, a project), never a document
 * title and never model output. Data, not markup or instructions.
 */
export interface AgentTopic {
  shard: string;
  /** The label, in the language it was written in. */
  name: string;
  /** The label per UI language (`en`, `nl`), written to read well inside a sentence. */
  names?: Record<string, string>;
  /** Documents in the shard that search can find now; at least 1. */
  documents: number;
  /**
   * The day (`YYYY-MM-DD`, on the agent's clock) of the newest of those documents, only from an
   * agent whose search understands a period in the question; null otherwise.
   */
  latest: string | null;
}

/** Response of `GET /v1/topics` (schema `TopicsResponse`), the largest shard first. */
export interface AgentTopicsResponse {
  topics: AgentTopic[];
}

/** Response of `GET /healthz` (schema `Health`). */
export interface AgentHealth {
  status: 'ok';
  /** The manifest id; matches AGENT_ID_PATTERN. */
  agent: string;
  /** The agent's own version. */
  version: string;
  /** The contract version the agent serves; matches AGENT_CONTRACT_PATTERN. */
  contract: string;
  /** The shards the agent can search. */
  shards?: string[];
}

function isNonNegativeInteger(value: unknown): value is number {
  return typeof value === 'number' && Number.isInteger(value) && value >= 0;
}

function isOptionalNullable(
  record: Record<string, unknown>,
  key: string,
  check: (value: unknown) => boolean,
): boolean {
  const value = record[key];
  return value === undefined || value === null || check(value);
}

/** Longest topic label the gateway passes on, in characters. */
export const AGENT_TOPIC_NAME_MAX = 60;

/** One printable line: no control, format (bidi, zero-width), surrogate or line separator. */
const TOPIC_NAME_PATTERN = /^[^\p{C}\p{Zl}\p{Zp}]+$/u;

function isTopicName(value: unknown): value is string {
  return (
    typeof value === 'string' &&
    value.trim() !== '' &&
    value.length <= AGENT_TOPIC_NAME_MAX &&
    TOPIC_NAME_PATTERN.test(value)
  );
}

/** A real calendar day as `YYYY-MM-DD`. */
function isDay(value: unknown): value is string {
  if (typeof value !== 'string' || !/^\d{4}-\d{2}-\d{2}$/.test(value)) return false;
  const time = Date.parse(`${value}T00:00:00Z`);
  return !Number.isNaN(time) && new Date(time).toISOString().startsWith(value);
}

/** Runtime guard for one untrusted topic. Unknown keys are allowed. */
export function isAgentTopic(value: unknown): value is AgentTopic {
  if (!isRecord(value)) return false;
  const { shard, name, names, documents, latest } = value;
  return (
    typeof shard === 'string' &&
    shard !== '' &&
    isTopicName(name) &&
    (names === undefined || (isRecord(names) && Object.values(names).every(isTopicName))) &&
    isNonNegativeInteger(documents) &&
    documents >= 1 &&
    (latest === null || isDay(latest))
  );
}

/** Most file types an AgentQuestionFilter may name. */
export const AGENT_QUESTION_FILTER_MAX_FILE_TYPES = 20;

/** A file type of an AgentQuestionFilter: a short extension, lowercase without the dot. */
export const AGENT_QUESTION_FILTER_FILE_TYPE_PATTERN = /^[a-z0-9]{1,10}$/;

/**
 * Runtime guard for an untrusted `question_filter`. The web app shows it, so it is stricter than
 * the wire: real days, the first not after the last, at most AGENT_QUESTION_FILTER_MAX_FILE_TYPES
 * plain extensions, and at least one date or file type. Unknown keys are allowed.
 */
export function isAgentQuestionFilter(value: unknown): value is AgentQuestionFilter {
  if (!isRecord(value)) return false;
  const { applied, date_from, date_to, file_types } = value;
  return (
    typeof applied === 'boolean' &&
    (date_from === null || isDay(date_from)) &&
    (date_to === null || isDay(date_to)) &&
    (date_from === null || date_to === null || date_from <= date_to) &&
    Array.isArray(file_types) &&
    file_types.length <= AGENT_QUESTION_FILTER_MAX_FILE_TYPES &&
    file_types.every(
      (t) => typeof t === 'string' && AGENT_QUESTION_FILTER_FILE_TYPE_PATTERN.test(t),
    ) &&
    (date_from !== null || date_to !== null || file_types.length > 0)
  );
}

/** Runtime guard for an untrusted image entry of a hit. Unknown keys are allowed. */
function isAgentSearchImage(value: unknown): value is AgentSearchImage {
  if (!isRecord(value)) return false;
  const mediaId = value['media_id'];
  const isString = (v: unknown): boolean => typeof v === 'string';
  const isSize = (v: unknown): boolean => isNonNegativeInteger(v) && v >= 1;
  return (
    typeof mediaId === 'string' &&
    AGENT_MEDIA_ID_PATTERN.test(mediaId) &&
    isOptionalNullable(value, 'file_name', isString) &&
    isOptionalNullable(value, 'mime', isString) &&
    isOptionalNullable(value, 'caption', isString) &&
    isOptionalNullable(value, 'source_url', isString) &&
    isOptionalNullable(value, 'width', isSize) &&
    isOptionalNullable(value, 'height', isSize)
  );
}

function isExtraValue(value: unknown): value is AgentSearchHitExtraValue {
  return (
    value === null ||
    typeof value === 'string' ||
    typeof value === 'boolean' ||
    (typeof value === 'number' && Number.isFinite(value))
  );
}

/**
 * Runtime guard for one untrusted agent hit. Every contract key must be present (`images` and
 * `extra` may be empty, never absent); keys a later minor version adds are allowed. Rank order
 * across a response (`n` = 1, 2, 3, ...) is the caller's check.
 */
export function isAgentSearchHit(value: unknown): value is AgentSearchHit {
  if (!isRecord(value)) return false;
  const { n, score, text, chunk_index, shard, document, images, extra } = value;
  return (
    isNonNegativeInteger(n) &&
    n >= 1 &&
    typeof score === 'number' &&
    Number.isFinite(score) &&
    typeof text === 'string' &&
    isNonNegativeInteger(chunk_index) &&
    typeof shard === 'string' &&
    isAgentDocument(document) &&
    Array.isArray(images) &&
    images.every(isAgentSearchImage) &&
    isRecord(extra) &&
    Object.values(extra).every(isExtraValue)
  );
}

/** Runtime guard for an untrusted `GET /healthz` body. Unknown keys are allowed. */
export function isAgentHealth(value: unknown): value is AgentHealth {
  if (!isRecord(value)) return false;
  const { status, agent, version, contract, shards } = value;
  return (
    status === 'ok' &&
    typeof agent === 'string' &&
    AGENT_ID_PATTERN.test(agent) &&
    typeof version === 'string' &&
    typeof contract === 'string' &&
    AGENT_CONTRACT_PATTERN.test(contract) &&
    (shards === undefined || (Array.isArray(shards) && shards.every((s) => typeof s === 'string')))
  );
}

/* ------------------------------------------------------------------ */
/* Setup wizard (issue #48): the runtime values of setup.ts            */
/* ------------------------------------------------------------------ */

// setup.ts holds types only (see its header): Node's type stripping erases `export type *` and
// this `import type`, so the gateway, which loads these sources at runtime, never resolves the
// sibling `.ts` file. The values the gateway's validation (apps/api/src/setup/setup.dto.ts) and
// the web app's wizard share live here.

import type { SetupErrorCode, SetupJobKind, SetupJobState } from './setup.js';

/** Shape of a profile id (profiles/schema.json), capped in length. */
export const SETUP_PROFILE_ID_PATTERN = /^[a-z0-9][a-z0-9-]{0,63}$/;

/** A license id (SPDX) or a model name, as `download-models.py --accept-license` takes it. */
export const SETUP_LICENSE_TOKEN_PATTERN = /^[A-Za-z0-9][A-Za-z0-9._+-]{0,127}$/;

/** At most this many entries in `acceptLicenses`. */
export const SETUP_MAX_LICENSES = 32;

/** Longest path a setup request takes, in characters. */
export const SETUP_MAX_PATH_LENGTH = 1024;

/** Shape of a job id in /api/setup/jobs/:id, and of one run-all hands out. */
export const SETUP_JOB_ID_PATTERN = /^[A-Za-z0-9_-]{1,64}$/;

/** The job kinds and states of the control channel's contract (SetupJobKind, SetupJobState). */
export const SETUP_JOB_KINDS: readonly SetupJobKind[] = [
  'hardware',
  'download-models',
  'import-pack',
  'filesystem-root',
  'find-packs',
  'find-libreoffice',
  'libreoffice',
  'ocr',
  'start-menu-shortcut',
  'benchmark',
];
export const SETUP_JOB_STATES: readonly SetupJobState[] = [
  'running',
  'succeeded',
  'failed',
  'cancelled',
];

/**
 * Shape of a code that names a text for the page language: a setup job's `errorCode`, a
 * warning's `code` (SetupWarningDetail), a LibreOffice `error_code` or `problem_code` (#261).
 */
export const SETUP_CODE_PATTERN = /^[a-z][a-z0-9_]{0,63}$/;

/** Shape of the name of a value that goes with a code (SetupCodeParams). */
export const SETUP_CODE_PARAM_PATTERN = /^[a-z][a-z0-9_]{0,31}$/;

/** At most this many values go with a code; run-all's `setup_jobs.MAX_PARAMS`. */
export const SETUP_MAX_CODE_PARAMS = 8;

/** At most this many entries in a `find-packs` result (SetupFindPacksResult). */
export const SETUP_MAX_FOUND_PACKS = 20;

/** At most this many names in `SetupStatus.models.missing` (run-all's `MAX_MISSING_MODELS`). */
export const SETUP_MAX_MISSING_MODELS = 8;

/** At most this many installations in a `find-libreoffice` result (SetupFindLibreOfficeResult). */
export const SETUP_MAX_FOUND_LIBREOFFICE = 8;

/**
 * The file names accepted for LibreOffice's program (compared in lower case), as
 * `polder_sdk.libreoffice.BINARY_NAMES`; the gateway checks them again before it asks run-all.
 */
export const SETUP_LIBREOFFICE_BINARY_NAMES: readonly string[] = [
  'soffice',
  'soffice.exe',
  'soffice.bin',
];

/** Every SetupErrorCode, so a client can tell the setup API's own errors from others. */
export const SETUP_ERROR_CODES: readonly SetupErrorCode[] = [
  'invalid',
  'network_not_confirmed',
  'job_not_found',
  'busy',
  'not_ready',
  'channel_error',
  'unavailable',
  'timeout',
];

export type * from './setup.js';
export type * from './index-status.js';
