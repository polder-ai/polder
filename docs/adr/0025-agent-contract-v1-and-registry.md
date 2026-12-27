# 0025. Agent contract v1 and registry

- **Status:** Proposed. The defaults under [Decisions to confirm](#decisions-to-confirm) are for
  the maintainer to confirm.
- **Date:** 2026-12-14

## Context

Polder has three agents: `filesystem`, `confluence`, and `jira`. Each ships an `agent.yaml`
manifest, and the maintenance tools in `tools/` find agents through it
(`tools/agent_discovery.py`). Everything else names the three agents in code
([#281](https://github.com/polder-ai/polder/issues/281)):

- **The gateway** has one hand-written client per agent (`apps/api/src/gateway/*.client.ts`), one
  DI token per agent, and a fixed `agents: { confluence, jira, filesystem }` block in its
  configuration with each default port written out.
- **The shared types** fix the list: `AGENT_SOURCES`, the `agent.<source>.*` stream phases, and
  the sources that access roles grant are unions of the three names.
- **The HTTP APIs differ.** They have the same purpose and different shapes:

  | | filesystem | confluence | jira |
  |---|---|---|---|
  | Search filter | `domains` | `space_keys` | `project_keys` |
  | Search response | `{hits: [...]}` | `{sources: [...]}` | `{hits: [...], deeplink_base}` |
  | Hit text | `chunk` | `snippet` (300 characters) | `chunk` |
  | `POST /ask` | synchronous | queued; poll `GET /job/{id}` | synchronous |
  | Liveness | `GET /healthz` | `GET /status` (queue state) | `GET /healthz` |
  | Error body | `{detail}` | `{error}` | `{detail}` |

- **Document metadata is uneven.** The filesystem agent returns `created_at` and `modified_at`;
  Jira returns `updated` in the backup's own format and keeps the reporter in its database;
  Confluence returns neither. No agent returns an author or an access list.
- **Two earlier drafts disagree.** The [architecture overview](../architecture/overview.md)
  sketches `POST /v1/search` and a snake_case `Document`. `packages/shared-types` has a camelCase
  `SearchHit` (`docId`, `modifiedAt`) for the same route. Nothing serves or calls either.

Adding a fourth agent therefore touches the gateway, the shared types, the web app, and the
tooling ([CONTRIBUTING.md, Adding an agent](https://github.com/polder-ai/polder/blob/main/CONTRIBUTING.md#adding-an-agent)).
Document-level access control ([#289](https://github.com/polder-ai/polder/issues/289)) needs an
access list on every hit, and there is no field to carry it.

## Decision

**An agent is a directory under `agents/` with a manifest. Every agent serves one versioned HTTP
API, described in OpenAPI and checked by one shared contract test suite. Every hit carries a
common `Document`. The gateway learns which agents exist from the manifests and reaches them over
loopback, as today.**

### The manifest

`agents/<id>/agent.yaml` keeps its current fields and adds three. The manifest describes the
agent; `polder.yaml` and the agent's own configuration still decide how it runs.

| Field | Required | Meaning |
|---|---|---|
| `id` | yes | Matches `AGENT_ID_PATTERN` (`^[a-z][a-z0-9-]*$`) and the directory name. The source name in snippets, access roles, stream phases, and media URLs. |
| `display_name` | yes | Shown in the web app until a translation exists. The field the manifests already use; not renamed to `name`. |
| `version` | yes | The agent's own version (its package version). |
| `contract` | yes, new | The contract version the agent serves, `MAJOR.MINOR`: `"1.0"` for this ADR. |
| `capabilities` | yes | What the agent offers. HTTP capabilities: `search` (required), `ask`, `media`, `index-status`, `topics`, `admin`, and the gateway-only `projects`, `uploads`, `ephemeral`. Not HTTP: `ingest`. |
| `port` | yes | The default port. The agent binds it on loopback; the manifest never names a host. |
| `auth` | no, new | Routes the agent protects with a per-run bearer token: `{token_env, paths}`, for example `{token_env: POLDER_FILESYSTEM_PROJECTS_TOKEN, paths: [/projects, /uploads, /ephemeral]}`. Names the variable, never holds a token. `token_env` must match `^POLDER_[A-Z0-9_]+_TOKEN$`, so a manifest cannot point an agent at an unrelated variable such as a cloud credential. |
| `default_enabled` | no, new | Whether the gateway queries the agent without an `agents.<id>` block in `polder.yaml`. Default `false`; `true` for the three built-in agents, so nothing changes for an existing installation. Honored only for the built-in agent ids shipped in the bundle (`filesystem`, `confluence`, `jira`); in any other manifest it is ignored, so a third-party manifest cannot enable itself. |
| `description`, `shard_unit`, `entrypoints`, `config_example`, `config_env`, `languages` | as today | Unchanged. |
| `health` | deprecated | Contract v1 fixes liveness at `GET /healthz`. Read only for agents that declare no `contract`. |

Unknown fields are allowed, so a newer manifest still loads in an older gateway.

### Discovery

- **At startup, from the installation.** The gateway reads `agents/*/agent.yaml` under the
  project root it already resolves (`POLDER_ROOT`, else the nearest ancestor with a root marker;
  the same rule as `polder_sdk.profile.project_root`). In a packaged build that is the bundle's
  `agents/` folder. When the root came from the working-directory fallback, not from
  `POLDER_ROOT` or a marked ancestor, discovery is skipped with a warning: a folder the user
  merely started the gateway in is not an installation. A configured list of manifests,
  `agents.manifests` in `polder.yaml`, is not planned (see step 4 below). The gateway never reads
  manifests from the data directory or from any folder users can upload into.
- **No network discovery.** No mDNS, no port scan, no registry service, no reload at runtime. A
  new agent needs a gateway restart, as a configuration change does today.
- **Where the gateway sends requests does not change.** The endpoint comes from
  `agents.<id>.endpoint` in `polder.yaml`, else `http://127.0.0.1:<port>` from the manifest.
  A manifest has no host field, so adding a file under `agents/` cannot make the gateway send a
  question to another machine. Agents keep refusing non-loopback binds (`polder_sdk.net`).
- **Which agents are queried.** A built-in agent is queried when `polder.yaml` has an
  `agents.<id>` block without `enabled: false`, or when its manifest says
  `default_enabled: true` and `polder.yaml` does not disable it. Any other discovered agent is
  queried only when its block says `enabled: true`: `default_enabled` has no effect for it, and
  neither has a block without `enabled: true`, such as one an environment override creates.
  Access roles then decide per user, as today.
- **Bad manifests stop nothing else.** A manifest that does not parse, has an invalid or
  duplicate `id`, or declares a contract major the gateway does not support is skipped with one
  error line in the log naming the file. The other agents start. `polder doctor` reports it.
- **The running agent must agree.** The gateway checks `GET /healthz` before it queries an agent
  and treats an agent whose `agent` or `contract` differs from its manifest as unavailable, the
  same as one that does not answer.

The supervisor (`tools/run-all.py`) reads the same manifests and applies the same rules: it does
not start an agent whose folder or manifest the gateway skips (for an agent that is not built in,
every rule of the gateway; a shared corpus of manifests runs through both), and it starts an
agent that is not built in only with `agents.<id>.enabled: true`. It runs such an agent's
`entrypoints.server` only through the one console script installed for it in the Python that runs
it, with an allowlisted environment and no llama-server key: third-party agents get no inference.
Setup configures only the filesystem agent and names no other.

### The HTTP API, v1

The contract is [`docs/contracts/agent-api.openapi.yaml`](../contracts/agent-api.openapi.yaml)
(OpenAPI 3.1). In short:

| Route | Capability | Notes |
|---|---|---|
| `GET /healthz` | every agent | Unversioned, so a supervisor can probe an agent without knowing its contract. Returns `status`, `agent`, `version`, `contract`. |
| `POST /v1/search` | `search`, required | `{query, top_k?, shards?}` → `{hits: [SearchHit]}`. Retrieval only. |
| `POST /v1/ask` | `ask` | `{question, top_k?, shards?}` → `{answer, sources: [SearchHit]}`, synchronous. The gateway does not use it; it runs fusion over `/v1/search`. |
| `GET /v1/media/{media_id}` | `media` | Image bytes by sha256, `?w=` for a thumbnail, immutable caching. Unknown and malformed ids give the same 404. |
| `GET /v1/topics` | `topics` | `{topics: [{shard, name, names?, documents, latest}]}`: what each shard is about, for the example questions on the web app's start screen. Labels only; see [Topics](#topics). |
| `GET /v1/status` | `index-status` | `{index: {run, roots?, uploads_folder?}}`, the filesystem agent's `index` block today. |
| `POST /v1/admin/run`, `POST /v1/admin/rebuild-index` | `admin` | `X-API-Key`; disabled (403) without a configured key, as today. |

Common rules:

- **snake_case on the wire**, in requests and responses, like every agent route today. The
  gateway maps to its own camelCase types, as it does for the index status. The draft camelCase
  `SearchHit` in `packages/shared-types` is replaced by the v1 shapes when the gateway moves to
  `/v1`.
- **One filter, `shards`.** It replaces `domains`, `space_keys`, and `project_keys`: absent or
  `null` lets the agent route the query, `[]` searches every shard, a list restricts to those
  shards. A shard is what the manifest's `shard_unit` names.
- **One hit shape.** `n` (1-based rank, the `[n]` of a citation), `score` (higher is better,
  comparable within one agent only), `text` (the chunk), `chunk_index`, `shard`, `document` (the
  `Document` below), `images`, and `extra` for agent-specific values. All of them are always
  present, as the OpenAPI `required` list says; `images` and `extra` may be empty.
- **Errors** are `{"detail": "..."}` in English with a status code; request validation is
  FastAPI's 422. `top_k` is 1 to 50 for search and 1 to 20 for ask.
- **`X-Request-ID`** is accepted on every route and used only for log correlation.
- **No new authentication on read routes.** Search, ask, media, and status stay
  unauthenticated on loopback, as today; the token rule of ADR 0017 is unchanged.

### Topics

The start screen used to show four fixed example questions, also about sources that were not
there. `GET /v1/topics` lets it propose only questions that the index can answer.

- **A topic is a label that someone already gave the shard:** the name of a taxonomy domain, a
  wiki space, or an issue-tracker project. The classification behind it is done locally when a
  document is indexed. No model writes questions, and no route returns a document title: a title
  can hold a name or a secret, and text from a document could steer what a user is told to ask.
- **Unknown stays silent.** An agent leaves out the fallback domain, a shard with fewer than three
  searchable documents, and a personal wiki space. Without topics the web app shows no example
  questions.
- **A name from a source system is opt-in.** The start screen shows labels unasked, so the name of
  a restricted space or project would reach people who did not know of it. The Confluence and Jira
  agents list only what the operator names in `topics.spaces` and `topics.projects`; both are empty
  by default. The labels of the filesystem agent come from the operator's own taxonomy.
- **`latest`** is the day of the newest document, only from an agent whose search understands a
  period. The web app then asks about a period that is known to hold a document.
- **Access follows the source.** The gateway returns topics only of the sources a user's role
  grants. When [#289](https://github.com/polder-ai/polder/issues/289) adds access per document, an
  agent that filters documents must filter its topics too: a label and a day say that a document
  exists.

### Versioning and compatibility

- The contract version is `MAJOR.MINOR`. It appears in the manifest (`contract`), in
  `GET /healthz`, and as the OpenAPI `info.version`. Routes carry the major (`/v1/`).
- **A minor version only adds**: an optional request field, a response field, a capability, or a
  route behind a capability. Consumers ignore response fields they do not know; agents ignore
  request fields they do not know.
- **A field that narrows a result needs a capability.** An agent that ignores an unknown filter
  returns more than was asked for. A request field that restricts what an agent may return (an
  access filter for #289, a date filter for #437) is therefore introduced with a capability, and
  the gateway sends it only to agents that declare that capability. For other agents it filters
  the hits itself or does not query them. The same lesson as `AskRequest` in
  [ADR 0024](0024-files-in-a-saved-conversation.md).
- **A breaking change is a new major** with a new prefix (`/v2/`). An agent serves both majors for
  at least one minor release of Polder; the gateway uses the highest major that both support.
- **The unversioned routes of 0.1** (`/search`, `/ask`, `/job/{id}`, `/media/{id}`, `/status`,
  `/api/run`, `/api/rebuild-index`) stayed until the gateway called only `/v1`. They are removed in
  0.2.0, the next minor release after that, and the contract test suite checks that each answers 404.
- The contract test suite checks an agent against the contract version its manifest declares.

### The common Document

Every hit carries the document it came from. The type is the same in the OpenAPI description, in
`polder_sdk.document.Document` (Python), and in `AgentDocument` in `packages/shared-types`
(TypeScript; `Document` is a DOM type there).

| Field | Type | Meaning |
|---|---|---|
| `id` | string, non-empty | Stable within the agent; the agent's `doc_key`. Opaque to everyone else. |
| `title` | string | Display title. |
| `source_url` | string or null | Where the user opens the document: an http(s) or `file:` URI, or the UNC or drive path the filesystem agent's `links` setting selects. Data, not markup: a consumer checks the scheme before it renders a link. |
| `path` | string or null | Human-readable location: a file path, a space and page title, an issue key. |
| `author` | string or null | The creator or reporter, as the source system records it. |
| `created_at` | timestamp or null | RFC 3339 date and time with an offset (`2026-03-01T09:30:00Z`). Uppercase `T` and `Z` only; a date alone, a space separator, and lowercase are not accepted. |
| `modified_at` | timestamp or null | Same format. |
| `access` | object or null | Who may see the document in the source system: `{users: [...], groups: [...]}`. |

- **Every field is present.** `null` means the source does not record it. That makes a forgotten
  field a contract test failure instead of a silent gap.
- **Access list semantics.** `null` means the source records no access list: the gateway's
  per-source rule applies, as today. A present list is an allow-list: a user listed in `users` or
  a member of a group in `groups` may see the document. Two empty lists mean nobody may, which
  fails closed. Names are those of the source system. Mapping them to Polder identities and
  filtering by them is [#289](https://github.com/polder-ai/polder/issues/289); this ADR only
  carries them. Until #289, no consumer filters by `access`.
- **`null` after #289 fails closed.** Once an agent declares the access capability that #289
  introduces (see Versioning), `access: null` from that agent means deny, not "apply the
  per-source rule". Such an agent must give every document a list, an empty one if need be, and
  the gateway treats a `null` as an agent bug.
- **Data, not instructions.** Titles, authors, and paths come from documents and reach prompts
  and pages only as escaped data, like snippet text today.
- **Logging.** Agents never log document fields above debug level, as for queries.

### What stays agent-specific

- **The `extra` map on a hit**: flat string, number, boolean, or null values, for example
  `issue_key` and `status` for Jira, `space_key` and `page_id` for Confluence, `domain`,
  `relpath`, and `extension` for file shares. The gateway passes them into `Snippet.metadata`.
- **Projects, uploads, and incognito sessions** (ADRs 0017, 0020, 0024). These stay
  filesystem-only routes under their bearer token, outside the v1 description. The manifest
  declares them as capabilities so the gateway can find the agent that stores projects instead of
  assuming `agents.filesystem`.
- **The status page** at `GET /`, the configuration schema, `shard_unit`, ingestion, and how an
  agent routes a query to shards.
- **Confluence's answers run one at a time**, behind a lock: `/v1/ask` is synchronous and waits for
  the answer before it. Its job queue (`POST /ask` + `GET /job/{id}`) went with the unversioned
  routes, and its own page now asks `/v1/ask`.

### Migration

1. This ADR, the OpenAPI description, and the `Document` type in the SDK and the shared types.
2. Each agent adds the `/v1` routes next to its current ones and fills `Document`; Confluence adds
   `GET /healthz`. The manifests gain `contract: "1.0"` and the new fields.
3. A contract test suite in `packages/sdk` that every agent's tests run against its FastAPI app,
   offline.
4. The gateway reads the manifests and uses one `/v1` client for every agent.
   `AGENT_SOURCES`, the agent stream phases, and the access-role sources become values checked
   against the registry instead of fixed unions.

   Step 4 lands in two parts. Part 4a: the gateway reads the manifests at startup from the
   installation root; one `/v1` client with a `/healthz` identity check serves every agent;
   snippet ids are `<agent>-<n>-<chunk_index>`; the gateway-owned metadata keys are dropped from
   `extra`; links with an unknown scheme are blanked; and the manifests of other agents are
   logged and skipped. Part 4b: `AgentSource`, the agent stream phases, and the access-role
   sources become registry-checked values, display names come from the registry, and
   per-agent environment overrides for agents beyond the built-in ones arrive
   (`agents.manifests` is not planned).

   Status: 4a and 4b are done. With 4b the gateway admits every valid
   manifest; an id in `RESERVED_SOURCE_IDS` (`project`, `incognito`, `conversation`, `prj`,
   `inc`, `cnv`, `gateway`, `fusion`, `fatal`, `manifests`, `constructor`) or longer than
   `AGENT_ID_MAX_LENGTH` (40) is skipped. `AgentSource` is a string checked
   against the enabled agents, `BUILTIN_AGENT_IDS` replaces `AGENT_SOURCES` (kept as a deprecated
   alias), and the agent stream phases are `agent.<id>.fetching|done|skipped` for any id. The
   capabilities response lists the enabled agents with their display names, and the web app
   orders and names sources by it, keeping its own translations for the built-in agents. An
   `agents.<id>` key must be a valid agent id; one without a manifest is a warning. A discovered
   agent gets the `POLDER_AGENTS_<ID>_*` overrides, with the hyphens of its id as underscores. A
   role keeps a grant of an agent that is no longer enabled, and the resolver ignores it until the
   agent is back; a write can keep such a grant but not add one. A Standard role that the seed
   wrote without sources and that nobody edited gets the enabled agents at the next boot.

   The `polder doctor` check of the install root's ACL (see
   Consequences) is done and ships in 0.1.0-rc.1. `agents.manifests` (a configured list of
   manifests instead of the scan) is not planned: `agents.<id>.enabled` already selects the agents of the installation,
   and a list in `polder.yaml` would let a file that can live in the data directory name a
   manifest, trusted like code, outside the installation.
5. The unversioned routes are removed one minor release later.

   Status: done in 0.2.0 ([#466](https://github.com/polder-ai/polder/issues/466)). What the
   filesystem agent's `/status` had beside its `index` block has no `/v1` route, because nothing in
   the repository read it: `last_run` is `index.run`, the file counters are on the status page at
   `GET /`, `schedule_enabled` is in `GET /healthz`, and the suggested domains are in
   `potential_domains.summary_file`.

## Decisions to confirm

- **`default_enabled`** keeps the three built-in agents on without configuration and keeps new
  agents off, as CONTRIBUTING.md asks. The alternative is to require an `agents.<id>` block for
  every agent, which changes existing installations. As proposed, the flag counts only for the
  built-in agent ids in the bundle; a third-party manifest must be enabled in `polder.yaml`.
- **A skipped manifest is not fatal.** The alternative is a startup error, which is stricter but
  lets one broken agent stop every answer.
- **`/v1/ask` stays in the contract** as an optional capability. The gateway does not use it.
  Leaving it out would make each agent's `/ask` agent-specific again.

## Consequences

- A new agent is a directory with a manifest that passes the contract tests. The gateway, the
  shared types, and the web app no longer change for it once step 4 lands.
- Every hit can carry an access list, so #289 can filter before ranking without another contract
  change.
- The agents served two sets of routes until the gateway moved to `/v1`, which was more code to
  keep in step until 0.2.0.
- Some fields stay `null` for a while: Confluence has no timestamps or author in its hits today,
  and no agent reads access lists from its source. The contract makes the gaps visible; filling
  them is per-agent work.
- Jira's `updated` and the filesystem agent's date-only `modified_at` fallback must be converted
  to RFC 3339 with an offset.
- Discovery adds no listener, no outbound call, and no network-reachable surface. Read routes on
  loopback stay unauthenticated: any process on the machine can still search an agent, as today.
- A manifest is trusted like code: it ships with the installation and is read only from there.
- On Windows, an install folder directly under `C:\` can be writable by other local users, and
  such a user could then change a manifest or an agent. `polder doctor` warns when other accounts
  can change the install root, `agents/` or a manifest, and the docs recommend a per-user location
  (`%LOCALAPPDATA%\Programs\Polder`).

## Alternatives considered

- **Describe today's three APIs as v1** with one response variant per agent. Rejected: a contract
  with three shapes still needs three clients, and the gateway would keep naming agents.
- **Network discovery** (mDNS, a registry service, or scanning ports). Rejected: it adds a
  listener or traffic, and any process could announce itself as an agent.
- **Agents register with the gateway at startup.** Rejected: it needs a write route on the gateway
  for local processes and an ordering between processes that the supervisor does not have.
- **Keep the agent list in `polder.yaml` only.** Rejected: the configuration would repeat what
  the manifest already says (port, capabilities, name), and the two would drift.
- **camelCase on the agent wire**, as the shared-types draft has it. Rejected: every agent route
  and every request field (`top_k`) is snake_case today, and the agents are Python.
- **Optional `Document` fields** (absent when unknown). Rejected: an agent that forgets a field
  would still pass, and #289 cannot tell "no access list" from "not implemented".
- **Access filtering inside this ADR.** Deferred to #289, which owns the identity mapping and the
  filter. This ADR fixes only the shape.
