# Roadmap

This roadmap describes intent, not commitments. Discuss changes in
[GitHub Discussions](https://github.com/polder-ai/polder/discussions). A ticked item exists in the
repository today; it does not mean the item is verified on every platform. The ticks were last
checked against the code on 2026-12-03.

## v0.1.0: first usable release

**Goal:** a new user can run Polder on a laptop from the README alone, index a folder of
documents, and chat with cited answers.

- [x] Repository skeleton: license, governance, branch model, documentation source (MkDocs)
- [x] CI and security scanning on GitHub Actions: Python checks on Linux, macOS, and Windows,
      TypeScript checks on Linux and Windows, the docs build, the public hygiene check, and a
      secret scan (`.github/workflows/`). CodeQL, dependency review, and OpenSSF Scorecard run now
      that the repository is public
- [x] `polder-sdk` core modules: system profiles, device detection, inference and embedding
      clients, VLM OCR, chunking, retrieval helpers, shard metadata and reuse, media store,
      locale catalogs, platform config
- [ ] Agent contract v1 and registry (agents are still listed in the gateway): `agent.yaml`
      manifest, HTTP API (OpenAPI), shared contract test suite, and a `Document` type with
      required metadata (timestamps, author, source URL, access list)
- [ ] Document-level access control: hits are filtered by the caller's groups *before* ranking
- [ ] Guardrail pipeline (rule-based, local): prompt-injection heuristics, PII redaction, graceful
      fallback answers
- [ ] Tracing with OpenTelemetry, off by default and exported only to a self-hosted collector
- [ ] Evaluation sets per agent (synthetic corpus + questions) and an end-to-end citation check
- [x] Agents: file shares (PDF, Office, HTML, plain text, Markdown), wiki exports, issue-tracker
      backups. OCR of scanned PDFs and images needs the optional `ocr` extra and the Tesseract
      binary; for scanned PDFs in the file-share agent it also needs the AGPL-licensed
      `pdf-fallback-agpl` extra
- [x] Services: answer fusion with citation validation, cross-encoder reranking, document tools
- [x] Web UI and API gateway with OIDC (Keycloak-compatible) and a local single-user mode
- [ ] Generic OpenID Connect discovery and claim-to-role mapping
- [x] System profiles: CPU-only (`cpu-16gb`), Apple Silicon (`apple-silicon-16gb`,
      `apple-silicon-32gb`, `apple-silicon-36gb`), AMD unified memory (`amd-unified-64gb`,
      `strix-halo-128gb`). Only `cpu-16gb` has been run end to end, on macOS and Windows 11
- [x] A published profile schema (`profiles/schema.json`)
- [ ] System profile for NVIDIA GPUs
- [x] Process supervisor for native installs
- [ ] `docker compose` quickstart
- [x] English UI with an i18n layer (Dutch included)

## Beta: Polder for people who are not developers

**Goal:** a person who has never opened a terminal installs one file, starts Polder, and gets a
cited answer. Work is tracked in the
[beta.1 milestone](https://github.com/polder-ai/polder/milestone/1) (done) and the
[beta.2 milestone](https://github.com/polder-ai/polder/milestone/2). The decisions behind it are in
[ADR 0006](adr/0006-packaging-and-desktop-shell.md) and
[ADR 0014](adr/0014-signing-and-distribution.md).

### beta.1: a launcher and a bundle

Shipped in 0.1.0-beta.1:

- [x] A per-user data directory for config, models, indexes, and logs
      ([ADR 0007](adr/0007-per-user-data-directory.md))
- [x] The gateway serves the web app on one address
- [x] An assistant persona with a configurable name
- [x] Hardware detection and automatic profile selection (`--profile auto`)
- [x] Allow-listed, resumable model downloads and offline model packs
- [x] The `polder` launcher with a clean stop
- [x] Runtime settings with a local admin
- [x] Brand colors with a contrast check
- [x] A diagnostics report and a beta issue form
- [x] A setup wizard in the web app ([#48](https://github.com/polder-ai/polder/issues/48))
- [x] One bundle per operating system, without a preinstalled Python, Node.js, or C toolchain:
      Windows x86-64 and macOS Apple silicon, built by the release workflow from a tag, with an
      [install guide](install.md) ([#49](https://github.com/polder-ai/polder/issues/49))
- [x] Logo upload, a favicon set, and a palette proposal
      ([#50](https://github.com/polder-ai/polder/issues/50))
- [x] Classify documents without Ollama by default
      ([#51](https://github.com/polder-ai/polder/issues/51))
- [x] Private projects: upload your own documents and ask questions about them
      ([Projects](projects.md), [ADR 0017](adr/0017-projects.md))
- [x] Private data folders on Windows, and the owner-only checks that go with them
- [x] Verify the beta.1 features on real hardware
      ([#52](https://github.com/polder-ai/polder/issues/52))
- [x] A security review of beta.1 ([#53](https://github.com/polder-ai/polder/issues/53))

### beta.2: Node.js 26, a smaller web app, and a stricter sign-in

Shipped in 0.1.0-beta.2. The [beta.2 milestone](https://github.com/polder-ai/polder/milestone/2)
holds the issues.

- [x] Node.js 26 LTS is the bundled and recommended Node.js, and the bundle build runs a pinned
      pnpm tarball instead of Corepack, because Node.js 25 and newer ship no Corepack
      ([#161](https://github.com/polder-ai/polder/issues/161),
      [#162](https://github.com/polder-ai/polder/issues/162))
- [x] CI tested Node.js 24 next to 26 during the move, and the TypeScript tests also run on macOS
      ([#163](https://github.com/polder-ai/polder/issues/163))
- [x] Findings from the Windows test of the Node.js 26 bundle: local builds are named after the
      SDK version plus the short commit, `doctor` points a bundle at the setup wizard for missing
      models, and `Polder.cmd` waits for a key only after a failed start
      ([#164](https://github.com/polder-ai/polder/issues/164))
- [x] The gateway serves precompressed web assets, and the web app drops `ngx-markdown` and
      `zone.js` ([#188](https://github.com/polder-ai/polder/issues/188),
      [#189](https://github.com/polder-ai/polder/issues/189),
      [#191](https://github.com/polder-ai/polder/issues/191))
- [x] Web bundle budgets, a chunk-size report in CI, and a decision to keep Angular
      ([#190](https://github.com/polder-ai/polder/issues/190),
      [#192](https://github.com/polder-ai/polder/issues/192),
      [ADR 0018](adr/0018-web-ui-framework.md))
- [x] Keycloak hardening: a pinned token algorithm (`identity.keycloak.tokenAlgorithms`), a
      required `exp`, an `azp` check, a clock tolerance, and a limit on YAML aliases in the
      config. See the [changelog](https://github.com/polder-ai/polder/blob/main/CHANGELOG.md)
- [ ] Still open from the Node.js 26 check ([#164](https://github.com/polder-ai/polder/issues/164)):
      the macOS bundle in a clean standard account, and a Microsoft Defender scan of the Windows
      bundle

### Next beta: a desktop app and signed installers

Not started. [ADR 0006](adr/0006-packaging-and-desktop-shell.md) and
[ADR 0014](adr/0014-signing-and-distribution.md) describe the intent. There is no date and no
version number yet.

- [ ] A desktop shell with a tray or menu-bar icon, so closing the browser tab no longer leaves
      Polder running unseen
- [ ] Signed Windows installers, through SignPath Foundation once the project meets its
      requirements ([ADR 0014](adr/0014-signing-and-distribution.md)). macOS builds stay unsigned
      until launch
- [ ] Documentation for non-developers that assumes no terminal. The unsigned-build steps are in
      the [install guide](install.md)
- [ ] More profiles verified on real hardware

## v0.2.0: monitoring and domain packs

- [ ] Feed monitor agent: watches RSS and Atom feeds and other public sources you configure, and
      classifies new items with a local LLM
- [ ] Domain packs: taxonomy, prompts, keywords, and sources as configuration, with a gold
      evaluation set per pack
- [ ] Digest service: scheduled summaries and operational alerts over email, Slack, and Teams
- [ ] Hybrid retrieval (BM25 plus dense with reciprocal rank fusion)
- [ ] Structure-aware parsing: tables and heading paths preserved in chunks
- [ ] Optional local embedding- or LLM-based guardrails
- [ ] Answer feedback (opt-in) that flows back into the evaluation sets
- [ ] Bounded concurrency with backpressure, request deadlines, and schema-constrained decoding
      for every structured LLM output

## Later

- More runtimes as plugins (vLLM, MLX, LM Studio)
- Query routing across agents, and model routing per system profile (small model for routing and
  classification, larger model for synthesis)
- Signed releases and SBOMs for every image
- Helm chart
