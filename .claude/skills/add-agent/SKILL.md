---
name: add-agent
description: >
  Add a new data-source agent (a plugin under agents/<id>/ that ingests one kind of source and
  answers search and ask requests over HTTP), including the little platform wiring that is still
  manual (the polder.yaml block that enables it).
  Use when the user wants a new agent, connector, or data source.
argument-hint: '[agent-id]'
---

# Add a data-source agent

The procedure is in `CONTRIBUTING.md`, section "Adding an agent". Read it first; it is the source
of truth, and this skill only adds how to carry it out. The agent id is `$ARGUMENTS`; if it is
empty, ask for one (lowercase, one word, named after the source type, not after an organization).

## 1. Plan

- Confirm that a new agent proposal exists or that the user accepts the maintenance cost. New
  agents are disabled by default.
- List the questions the agent must answer that existing agents cannot, and the source format.
- Use `agents/jira` as the reference for the agent itself. The platform no longer names agents
  one by one; `git grep -il jira -- ':!agents/jira'` now shows mostly the built-in agent's own
  texts and the tools that list services.

- Present the plan (files to create, files to wire, test strategy) and wait for approval.

## 2. Build

1. Create `agents/<id>/` with the structure of `agents/jira`: `agent.yaml`, `pyproject.toml`,
   `src/polder_agent_<id>/`, a complete `config.example.yaml` with `${ENV_VAR}` for secrets,
   `tests/`, and `README.md`. Add `agents/<id>` to `[tool.uv.workspace].members` in the root
   `pyproject.toml` and run `uv lock`. The manifest declares `contract: "1.0"`,
   `default_enabled: false`, the `capabilities` the agent serves (they must include `search`), and `auth` when routes need a
   token. The server answers `POST /v1/search`, `GET /v1/media/{media_id}` if it serves media, and
   `GET /healthz` with `agent` and `contract`; the gateway has one client for every agent. The agent's tests
   run the SDK contract suite, `polder_sdk.agent_contract.check_agent_contract`, against its app.
2. The server binds to loopback only. No telemetry, no runtime downloads, no calls to third
   parties beyond the source the user configures.
3. Wire the platform: every row of the "Platform wiring" table in `CONTRIBUTING.md`. A new agent
   needs no edit of `BUILTIN_AGENT_IDS`, the shared types, the gateway, or the web app: they take
   the agent from its manifest (ADR 0025 step 4b), and `agents.<id>.enabled: true` in
   `polder.yaml` enables it. `tools/run-all.py` starts it from its manifest too (the console
   script of `entrypoints.server`, as `<id>-agent`), so it needs no `tools/run-all.yaml` entry. Only an agent that becomes a built-in one follows the extra steps below that
   table, including both locales (`en` and `nl`) in the web app.
4. Tests run offline on synthetic data written by the test itself. Never use a real export, and
   never read files under `agents/*/data/`, `agents/*/exports/`, or `agents/*/sample-data/`.
5. Add a changelog fragment `changelog.d/<issue>-<slug>.added.md` (format in
   `changelog.d/README.md`).

Split the work: the agent package fits `ai-engineer`; the wiring rows follow existing siblings and
fit `software-engineer`; the README fits `technical-writer`.

## 3. Check

Run `/verify` (Python, TypeScript, and hygiene all apply). Then tell the user how to try it end
to end: start the stack with `tools/run-all.py`, index a small synthetic corpus, and ask a
question in the web app. Report that end-to-end step as not run unless you ran it.
