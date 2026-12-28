# Architecture overview

!!! note "How to read this page"
    Polder is in beta. Every section says what **runs today** and, where it differs, the
    **target** for v0.1.0. Target designs are open for discussion; significant ones get an
    [ADR](../adr/index.md) before they are built.

## Goals

1. **Data sovereignty.** Documents, embeddings, prompts, and answers never leave infrastructure
   the operator controls.
2. **Pluggability.** New data sources, hardware setups, and model runtimes are added as plugins
   with documented contracts, without changes to the core.
3. **Ordinary hardware.** Useful on a CPU-only machine, and faster with Apple Silicon, AMD unified
   memory, or NVIDIA GPUs.
4. **Operability.** Every service reports health, logs structured JSON, and recovers on its own
   after downtime.

## Non-goals

- Training or fine-tuning models.
- A hosted SaaS offering.
- Multi-tenant isolation between organizations in one installation.

## Components (today)

```
                ┌──────────────────────────────────────────────────────────────┐
  browser ──────┤ web app (Angular build) served by api gateway :3000 (NestJS)  │
                │                          │  sessions, roles, audit, threads   │
                │                          ▼                                    │
                │                 fan-out to agents ──> rerank :8004 ──> fusion │
                │                          │                              :8001 │
                │      ┌───────────────────┼─────────────────┐            │     │
                │      ▼                   ▼                 ▼            ▼     │
                │  filesystem :7777   confluence :8888   jira :9999   inference │
                │      │                   │                 │       :8005     │
                │      └──── embedding server :8010 + FAISS shards ┘ (llama.cpp)│
                └──────────────────────────── loopback ────────────────────────┘
```

| Component | Location | What it does |
|---|---|---|
| Web app | `apps/web` | Chat with streaming answers, clickable citations, sources, threads; role and audit admin; English and Dutch |
| API gateway | `apps/api` | OIDC sign-in (or anonymous single-user mode on loopback), role-based access to sources, rate limits, audit log, thread storage (SQLite), fan-out, SSE streaming |
| Agents | `agents/filesystem`, `agents/confluence`, `agents/jira` | Ingest one kind of source into SQLite plus one FAISS shard per source unit; answer `search` and `ask` over HTTP |
| Rerank | `services/rerank` | Cross-encoder rescoring so hits from different agents become comparable |
| Fusion | `services/fusion` | Builds one grounded answer from the top hits and validates `[agent-id]` citations |
| Document tools | `services/document-tools` | On-demand extraction jobs on uploaded files behind a tool registry; each tool describes its result so the web app renders it generically (default tool: PDF details; optional example: countries of origin and dispatch in trade documents) |
| Inference | llama.cpp `llama-server` | Any OpenAI-compatible server works; the supervisor starts llama.cpp on :8005 |
| Embeddings | llama.cpp `llama-server --embedding` | Shared bge-m3 server on :8010 so agents don't each load the model |
| Ollama | external, optional | Runs the file-share agent's document classifier only with `classifier.backend: ollama`, and the optional VLM OCR |
| SDK | `packages/sdk` | Shared Python code: config and profiles, device detection, inference and embedding clients, chunking, shard metadata and reuse, media store, locale catalogs |
| Launcher | `packages/launcher` | The `polder` command: starts the supervisor in the background and talks to it through its loopback control channel (start, stop, status, index, logs, doctor) |
| Shared types | `packages/shared-types` | TypeScript contracts between the API and the web app, plus the draft agent contract |

### Question flow (today)

1. The web app posts to `/api/chat/stream`. The gateway checks the session and the caller's role.
2. The gateway calls `POST /v1/search` on every enabled agent the role allows, in parallel, with a
   timeout per agent (`agents.<id>.timeoutMs`, `topK` per agent). Once one agent has returned
   hits, the others get at most `api.sources.extraWaitMs` more, and an agent that keeps timing
   out is skipped for a while; the answer names the sources that did not respond (see
   [Troubleshooting](../troubleshooting.md#no-response-from-this-answer-may-be-incomplete)).
   Each agent searches its FAISS shards; the filesystem agent also searches a keyword (BM25,
   SQLite FTS5) index next to each shard and merges both lists with reciprocal rank fusion
   (hybrid search, `search.hybrid` in its configuration), and narrows both to a period or file
   type named in the question (`search.question_filters`). With `threads.followupRewrite.enabled`
   (off by default), a follow-up question is first rewritten
   into a standalone search query by fusion `POST /rewrite`, within `timeoutMs`; the agents and
   rerank get that query, fusion gets the question as typed.
3. Hits go to `POST /rerank`; when rerank is down, the gateway keeps the original order. With
   `rerank.maxScoreGap` or `rerank.minSnippetScore` set (off by default), the gateway then drops
   the hits that score far below the best one.
4. The top hits go to fusion `POST /synthesize/stream`. Fusion escapes every snippet, the
   question, and the previous answer before they reach the prompt, streams tokens from the
   inference server, and validates that every `[id]` citation refers to a retrieved hit.
5. The gateway relays tokens over SSE and stores the question, answer, and citations in the
   thread.

### Indexing flow (today)

1. `uv run polder-<agent>-pipeline` reads the source (file shares, wiki exports, issue-tracker
   backups), extracts text and images, and stores documents in the agent's SQLite database.
   The file-share agent also classifies every file into a domain (keyword pre-pass, then an LLM
   call to the inference server on :8005, or to Ollama with `classifier.backend: ollama`).
2. A separate `rebuild-index` process chunks the text (`polder_sdk.chunking`, with optional
   paragraph packing), embeds the chunks (shared embedding server or in-process), and writes one
   FAISS shard plus a metadata sidecar per source unit (domain, space, or project). Vectors of
   unchanged chunks are reused. The sidecar names the embedding model and belongs to exactly one set
   of vectors: an agent refuses a pair that does not match. With hybrid search on, the filesystem
   agent writes a keyword index next to each shard in the same step.

### Projects (today)

A project is a private collection of documents that one user uploads (see
[Projects](../projects.md) and [ADR 0017](../adr/0017-projects.md)). The API gateway owns the
project names, the owners, and the limits, in its own database. The filesystem agent stores the
files and keeps one search index per project, in a folder of its own that the shared index never
reads. The agent sees only ids. Only the gateway may call the agent's `/projects` routes, over
loopback with a per-run bearer token that run-all hands to those two processes. When a user picks
a project in the composer, the answer draws only on that project's documents, with citations.

## Agents and the agent contract

**Today.** Each agent ships an `agent.yaml` manifest (id, port, entry points, config file and
environment variable, contract version, capabilities). The maintenance tools in `tools/` and the
gateway discover agents from these manifests, and the gateway queries every agent through one
client over the `/v1` routes (`POST /v1/search`, `GET /v1/media/{id}`, `GET /v1/status`). The
sources are the enabled agents of that registry, not a fixed list: an agent with a valid manifest
and `agents.<id>.enabled: true` in `polder.yaml` is queried, granted by roles, and named by its
manifest's display name (ADR 0025 step 4b). The unversioned routes from before `/v1` are gone since
0.2.0 (step 5); the agents serve:

| Endpoint | filesystem | confluence | jira |
|---|---|---|---|
| `GET /healthz` | ✓ | ✓ | ✓ |
| `POST /v1/search` | ✓ | ✓ | ✓ |
| `POST /v1/ask` | ✓ | ✓ | ✓ |
| `GET /v1/media/{id}` | ✓ | ✓ | ✓ |
| `GET /v1/topics` | ✓ | ✓ | ✓ |
| `GET /v1/status` | ✓ | — | — |
| `POST /v1/admin/run`, `/v1/admin/rebuild-index` | ✓ (API key; disabled without one) | — | — |
| `/projects/...` (private documents) | ✓ (bearer token; gateway only) | — | — |
| `GET /` (status page) | ✓ | ✓ | ✓ |

Adding an agent that is not built in needs only its folder under `agents/` (plus its line in the
uv workspace) and `agents.<id>.enabled: true` in `polder.yaml`; the gateway, shared types, and web
app stay as they are. The [contributing guide](https://github.com/polder-ai/polder/blob/main/CONTRIBUTING.md#adding-an-agent)
lists every place.

**Target (proposed in [ADR 0025](../adr/0025-agent-contract-v1-and-registry.md)).** An agent is
only a directory under `agents/`:

- The manifest is the single source of truth. The gateway, the supervisor, and setup discover
  agents from it, so no list needs editing apart from the agent's line in the uv workspace.
- Every agent serves the same versioned API: `GET /healthz` and `POST /v1/search`, and per
  declared capability `POST /v1/ask`, `GET /v1/media/{sha256}`, `GET /v1/status`, and
  `POST /v1/admin/{run,rebuild-index}`. The contract is
  [`docs/contracts/agent-api.openapi.yaml`](../contracts/agent-api.openapi.yaml), checked by a
  shared contract test suite. Every hit carries a common `Document` (id, title, source URL, path,
  author, timestamps, access list); the SDK (`polder_sdk.document`) and the shared types
  (`AgentDocument`) mirror it.
- The SDK provides the ingestion pipeline, chunking, embedding, shard storage, routing, synthesis,
  and the HTTP server. An agent supplies `Source.scan()`, `Parser.extract()` returning the text,
  images, and shard of a document with its `Document` metadata, and `Linker.url(hit)`.
  Today this code is largely duplicated across the three agents.

## System profiles (today)

A system profile is a **sparse overlay** on the base configuration for one hardware class. The
rules are implemented in `polder_sdk.profile` and documented in
[`profiles/README.md`](https://github.com/polder-ai/polder/blob/main/profiles/README.md):

- It may only override keys that already exist. An unknown key is an error, not a no-op.
- `match` and `expect` describe the hardware; Polder warns when the running machine doesn't fit.
- Runtime blocks (`llama`, `ollama`, `setup`) configure llama.cpp, Ollama, and the extras that
  `tools/setup.py` installs. Profiles that serve inference need no `ollama` block. The
  ingest-only profiles `apple-silicon-36gb` and `strix-halo-128gb` run no inference server, so
  their overlay keeps the `ollama` backend for the classifier. Components are addressed by agent id.
- Throughput measurements live in a separate `measured:` block, and the active profile and its
  overrides are logged at startup.
- CI validates every committed profile against the agents' example configurations.

**Target:** a published JSON schema for profiles and an NVIDIA profile.

## Configuration and secrets (today)

- Each agent has its own configuration file (`agents/<id>/config.yaml`, created from
  `config.example.yaml`). Platform services (API gateway, fusion, rerank, document tools) share
  `polder.yaml` in the project root, one top-level section each, plus platform-wide keys such as
  `language` (the language of the answers Polder writes itself); `POLDER_CONFIG` points elsewhere,
  and `polder.example.yaml` documents every key.
- The top-level `assistant` section names the assistant (`name`, default `Berta`; `gender`,
  `female`, `male`, or `neutral`). The gateway answers "what is your name?" and "who are you?"
  (English and Dutch) with that name before retrieval, fusion's prompt introduces the assistant by
  it, and the web app shows it. Texts use the name, never a pronoun, and the gender never reaches
  a prompt. The name is limited to letters, digits, spaces, and `. ' -` (at most 24 characters),
  because it is part of the system prompt.
- Runtime settings (ADR 0011): the product name and colors (`branding`), the assistant, and
  `language` can be overridden by an admin in the web app; the gateway stores the overrides in
  its database, reads them per request, and audits each change. `settings.locked: true` keeps
  them file-only. In single-user mode the admin is whoever opens the claim URL with the
  per-installation admin token (see [Settings and the admin token](../operations/settings.md)).
- Configuration is validated at startup; unknown keys stop the process.
- Secrets and host-specific values are `${ENV_VAR}` references. An unset variable without a
  default (`${NAME:-default}`) is a startup error.
- Environment variables start with `POLDER_`. **Target:** one table of all variables and a
  consistent naming scheme; today each component's README lists its own.

## Security model (today)

- **Loopback by default.** Agents and internal services refuse to bind anywhere but loopback.
  Only the web app and the API gateway may listen on the network, and the gateway refuses a
  non-loopback host without TLS.
- **No runtime downloads.** Models and llama.cpp are fetched by `tools/setup.py` and verified
  against pinned SHA-256 checksums or revisions. Services run with model hubs in offline mode.
- **Prompt-injection hygiene.** Snippets, the question, and the previous answer are escaped before
  they reach a prompt, and answers may only cite hits that were actually retrieved.
- **Fail closed.** The gateway allows anonymous mode only on loopback; the file-share agent's
  admin endpoints are disabled when no API key is configured.
- **Per-run tokens between local services.** Loopback alone does not keep other programs on the
  machine out, so run-all creates random secrets for each run and hands them out through the
  environment only. The document-tools service answers only `/healthz` without its token, which
  only the service and the gateway get; without a token of its own it refuses everything else.
  This keeps out other accounts on the machine and web pages in a browser. The filesystem
  agent's `/projects` routes work the same way with their own token. Neither token is a boundary
  against programs that run as the same user, which can still get a token from run-all or from
  the environment a process was started with.
- **No external LLM providers** in v0.1.

## Quality, safety, and observability (target)

These are design commitments for v0.1.0 that are **not implemented yet** unless marked. Each gets
an ADR before it is built.

- **Access control travels with the data.** Every `Document` carries an access list, and agents
  filter by the caller's groups before ranking. Today access is per source, enforced in the
  gateway.
- **Metadata from day one.** Timestamps, author, source URL, access list, and heading path in the
  `Document` contract, inherited by every chunk.
- **Local guardrail pipeline.** Pluggable input guards (prompt-injection heuristics, PII
  redaction) and output guards, configured per deployment. Citation validation exists today.
- **Observability is not telemetry.** OpenTelemetry tracing, off by default, exported only to a
  collector the operator runs. Today services log structured JSON with request ids.
- **Evaluate before optimizing.** Per-agent synthetic evaluation sets (recall@k, MRR) and an
  end-to-end citation check in CI. Today fusion has a Dutch evaluation set and a runner
  (`services/fusion/eval`).
- **Bounded work.** Schema-constrained structured output, request deadlines, and per-backend
  concurrency caps with `429` and `Retry-After`. Today every call has a timeout and fusion
  processes one request at a time.

## Deployment (today)

- **Native:** `tools/setup.py` installs dependencies, llama.cpp, and models for a profile, and
  `tools/run-all.py` starts, restarts, and stops every service
  ([guide](../operations/run-all.md)). `uv run polder start` runs it in the background and
  `polder stop` stops it through its control channel
  ([ADR 0015](../adr/0015-process-model-and-stop-protocol.md)).
- **Bundle:** a ZIP per operating system (Windows x86-64, macOS Apple silicon) with its own
  Python, Node.js, and llama.cpp, started with `Polder.cmd` or `Polder.command`
  ([install guide](../install.md), [ADR 0006](../adr/0006-packaging-and-desktop-shell.md)).
- **Templates:** a hardened systemd unit for the inference server (`deploy/systemd`) and Windows
  scheduled-task scripts (`deploy/windows`). See [deployment](../deployment.md).
- **Target:** a `docker compose` quickstart and launchd templates for macOS.
