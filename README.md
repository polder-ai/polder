<p align="center"><img src="docs/brand/polder-logo.svg" alt="Polder" width="320"></p>

<p align="center"><strong>Reclaim your AI from the cloud.</strong></p>

Polder is a local-first, self-hosted AI platform for organizations that want to use large language
models on their own data without handing that data to a cloud AI vendor. It runs open-weight models
on hardware you already own, keeps every service on infrastructure you control, and works fully
offline when it has to.

> [!IMPORTANT]
> **Status: alpha.** All v0.1 components are in the repository and their test suites pass. For
> you, alpha means:
>
> - The quickstart below has been verified end to end on macOS (Apple Silicon) with the
>   `cpu-16gb` profile and the file-share agent, and on Windows 11 (x86-64, AMD Ryzen AI Max) with
>   the same profile and agent, from a partly warm install. Linux has not been verified.
> - Some contracts (agent registry, generic OpenID Connect) are still being finalized. Expect
>   breaking changes until v0.1.0.
> - `main` is work in progress. Run a release tag, as the quickstart shows.
>
> See the [roadmap](docs/roadmap.md).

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
| **Pluggable** | Data sources are *agents* and hardware setups are *system profiles*. Three agents ship in the repository. Adding an agent means editing platform files as well ([CONTRIBUTING](CONTRIBUTING.md#adding-an-agent)). | Agents and profiles as plugins with a documented contract, added without touching the core. |
| **Hardware-aware** | Three profiles: `cpu-16gb` (any x86-64 or ARM64 machine, no GPU needed), `apple-silicon-36gb`, and `strix-halo-128gb` (AMD, Vulkan). Only `cpu-16gb` has been verified end to end, on macOS and on Windows 11. | A profile for NVIDIA GPUs. |
| **Vendor-neutral** | The inference and embedding clients speak the OpenAI-compatible API. Setup installs llama.cpp for that, and the file-share agent uses Ollama to classify documents. | More runtimes (vLLM, MLX, LM Studio) as plugins. They are not supported today. |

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
| Tooling | [`tools/`](tools) | Setup, process supervisor (`run-all.py`), model downloads, maintenance |
| Deployment | [`deploy/`](deploy) | Hardened systemd unit for inference, Windows scheduled tasks |

The design rationale lives in [`docs/architecture/overview.md`](docs/architecture/overview.md) and
the [architecture decision records](docs/adr/).

## Quickstart

This is the short version of the [first-answer tutorial](docs/first-answer.md), which explains each
step and what to do when one fails. Install these first: Git, Python 3.12 (to run the setup
script), [uv](https://docs.astral.sh/uv/) 0.9 or newer, Node.js 24 LTS with Corepack, a C/C++
toolchain for one native Node module, and [Ollama](https://ollama.com), installed and running. The
tutorial lists the checks, the Windows commands, and what the download and the disk space cost.
On Windows (PowerShell) the commands differ in three places: `py -3 tools/setup.py …` for setup,
`uv run python tools/run-all.py --profile cpu-16gb` to start, and
`$env:POLDER_PROFILE = "cpu-16gb"` instead of `export`. The tutorial shows every difference.

```bash
git clone https://github.com/polder-ai/polder.git
cd polder
git checkout "$(git describe --tags --abbrev=0)"
corepack enable
python3 tools/setup.py --profile cpu-16gb --with-ollama
python3 tools/run-all.py --profile cpu-16gb      # keep it running
```

In a second terminal in the same folder, index the sample documents:

```bash
export POLDER_PROFILE=cpu-16gb
uv run polder-filesystem-pipeline
```

Open <http://127.0.0.1:3000> and ask: *How quickly must the on-call engineer acknowledge a SEV1
page?* The answer cites `oncall-runbook.md`. Press Ctrl+C in the first terminal to stop. Platform
settings live in [`polder.example.yaml`](polder.example.yaml); copy it to `polder.yaml` to change
them. See [what lives where](docs/what-lives-where.md), [troubleshooting](docs/troubleshooting.md),
[deployment](docs/deployment.md), the [process supervisor](docs/operations/run-all.md), and
[how to report a problem](docs/operations/reporting-a-problem.md).

## Development

```bash
corepack enable               # makes pnpm available at the pinned version
uv sync --all-packages        # Python workspace and dev tools
pnpm install                  # TypeScript workspace
uv run pytest                 # Python tests
pnpm -r test                  # TypeScript tests
uv run mkdocs serve           # documentation site
```

If `corepack enable` fails, see [CONTRIBUTING](CONTRIBUTING.md#development-setup).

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
