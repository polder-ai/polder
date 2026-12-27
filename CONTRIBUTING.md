# Contributing to Polder

Thanks for your interest in Polder! This guide explains how we work, how to set up a development
environment, and what we expect in a pull request. If anything is unclear, open a
[discussion](https://github.com/polder-ai/polder/discussions). A question is also a contribution.

By participating you agree to follow our [Code of Conduct](CODE_OF_CONDUCT.md).

## Ways to contribute

| You want to… | Start here |
|---|---|
| Report a bug | [Bug report](https://github.com/polder-ai/polder/issues/new?template=bug_report.yml) |
| Propose a feature | [Feature request](https://github.com/polder-ai/polder/issues/new?template=feature_request.yml) |
| Add a data-source **agent** | [New agent proposal](https://github.com/polder-ai/polder/issues/new?template=new_agent.yml), then [Adding an agent](#adding-an-agent) |
| Add a **system profile** for your hardware | [New system profile](https://github.com/polder-ai/polder/issues/new?template=new_profile.yml), then [Adding a system profile](#adding-a-system-profile) |
| Improve docs | Edit the Markdown under `docs/` and open a PR |
| Report a vulnerability | **Do not open an issue.** Follow [SECURITY.md](SECURITY.md) |

For anything bigger than a bug fix, please open an issue first so we can agree on the approach
before you invest time in it.

## Branching model: trunk-based

`main` is the default branch and the only long-lived branch. Every change reaches it through a
short-lived branch and a pull request. We record the reasoning in
[ADR 0005](docs/adr/0005-trunk-based-development.md).

| Branch | Purpose | Branches from | Merges into |
|---|---|---|---|
| `main` | Default branch. Releases are tagged commits on it (`vX.Y.Z`). | — | — |
| `feature/<short-name>` | New functionality | `main` | `main` |
| `fix/<short-name>` | Bug fixes | `main` | `main` |
| `docs/<short-name>` | Documentation only | `main` | `main` |
| `ci/<short-name>` | Workflow and tooling changes | `main` | `main` |
| `release/<X.Y>` | Patches for an older release line. Maintainers only; created from a tag when needed. | tag `vX.Y.0` | — |

`main` is not always a released version. To run a release, check out its tag
(`git checkout vX.Y.Z`).

**As a contributor** you only need the first rows: fork the repository, create a branch from
`main`, and open your pull request against `main`.

```bash
git clone https://github.com/<you>/polder.git
cd polder
git remote add upstream https://github.com/polder-ai/polder.git
git fetch upstream
git switch -c feature/my-change upstream/main
```

Keep your branch up to date by rebasing on `upstream/main`. Please don't merge `main` into your
branch:

```bash
git fetch upstream
git rebase upstream/main
git push --force-with-lease
```

### Merge strategy

All pull requests into `main` are **squash-merged**. The PR title becomes the commit message, so it
must follow Conventional Commits.

## Commit messages: Conventional Commits

We follow [Conventional Commits 1.0](https://www.conventionalcommits.org/en/v1.0.0/):

```
<type>(<optional scope>): <summary in imperative mood>
```

Types: `feat`, `fix`, `docs`, `refactor`, `perf`, `test`, `build`, `ci`, `chore`, `revert`.
Common scopes: `sdk`, `agents`, `profiles`, `api`, `web`, `fusion`, `deploy`, `docs`, `ci`.
Mark breaking changes with `!` (for example, `feat(sdk)!: rename ShardStore.open`) and explain them
in a `BREAKING CHANGE:` footer.

## Developer Certificate of Origin (DCO)

We don't require a CLA. Instead, every commit must be signed off under the
[Developer Certificate of Origin](https://developercertificate.org/), certifying that you wrote
the change or otherwise have the right to submit it under the project's license:

```bash
git commit -s -m "feat(agents): add a mailbox agent"
```

This adds a `Signed-off-by: Your Name <you@example.com>` trailer. A pull request check enforces it.
To fix a missing sign-off, run `git rebase --signoff upstream/main` and then
`git push --force-with-lease`.

If an AI assistant helped write your change, you are still the author who signs off. Review the
change as carefully as you would your own code. Assistants follow [AGENTS.md](AGENTS.md); Claude
Code also picks up the shared settings, skills, and subagents in `.claude/` (see
[CLAUDE.md](CLAUDE.md)).

## Development setup

Prerequisites:

- [uv](https://docs.astral.sh/uv/) 0.9 or newer (it manages Python 3.12+ for you)
- Node.js 26 LTS and the `pnpm` version that `packageManager` in `package.json` pins (see below).
  Polder itself also runs on Node.js 22.22.3 or newer and on 24.15 or newer, but the API unit
  tests need Node.js 24.9 or newer (Jest loads the ESM-only NestJS 12 packages). On an older
  Node.js the API `test` script stops with a message that says so
- A C/C++ toolchain for native Node modules (`better-sqlite3`): Xcode Command Line Tools on macOS,
  `build-essential` and Python 3 on Debian/Ubuntu, Visual Studio Build Tools on Windows
- Git 2.40 or newer
- `python3` on PATH for the repository scripts (`tools/*.py`); on Windows use `py -3`

Node.js 26 ships no Corepack, so install pnpm with `npm install -g pnpm@<version>`, the version
after `pnpm@` in `packageManager` in `package.json`. Setup and `polder doctor` print the exact
command. This trusts the npm registry over TLS; to check it, compare the output of
`npm view pnpm@<version> dist.integrity` with `integrity` in the `pnpm` block of
`tools/bundle.yaml`, which pins the same version. On Node.js 22 and 24, `corepack enable` is the
alternative. Then install both workspaces:

```bash
uv sync --all-packages          # create .venv with every workspace package and dev tool
pnpm install                    # TypeScript workspace
```

If `corepack enable` fails (on Windows it can lack permission to write next to `node.exe`), or
`pnpm` is still not found, put `corepack` in front of every `pnpm` command in this guide, for
example `corepack pnpm install`. That works only where Corepack exists (Node.js 22 and 24). Or
let the setup script do both installs. It falls back to `corepack pnpm` by itself:

```bash
python3 tools/setup.py --only python,node
```

To start the platform and index the sample corpus, follow the
[first-answer tutorial](docs/first-answer.md).

### Running the checks locally

CI runs these same checks, the Python ones on Linux, macOS, and Windows and the TypeScript tests
also on Windows and macOS (`.github/workflows/ci.yml`). A pull request that changes only
documentation (Markdown and images under `docs/`, `mkdocs.yml`, Markdown files directly in
`changelog.d/`, and Markdown files in the repository root) skips the Python and TypeScript jobs;
the Docs and Public hygiene jobs still run, and `main` always runs everything.
`tools/ci_changes.py` decides, and the `CI result` job is the check the branch ruleset requires.
The `Update from the previous release` job checks that the data folder of the newest release tag
works with your build: the previous release's code writes a data folder (synthetic documents,
stand-in models, a stored chat thread), and your build opens it. It runs on Linux when the launcher,
the SDK, the filesystem agent's storage, pipeline or index, the gateway's database or
configuration, the profiles, or the dependency locks change, on a release pull request, and on
every push. Run it locally with `python3 tools/update_check.py run` after `uv sync --all-packages`
and `pnpm install`; it needs the release tags (`git fetch --tags`).
When a push run on `main` or `release/**` fails only because a job (in practice a macOS one)
never got a hosted runner, `.github/workflows/ci-retry.yml` reruns the failed jobs once. It never
retries a real failure or a pull request run; rerun those by hand.

Run the checks before you push:

```bash
uv run ruff check .             # lint
uv run ruff format --check .    # formatting (run without --check to fix)
uv run mypy                     # type check
uv run pytest                   # Python tests
pnpm -r lint && pnpm -r test && pnpm -r build
python3 tools/check_public_hygiene.py  # no private IPs, emails, or drive paths
python3 tools/changelog.py check  # changelog fragments and the Unreleased section
uv run mkdocs build --strict    # documentation
```

Tests must run **offline**. Mock HTTP calls, use temporary directories or in-memory SQLite, and
never depend on downloaded models. A test that needs the optional heavy ML extras (torch,
sentence-transformers) must carry the `heavy` marker; CI runs `-m "not heavy"`, and a dedicated
heavy job is planned. Tests that need the AGPL-licensed PyMuPDF extra carry `agpl` and skip when it
is not installed.

Optional: `uvx pre-commit install` runs ruff and the hygiene check on every commit
(`.pre-commit-config.yaml`).

## Pull request checklist

- [ ] The PR targets `main` (maintainers: or a `release/*` branch for a patch to an older release).
- [ ] The title follows Conventional Commits.
- [ ] Every commit is signed off (DCO).
- [ ] Tests cover the change and pass locally.
- [ ] User-facing changes add a fragment in `changelog.d/` (see
      [Changelog entries](#changelog-entries)).
- [ ] Docs are updated (US English).
- [ ] No secrets, private hostnames, internal IP addresses, real email addresses, or real data.
      Use `example.com`, `*.example.test`, and the [RFC 5737](https://www.rfc-editor.org/rfc/rfc5737)
      documentation ranges (`192.0.2.0/24`, `198.51.100.0/24`, `203.0.113.0/24`).
- [ ] No model weights, binaries, indices, or databases. Large artifacts are downloaded and
      verified by checksum, never committed.

A maintainer reviews every PR. We aim to respond within a week. If you hear nothing, feel free to ping.

### Changelog entries

Don't edit [CHANGELOG.md](CHANGELOG.md) in your pull request. For a user-facing change, add one
file under `changelog.d/`, so that open pull requests don't conflict in the changelog. Name it
`<issue>-<slug>.<type>.md`, for example `247-changelog-fragments.changed.md`, and write the entry
as it should appear in the changelog. [`changelog.d/README.md`](changelog.d/README.md) has the
naming and content rules. Check your file with `python3 tools/changelog.py check` (`py -3` on
Windows). `CHANGELOG.md` is assembled from these files at [release](#cut-a-release).

## Adding an agent

An agent ingests one kind of data source and answers search and ask requests over HTTP. Every
agent adds evaluation and maintenance work, so start with a
[new agent proposal](https://github.com/polder-ai/polder/issues/new?template=new_agent.yml) that
shows the questions it will answer that existing agents can't. New agents are disabled by default.

> [!IMPORTANT]
> Since ADR 0025 step 4b the gateway, the shared types, and the web app take the agents from the
> registry: every valid manifest under `agents/` is admitted, and the web app names an agent by its
> manifest's `display_name`. A new agent needs no change there, only the few rows of the table
> below. Use the `jira` agent as the reference for the agent itself.

### 1. The agent itself (`agents/<id>/`)

Copy the structure of `agents/jira` (the smallest agent):

- `agent.yaml`: id, port, entry points, `config_env` (`POLDER_<ID>_CONFIG`), languages, `contract`
  (`"1.0"`), `default_enabled` (`false` for a new agent), `capabilities` (`media`, `index-status`,
  `projects`, and so on; it must include `search`, or the gateway skips the manifest), and `auth`
  (`token_env` and `paths`) when routes need a token. The gateway reads it at startup and takes
  the default port from it. `tools/run-all.py` reads it too: it starts the console script whose
  target is `entrypoints.server` (`module:function`, so it must equal the `polder-<id>-server`
  script in `pyproject.toml`), on the manifest's `port`, and counts `config_env` only when it is
  `POLDER_<ID>_CONFIG`.
- `pyproject.toml`: package `polder-agent-<id>`, depends on `polder-sdk`, console scripts
  `polder-<id>-server`, `polder-<id>-pipeline`, `polder-<id>-rebuild-index`.
- `src/polder_agent_<id>/`: config loader (same load order as the other agents), fetcher and
  parser, `rag/` (embedder, index manager, search, synthesize), `server/app.py` (loopback only,
  `POST /v1/search`, `GET /v1/media/{media_id}` if the agent serves media, `GET /healthz` with
  `agent` and `contract`; no unversioned `/search`, `/ask`, or `/media/{id}`), `cli/`, and
  `locales/en` plus `locales/nl`.
- `config.example.yaml`: complete and runnable, `${ENV_VAR}` for secrets.
- `tests/`: offline unit tests; `README.md`: what it indexes, configuration, limitations.

Add `agents/<id>` to `members` under `[tool.uv.workspace]` in the root `pyproject.toml` and run
`uv lock`; a test fails until the list and the folders match. pytest, mypy, and ruff pick the new
directory up through their `agents/*` globs.

### 2. Platform wiring

| Where | What to add |
|---|---|
| `polder.yaml` | An `agents.<id>` block with `enabled: true` (and `endpoint`, `timeoutMs`, `topK` where the defaults do not fit) enables the agent: `default_enabled` counts only for the built-in agents, and a block without `enabled: true` leaves it off. In `polder.example.yaml`, add the block commented out, so the agent stays off by default. The environment overrides are `POLDER_AGENTS_<ID>_*`, with the hyphens of the id as underscores |
| `tools/run-all.yaml` | Nothing: once `polder.yaml` enables the agent, run-all starts it from its manifest as `<id>-agent` ([Agents and their manifests](docs/operations/run-all.md#agents-and-their-manifests)). Add an entry with `agent: <id>` only for what the defaults do not cover, such as `roles`, `index`, or an `env` |
| `tools/eval-media.py` | Only if the agent serves media: its id in `SOURCES`, and how a hit names its document in `hit_matches_doc` |

An id must match `AGENT_ID_PATTERN`, be at most `AGENT_ID_MAX_LENGTH` (40) characters, and must
not be one of `RESERVED_SOURCE_IDS` (`project`, `incognito`, `conversation`, `prj`, `inc`, `cnv`,
`gateway`, `fusion`, `fatal`, `manifests`, `constructor`); the gateway skips such a manifest. Roles grant the new agent like any other: an administrator adds it to the roles
that should see it.

Only an agent that ships with Polder as a built-in one, on by default and with translated names,
also adds its id to `BUILTIN_AGENT_IDS` in `packages/shared-types/src/index.ts` and in
`apps/api/src/config/agent-manifests.ts` (a spec pins them equal), its English label to
`BUILTIN_SOURCE_LABELS` in `apps/api/src/access/access.errors.ts`, and its texts to the web app:
`common.sources.<id>` in `apps/web/public/i18n/{en,nl}/common.json` (and those names to
`RESERVED_DISPLAY_NAMES` in `agent-manifests.ts`; a spec pins it),
`chat.thinking.phase.<id>Fetching/Done/Skipped` in `chat.json`, and the keys in
`thinking-indicator.component.ts` and `sources-list.component.ts`.

Optional: add the agent's overrides to the system profiles in `profiles/`, and list its modules in
the gradual-typing override in `pyproject.toml` (`[[tool.mypy.overrides]]`) if they are not yet
fully annotated.

### 3. Check

Run every check from [Running the checks locally](#running-the-checks-locally), start the stack
with `tools/run-all.py`, index a small synthetic corpus, and ask a question in the web app.

## Adding a system profile

A system profile is a sparse YAML overlay that tunes Polder for a hardware class: runtimes, models,
thread counts, batch sizes. Profiles may only override keys that already exist in the base
configuration. An unknown key is an error, not a no-op.

Profiles maintained by the project live in `profiles/`; contributed profiles go into
`profiles/community/`. The rules and every field are documented in
[`profiles/README.md`](profiles/README.md), and CI validates each profile against the agents'
example configurations.

A good profile PR includes:

- The hardware: CPU, RAM, GPU or accelerator, OS version, plus the hardware report
  ([how to save it](docs/operations/hardware-detection.md#saving-a-report-and-selecting-from-it)),
  pasted into the PR description or attached to the issue, never committed
- Only settings, no machine names, hostnames, or personal paths
- A separate `measured:` block with the date, tool versions, and the throughput you observed (for
  the inference server, `tools/bench-inference.py` prints it)
- Models with licenses that allow the intended use (check the model card)

## Style

- **Python:** 3.12+, type hints on public APIs, docstrings on modules and public functions, `ruff`
  for lint and format. Use dataclasses or Pydantic models for structured data. Use logging, not
  `print()`, in library code.
- **TypeScript:** strict mode, ESM, no `any` in public types.
- **Documentation:** US English, sentence-case headings, and runnable examples.
- **Configuration:** no hardcoded paths, hostnames, or thresholds in code. Put them in config, with
  secrets as `${ENV_VAR}` references.

## Releases (maintainers)

A release is a version-bump commit on `main` with an annotated tag on that commit. There is no
release branch for a normal release. The `/release` skill in `.claude/skills/release/SKILL.md`
walks through these steps for Claude Code.

### Version notations

Every workspace package carries the version, in two notations. Python packages (`pyproject.toml`)
and `agent.yaml` use [PEP 440](https://peps.python.org/pep-0440/), for example `0.2.0a1`.
`package.json` files use [SemVer](https://semver.org/), for example `0.2.0-alpha.1`. Git tags and
changelog headings use SemVer (`v0.2.0-alpha.1`). For a final release such as `0.2.0` both
notations are the same. Leave the workspace root `pyproject.toml` (`0.0.0`, not published) alone.

### Cut a release

1. Update `main` and check that CI passes on it:
   `git switch main && git pull --ff-only`.
2. Create a branch: `git switch -c chore/release-X.Y.Z`.
3. Bump the version in every package. This lists each place:

   ```bash
   git grep -n -E '^version|"version"' -- '*/pyproject.toml' '*/*/pyproject.toml' '*/package.json' '*/*/package.json' 'agents/*/agent.yaml'
   ```

   The list includes `packages/sdk/pyproject.toml` and `packages/launcher/pyproject.toml` (the
   `polder` command) next to the agents, services, and apps. Then run `uv lock` and check that the
   diff only changes Polder package versions.
4. Assemble [CHANGELOG.md](CHANGELOG.md), with the version in SemVer form. Preview first, then
   write (on Windows use `py -3`):

   ```bash
   python3 tools/changelog.py release X.Y.Z --dry-run
   python3 tools/changelog.py release X.Y.Z
   ```

   The script merges the files in `changelog.d/` with any entries already under **Unreleased**
   into `## [X.Y.Z] - YYYY-MM-DD` (today, or `--date`). It leaves an empty **Unreleased** heading
   above it, updates the compare links at the bottom, and deletes the merged files. Then edit the
   new section by hand to collapse the branch diary: one initiative is one entry, a regression
   fixed before the release is dropped, and dependency bumps are stated as the net change. Stage
   the result, including the deletions, with `git add CHANGELOG.md changelog.d`.
5. Run the [checks](#running-the-checks-locally) and the pre-release citation check. The citation
   check needs Polder running from this branch with the sample corpus indexed, as a fresh checkout
   does (see [Evaluation](docs/operations/evaluation.md#citation-check-before-a-release)):

   ```bash
   uv run python tools/eval_citations.py --questions eval/citations/release-questions.yaml \
     --runs 5 --delay 2 --markdown "${TMPDIR:-/tmp}/citations.md"
   ```

   It must exit 0 (no failed request). Paste its Overall table and its multi-source coherence line
   into the pull request and compare them with the previous release. When retrieval changed since
   the last release, also run the
   [retrieval evaluation](docs/operations/evaluation.md#retrieval-evaluation-per-agent) and
   compare it with the baseline of the profile. Then commit with
   `git commit -s -m "chore(release): X.Y.Z"` and open a pull request with the same title.
6. After the squash merge, tag the merge commit and push the tag:

   ```bash
   git switch main && git pull --ff-only
   git log -1 --format=%s        # must start with: chore(release): X.Y.Z (a squash merge adds " (#N)")
   git tag -a vX.Y.Z -m "Polder X.Y.Z"
   git push origin vX.Y.Z
   ```

Pushing the tag runs `.github/workflows/release.yml`. It builds the per-OS bundles and creates a
**draft** GitHub release with the ZIPs, their `.sha256` files, and the build provenance bundle
(`polder-X.Y.Z.intoto.jsonl`, which OpenSSF Scorecard counts as signed provenance). It publishes nothing: a
maintainer reviews the draft and publishes it. The Windows bundle must keep CPython's
`LICENSE.txt`, which passes the conditions for the Microsoft runtime on to users (see
`deploy/bundle/licenses/cpython/manifest.yaml` and #426). The workflow also checks that the tag is on
`main` and that it still points at the commit it built.

Write the release notes on the draft by hand, in two languages: US English (en-US) as the main
text, and a Dutch (nl-NL) version of it in a collapsed `<details>` block at the top, with the
summary "Lees dit in het Nederlands". Put `<a name="nederlands"></a>` right after the summary:
the Dutch website links to `#user-content-nederlands`, which opens the block. They replace the generated list of pull requests. Both
versions cover the download and start steps (extract the whole ZIP first), the highlights, the
fixes, the upgrade steps, and the known limitations. Use the previous release as the model.

A tag push runs the workflow as it exists at the tagged commit. So "draft only, built from
`main`" holds only if the repository limits who can create `v*` tags. Keep a tag ruleset on
`v*`: creation by maintainers only, no update, no deletion. Without this ruleset, anyone who can
push a tag can run their own version of the workflow.

The repository also has immutable releases turned on (Settings, Releases, "Enable release
immutability"); keep it on. Once a release is published, GitHub locks its files and its tag:
nobody can replace a ZIP or move the tag, and GitHub adds a release attestation. The title, the
notes, and the pre-release flag can still be edited. So every file goes onto the draft, as the
workflow does, and publishing is the last step. A wrong file in a published release needs a new
patch release, and the tag of a deleted release cannot be used again. Releases published before
the setting was turned on (0.1.0-beta.2 and older) are not locked.

After you publish the release, announce it in GitHub Discussions, in the **Announcements** category
(model: the post for 0.1.0-beta.2, [#219](https://github.com/polder-ai/polder/discussions/219)).
Title it `Polder X.Y.Z is out` (the SemVer form, as in the tag). Write it in US English from the
published release notes only: a short intro, the download link and the install guide, the new
things in a few bullets, a link to the release page and the changelog, and the same "Tell us what
breaks" links. Run `python3 tools/check_public_hygiene.py` on the text before you post it, with
`POLDER_PRIVATE_DENYLIST` set to the private denylist. Pin the new post in the web UI (the API
cannot pin) and unpin the previous release announcement, so the newest one is pinned.

Pull requests that change the bundle build also build the macOS bundle
(`.github/workflows/bundle.yml`), so a broken build shows up before a tag. It uploads nothing, and
it is not a required check: it runs only for those paths.

### Patch an older release line

Create a `release/X.Y` branch only when a release line older than `main` needs a patch. The fix
lands on `main` first. Then backport it through a pull request into the release branch:

```bash
git switch -c release/X.Y vX.Y.0
git push origin release/X.Y
git switch -c fix/backport-short-name release/X.Y
git cherry-pick -x <commit-on-main>
```

Open a pull request from the backport branch into `release/X.Y`. Then bump the version and update
the changelog in a second pull request into `release/X.Y`, as in steps 3 to 5 above, and tag
`vX.Y.Z` on the merge commit.

Changelog fragments come along with `git cherry-pick -x`. The same fragment stays on `main`, so
`main`'s next release lists it again; drop it there when you collapse the section if it adds
nothing.

A release line cut from a tag older than `tools/changelog.py` doesn't have the script. Take it
from `main` for this one run, and delete it again before you commit (on Windows use `py -3`):

```bash
git fetch origin
git restore --source=origin/main -- tools/changelog.py
python3 tools/changelog.py release X.Y.Z
rm tools/changelog.py
```

If that line has no `changelog.d/` directory, stage only `CHANGELOG.md`.
