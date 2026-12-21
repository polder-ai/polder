<p align="center"><img src="docs/brand/polder-logo.svg" alt="Polder" width="320"></p>

<p align="center"><strong>Reclaim your AI from the cloud.</strong></p>

<p align="center">
  <a href="https://github.com/polder-ai/polder/releases"><img src="https://img.shields.io/github/v/release/polder-ai/polder?include_prereleases&amp;sort=semver&amp;label=release" alt="Latest release"></a>
  <a href="LICENSE"><img src="https://img.shields.io/github/license/polder-ai/polder" alt="License: Apache-2.0"></a>
  <a href="https://www.bestpractices.dev/projects/18104"><img src="https://www.bestpractices.dev/projects/18104/badge" alt="OpenSSF Best Practices"></a>
</p>

Polder is a local-first, self-hosted AI platform for organizations that want to use large language
models on their own data without handing that data to a cloud AI vendor. It runs open-weight models
on hardware you already own, keeps every service on infrastructure you control, and works fully
offline when it has to.

<p align="center">
  <a href="https://polder-ai.com/#clips"><img src="docs/images/cited-answer.jpg" alt="The Polder web app answers &quot;How quickly must on-call acknowledge a SEV1 page?&quot; with &quot;within 10 minutes&quot;, cites oncall-runbook.md, and lists the sample documents it drew on under Sources." width="800"></a>
  <br>
  <em>A real answer over the bundled sample documents, from a screen recording of 0.1.0-beta.4.
  <a href="https://polder-ai.com/#clips">Watch six short clips</a>: ask, add a file to a chat, calculate over your documents, ask for a diagram, rebrand, and follow indexing.</em>
</p>

> [!IMPORTANT]
> **Status: release candidate (0.1.0-rc.1).** All v0.1 components are in the repository and their
> test suites pass. For you, this pre-release means:
>
> - **Downloads.** A ZIP for Windows 11 (x86-64) and one for macOS on Apple silicon, from the
>   [releases page](https://github.com/polder-ai/polder/releases). They need no Git, Python, or
>   Node.js. The builds are **not signed**, so Windows and macOS warn you the first time; the
>   [install guide](docs/install.md) shows how to continue and how to check the download. Linux is
>   best effort: there is no download, and you run Polder from a Git checkout.
> - The quickstart below has been verified end to end on macOS (Apple Silicon) with the
>   `cpu-16gb` profile and the file-share agent, and on a Windows 11 laptop (x86-64) with
>   the same profile and agent, from a partly warm install. Linux has not been verified.
> - Some contracts are still being finalized: the agent contract v1 (the manifest registry works;
>   [ADR 0025](docs/adr/0025-agent-contract-v1-and-registry.md) is still proposed) and generic
>   OpenID Connect (planned). Expect breaking changes until v0.1.0.
> - `main` is work in progress. Run a release tag, as the quickstart shows.
>
> See the [roadmap](docs/roadmap.md) and the [known issues](docs/known-issues.md).

## Why "Polder"?

A polder is land reclaimed from the sea and protected by dikes. Polder does the same for your AI
stack: it brings it back from the cloud and keeps your data behind your own walls. The Dutch
*polder model*, which means reaching decisions through consensus, is also how we want this project to grow.

## Principles

Each principle says what the software does today and what it aims for. The roadmap tracks the
gap.

| Principle | Today | Goal |
|---|---|---|
| **Local-first** | Inference, embeddings, and retrieval run on your machine. Agents and internal services refuse to bind anywhere but loopback. | Unchanged. |
| **Offline-capable** | No telemetry. Services never download models at runtime. Setup downloads pinned, checksum-verified files once from an allow-list of Hugging Face hosts, or imports them from an [offline model pack](docs/operations/model-downloads.md). | Documented air-gapped deployments. |
| **Pluggable** | Data sources are *agents* and hardware setups are *system profiles*. Three agents ship in the repository. A new agent is a folder with an `agent.yaml` manifest, switched on with `agents.<id>.enabled: true` in `polder.yaml`; the gateway, run-all, and the web app pick it up without platform edits ([CONTRIBUTING](CONTRIBUTING.md#adding-an-agent)). | The agent contract frozen at 0.1.0 ([ADR 0025](docs/adr/0025-agent-contract-v1-and-registry.md), still proposed). |
| **Hardware-aware** | Ten profiles. Serving: `cpu-16gb` (any x86-64 or ARM64 machine, no GPU needed), `cpu-32gb` and `cpu-48gb` (the same with more memory, not measured yet), `apple-silicon-16gb`, `apple-silicon-32gb`, `apple-silicon-48gb`, and `apple-silicon-64gb` (Metal, by memory class), and `amd-unified-64gb` (AMD, Vulkan). Ingest: `apple-silicon-36gb` and `strix-halo-128gb`. `--profile auto` picks the serving profile that fits. Only `cpu-16gb` has been verified end to end, on macOS and on Windows 11. | A profile for NVIDIA GPUs. |
| **Vendor-neutral** | The inference and embedding clients speak the OpenAI-compatible API. Setup installs llama.cpp for that, and the file-share agent classifies documents on the same llama.cpp inference server. Ollama is an optional classifier backend. | More runtimes (vLLM, MLX, LM Studio) as plugins. They are not supported today. |

## Architecture (today)

```
            ┌──────────────────────────── your network ────────────────────────────┐
  browser ──┤  web (Angular) ──> api gateway (NestJS) ──> fusion ──> local LLM       │
            │                         │                    │                         │
            │                         ├──> agent: file shares ──┐                    │
            │                         ├──> agent: wiki export ──┼──> embeddings      │
            │                         └──> agent: issue tracker ┘   + vector shards  │
            └──────────────────────────────────────────────────────────────────────┘
```

| Component | Location | Purpose |
|---|---|---|
| Python SDK | [`packages/sdk`](packages/sdk) | Shared config, profiles, inference and embedding clients, chunking, shard storage |
| Shared types | [`packages/shared-types`](packages/shared-types) | TypeScript contracts shared by the web app, API, and agents |
| Agents | [`agents/`](agents) | `filesystem`, `confluence`, and `jira`: ingest a source, keep vector shards, answer over HTTP |
| Services | [`services/`](services) | Fusion (grounded, cited answers), reranking, document tools |
| Apps | [`apps/`](apps) | Web UI (Angular) and API gateway (NestJS) |
| System profiles | [`profiles/`](profiles) | Hardware-specific overlays (runtimes, models, threads, batch sizes) |
| Launcher | [`packages/launcher`](packages/launcher) | The `polder` command: start, stop, status, index, logs, doctor |
| Tooling | [`tools/`](tools) | Setup, process supervisor (`run-all.py`), model downloads, maintenance |
| Deployment | [`deploy/`](deploy) | Hardened systemd unit for inference, Windows scheduled tasks |

The design rationale lives in [`docs/architecture/overview.md`](docs/architecture/overview.md) and
the [architecture decision records](docs/adr/).

## Quickstart

> Not a developer? The beta downloads for Windows and macOS need no Git, Python, or Node.js. See
> [Install Polder (beta)](docs/install.md), or [Polder without a terminal](docs/no-terminal.md) if
> you have never opened a terminal. The steps below run Polder from a Git checkout.

This is the short version of the [first-answer tutorial](docs/first-answer.md), which explains each
step and what to do when one fails.

1. **Install the prerequisites:** Git, Python 3.12 (to run the setup script),
   [uv](https://docs.astral.sh/uv/) 0.9 or newer, Node.js 26 LTS (22.22.3+ on the 22 line, or
   24.15+, also run Polder), pnpm, and a C/C++ toolchain for one native Node module.
   [Ollama](https://ollama.com) is optional: you need it only for the `ollama` classifier backend
   or for vision OCR. The tutorial lists the checks, the Windows commands, and what the download
   and the disk space cost. Node.js 26 ships no Corepack: install pnpm with
   `npm install -g pnpm@<version>`, the version after `pnpm@` in `packageManager` in
   `package.json`. Setup and `polder doctor` print the exact command. On Node.js 22 and 24,
   `corepack enable` does the same.
2. **Set up** (on Windows, `py -3` in place of `python3`):

   ```bash
   git clone https://github.com/polder-ai/polder.git
   cd polder
   git checkout "$(git describe --tags --abbrev=0)"
   python3 tools/setup.py --profile auto
   ```

   The ingest profiles `apple-silicon-36gb` and `strix-halo-128gb` run no inference server, so they
   keep Ollama as the classifier. `auto` never picks them. If you choose one with `--profile`,
   install Ollama, start it, and add `--with-ollama`.

3. **Start Polder** with `uv run polder start`, or double-click `Polder.command` (macOS) or
   `Polder.cmd` (Windows). It starts everything in the background and opens
   <http://127.0.0.1:3000> when Polder is ready. Then index the sample documents:

   ```bash
   uv run polder index
   ```

Ask: *How quickly must the on-call engineer acknowledge a SEV1 page?* The answer cites
`oncall-runbook.md`. `uv run polder status` shows what runs, `uv run polder stop` stops Polder
cleanly, and `uv run polder doctor` says how to fix what is missing. Developers who want every
service's output in their terminal still run `python3 tools/run-all.py --profile auto` (Windows:
`uv run python tools/run-all.py --profile auto`) and stop it with Ctrl+C. Platform settings live
in [`polder.example.yaml`](polder.example.yaml); copy it to `polder.yaml` to change them. See
[what lives where](docs/what-lives-where.md), [troubleshooting](docs/troubleshooting.md),
[deployment](docs/deployment.md), the [process supervisor](docs/operations/run-all.md), and
[how to report a problem](docs/operations/reporting-a-problem.md).

## Development

```bash
uv sync --all-packages        # Python workspace and dev tools
pnpm install                  # TypeScript workspace
uv run pytest                 # Python tests
pnpm -r test                  # TypeScript tests
uv run mkdocs serve           # documentation site
```

This block assumes `pnpm` is installed at the version that `packageManager` pins. The API unit
tests need Node.js 24.9 or newer. For the pnpm install steps, including Corepack on Node.js 22 and
24, see [CONTRIBUTING](CONTRIBUTING.md#development-setup).

## Contributing

Contributions are welcome, especially new agents, system profiles for hardware we don't have, and
documentation. Start with [CONTRIBUTING.md](CONTRIBUTING.md). We use trunk-based development:
open pull requests against `main`. All commits need a DCO sign-off (`git commit -s`).

Please read our [Code of Conduct](CODE_OF_CONDUCT.md). Report vulnerabilities privately as described
in [SECURITY.md](SECURITY.md).

## License

Polder is licensed under the [Apache License 2.0](LICENSE). Model weights are not part of this
repository and remain subject to their own licenses. The licenses of the third-party packages
Polder installs are listed in [THIRD-PARTY-LICENSES.md](THIRD-PARTY-LICENSES.md); the one AGPL
dependency (PyMuPDF) is an optional extra that is never installed by default, and the file-share
agent needs it for OCR of scanned PDFs. Confluence and Jira are trademarks of their owners (see
[NOTICE](NOTICE)).
