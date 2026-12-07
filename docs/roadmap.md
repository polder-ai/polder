# Roadmap

This roadmap describes intent, not commitments. Discuss changes in
[GitHub Discussions](https://github.com/polder-ai/polder/discussions). A ticked item exists in the
repository today; it does not mean the item is verified on every platform. The ticks were last
checked against the code on 2026-12-07.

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
[beta.1 milestone](https://github.com/polder-ai/polder/milestone/1),
[beta.2 milestone](https://github.com/polder-ai/polder/milestone/2), and
[beta.3 milestone](https://github.com/polder-ai/polder/milestone/3) (all done) and the
[beta.4 milestone](https://github.com/polder-ai/polder/milestone/4). The decisions behind it are in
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

### beta.3: older Office files, indexing progress, and profile tools

Shipped in 0.1.0-beta.3. The [beta.3 milestone](https://github.com/polder-ai/polder/milestone/3)
holds the issues.

- [x] `.doc` and `.xls` are read by built-in readers instead of LibreOffice, projects accept them as
      uploads, and files Polder cannot read get the status `unsupported` instead of a retry on every
      run ([#237](https://github.com/polder-ai/polder/issues/237),
      [ADR 0019](adr/0019-built-in-legacy-office-readers.md))
- [x] The setup wizard and a new Administration page show how far indexing is and which folders
      global search covers ([#225](https://github.com/polder-ai/polder/issues/225))
- [x] Setup wizard fixes: a copy-path hint and quoted paths in the folder step, the documents folder
      shown instead of a raw placeholder, and a restart of the documents agent when the folder
      changes ([#226](https://github.com/polder-ai/polder/issues/226),
      [#215](https://github.com/polder-ai/polder/issues/215),
      [#224](https://github.com/polder-ai/polder/issues/224))
- [x] A file that returns after a run in which it was missing is searchable again
      ([#259](https://github.com/polder-ai/polder/issues/259))
- [x] Documents of a documents folder that was removed from the configuration, or whose key was
      renamed, leave search after the next index run
      ([#273](https://github.com/polder-ai/polder/issues/273))
- [x] The chat input looks like a chat app, with a "+" menu and a Stop button, and the web app uses
      the configured product and assistant names
      ([#246](https://github.com/polder-ai/polder/issues/246),
      [#248](https://github.com/polder-ai/polder/issues/248))
- [x] Profile tools: `profile select --report` picks a profile from a saved hardware report,
      `tools/bench-inference.py` measures the inference server, and setup and `polder doctor` warn
      when a profile's models do not fit in memory
      ([#228](https://github.com/polder-ai/polder/issues/228),
      [#229](https://github.com/polder-ai/polder/issues/229),
      [#230](https://github.com/polder-ai/polder/issues/230))
- [x] System profile `apple-silicon-16gb` for Macs with 16 to 24 GB, recommended automatically. It
      has no measurements yet ([#231](https://github.com/polder-ai/polder/issues/231))
- [x] `Polder.command` no longer waits for Return after `status`, `stop`, and other terminal
      commands, and `pnpm test` in `apps/api` names the Node.js version it needs
      ([#214](https://github.com/polder-ai/polder/issues/214),
      [#223](https://github.com/polder-ai/polder/issues/223))
- [x] Project housekeeping: CI skips code jobs on documentation-only pull requests, reruns a job
      that never got a runner, and drops the Node.js 24 job; changelog entries are files in
      `changelog.d/`; releases become immutable
      ([#163](https://github.com/polder-ai/polder/issues/163),
      [#216](https://github.com/polder-ai/polder/issues/216),
      [#221](https://github.com/polder-ai/polder/issues/221),
      [#247](https://github.com/polder-ai/polder/issues/247))
- [x] A CodeQL triage and a stricter media store: ids must be 64 lowercase hex characters, and paths
      must stay inside the media folder ([#220](https://github.com/polder-ai/polder/issues/220))

### beta.4: find and control Polder, upload from the chat

Planned. The [beta.4 milestone](https://github.com/polder-ai/polder/milestone/4) holds the issues.
Nothing below exists yet.

- [ ] Find and start Polder from the Windows Start menu and search
      ([#234](https://github.com/polder-ai/polder/issues/234)), and from Spotlight and Launchpad
      through a `Polder.app` in the macOS bundle
      ([#235](https://github.com/polder-ai/polder/issues/235))
- [ ] A status icon in the Windows tray and the macOS menu bar, so closing the browser tab no longer
      leaves Polder running unseen ([#236](https://github.com/polder-ai/polder/issues/236))
- [ ] Upload from the chat input: into the selected project, into the shared documents folder for
      administrators, and into a personal inbox for others
      ([#249](https://github.com/polder-ai/polder/issues/249),
      [#250](https://github.com/polder-ai/polder/issues/250),
      [#251](https://github.com/polder-ai/polder/issues/251))
- [ ] Incognito chat: questions and files are removed from Polder when the session ends
      ([#252](https://github.com/polder-ai/polder/issues/252))
- [ ] An administrator switch that detects an installed LibreOffice and opts in to it for `.doc` and
      `.xls` ([#239](https://github.com/polder-ai/polder/issues/239))
- [ ] A hard time and memory limit per parse, and no retry of unchanged failed files
      ([#244](https://github.com/polder-ai/polder/issues/244))
- [ ] Files indexed while the inference server is down are classified again instead of staying in
      the fallback domain ([#260](https://github.com/polder-ai/polder/issues/260))
- [ ] Settings and setup wizard fixes: translated job step names and a reason for a refused folder
      path, the product name in the wizard's sentences, a refused `{{` or `}}` in a product name,
      putting a name back to its default, one error for an unreachable answer model, and the chat
      header on a narrow screen ([#261](https://github.com/polder-ai/polder/issues/261),
      [#269](https://github.com/polder-ai/polder/issues/269),
      [#268](https://github.com/polder-ai/polder/issues/268),
      [#271](https://github.com/polder-ai/polder/issues/271),
      [#272](https://github.com/polder-ai/polder/issues/272),
      [#274](https://github.com/polder-ai/polder/issues/274))
- [ ] `cpu-16gb` no longer says the model runs on the processor on Apple Silicon
      ([#263](https://github.com/polder-ai/polder/issues/263))
- [ ] Project housekeeping: the OpenSSF Best Practices badge
      ([#217](https://github.com/polder-ai/polder/issues/217)) and three test fixes
      ([#262](https://github.com/polder-ai/polder/issues/262),
      [#264](https://github.com/polder-ai/polder/issues/264),
      [#270](https://github.com/polder-ai/polder/issues/270))

### Later betas: a desktop app and signed installers

Not started. [ADR 0006](adr/0006-packaging-and-desktop-shell.md) and
[ADR 0014](adr/0014-signing-and-distribution.md) describe the intent. There is no date and no
version number yet. The tray and menu-bar icon moved to beta.4.

- [ ] A desktop shell around Polder ([ADR 0006](adr/0006-packaging-and-desktop-shell.md))
- [ ] Signed Windows installers, through SignPath Foundation once the project meets its requirements
      ([ADR 0014](adr/0014-signing-and-distribution.md)). macOS builds stay unsigned until launch
- [ ] Documentation for non-developers that assumes no terminal. The unsigned-build steps are in the
      [install guide](install.md)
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
