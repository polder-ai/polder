# Roadmap

This roadmap describes intent, not commitments. It follows the
[GitHub milestones](https://github.com/polder-ai/polder/milestones): every open item has an issue,
and the issue's milestone says which release it is meant for. If this page and GitHub differ, GitHub
is right and this page gets fixed. Plans are checked again at the start of each release, so an item
can still move or be dropped. Discuss changes in
[GitHub Discussions](https://github.com/polder-ai/polder/discussions). A ticked item exists in the
repository today; it does not mean the item is verified on every platform. The ticks were last
checked against the code on 2026-12-27.

## v0.1.0: first usable release

**Goal:** a new user can run Polder on a laptop from the README alone, index a folder of
documents, and chat with cited answers.

In the repository today:

- [x] Repository skeleton: license, governance, branch model, documentation source (MkDocs)
- [x] CI and security scanning on GitHub Actions: Python checks on Linux, macOS, and Windows,
      TypeScript checks on Linux and Windows, the docs build, the public hygiene check, and a
      secret scan (`.github/workflows/`). CodeQL, dependency review, and OpenSSF Scorecard run now
      that the repository is public
- [x] `polder-sdk` core modules: system profiles, device detection, inference and embedding
      clients, VLM OCR, chunking, retrieval helpers, shard metadata and reuse, media store,
      locale catalogs, platform config
- [x] Agents: file shares (PDF, Office, HTML, plain text, Markdown), wiki exports, issue-tracker
      backups. OCR of scanned PDFs and images needs the optional `ocr` extra and the Tesseract
      binary; for scanned PDFs in the file-share agent it also needs the AGPL-licensed
      `pdf-fallback-agpl` extra
- [x] Services: answer fusion with citation validation, cross-encoder reranking, document tools
- [x] Web UI and API gateway with OIDC (Keycloak-compatible) and a local single-user mode
- [x] System profiles: CPU-only (`cpu-16gb`, `cpu-32gb`, `cpu-48gb`), Apple Silicon (`apple-silicon-16gb`,
      `apple-silicon-32gb`, `apple-silicon-48gb`, `apple-silicon-64gb`, `apple-silicon-36gb`),
      AMD unified memory (`amd-unified-64gb`, `strix-halo-128gb`). Only `cpu-16gb` has been run end
      to end, on macOS and Windows 11
- [x] A published profile schema (`profiles/schema.json`)
- [x] Process supervisor for native installs
- [x] English UI with an i18n layer (Dutch included)

What shipped in 0.1.0 is listed under [0.1.0-rc.1](#010-rc1-release-candidate) and
[0.1.0](#010-final-release) below, and the fixes after it under [0.1.1](#011-fixes).

## Beta: Polder for people who are not developers

**Goal:** a person who has never opened a terminal installs one file, starts Polder, and gets a
cited answer. Work is tracked in the
[beta.1 milestone](https://github.com/polder-ai/polder/milestone/1),
[beta.2 milestone](https://github.com/polder-ai/polder/milestone/2),
[beta.3 milestone](https://github.com/polder-ai/polder/milestone/3), and
[beta.4 milestone](https://github.com/polder-ai/polder/milestone/4) (all done). The decisions behind it are in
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

Two checks from the Node.js 26 test ([#164](https://github.com/polder-ai/polder/issues/164)) were not
done and moved to beta.4, then to 0.1.0-rc.1. [#277](https://github.com/polder-ai/polder/issues/277) passed in
rc.1; [#278](https://github.com/polder-ai/polder/issues/278) moved to Later.

### beta.3: older Office files, indexing progress, and profile tools

Shipped in 0.1.0-beta.3. The [beta.3 milestone](https://github.com/polder-ai/polder/milestone/3)
holds the issues.

New in short:

- **Older Office files.** Polder reads Word `.doc` and Excel `.xls` files by itself, offline, on
  every platform. It takes the text and the numbers, not the pictures.
- **How far indexing is.** The setup wizard and a new Indexing page for administrators show how
  many files are done, how many failed, and whether the run finished.
- **Your name on it.** The product name you set replaces the "Workspace" header, and the
  assistant's name appears in the question box, on the welcome screen, and above every answer.
- **A familiar question box.** A "+" menu to analyze a PDF, a Stop button where Send was, and the
  project choice right below the box.
- **Easier folder setup.** The wizard shows how to copy a folder's path and accepts a path pasted
  with quotes around it.
- **Search keeps up with your folders.** Documents of a folder you replaced drop out, and files
  that went missing and came back are found again.

In detail:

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
      has its model measured on one 64 GB Mac only
      ([#231](https://github.com/polder-ai/polder/issues/231))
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

Shipped in 0.1.0-beta.4 on 2026-12-13. The
[beta.4 milestone](https://github.com/polder-ai/polder/milestone/4) holds the issues. The OpenSSF
Best Practices badge moved to 0.1.0-rc.1.

New in short:

- **Easier to start.** Find Polder in the Windows Start menu, or with Spotlight and in Apps on a
  Mac. A small icon in the Windows taskbar or the Mac menu bar shows whether Polder is running and
  lets you start or stop it. The setup steps use your own product name and say why a folder is
  refused.
- **Upload and chat.** Add a file to your project straight from the chat and see when it is ready.
  Administrators can add a file for everyone. A file added to a normal chat stays with that chat.
- **Privacy.** An incognito chat: what you ask and add there is deleted from Polder when you leave.
- **A better fit for your computer.** The wizard shows the size of every profile and can test how
  fast your computer answers. Macs with 48 GB or more get a larger model.
- **Quality.** One broken file can no longer hold up the rest, files read while the model was off
  get sorted again, an installed LibreOffice can be used for old Word and Excel files if you switch
  it on, and a question about a project draws on all of its documents.

In detail:

- [x] Find and start Polder from the Windows Start menu and search
      ([#234](https://github.com/polder-ai/polder/issues/234)), and from Spotlight and Apps
      (Launchpad before macOS 26) through a `Polder.app` in the macOS bundle
      ([#235](https://github.com/polder-ai/polder/issues/235)). On a Mac, an uploaded logo does not
      change the icons yet
- [x] A status icon in the Windows tray and the macOS menu bar, so closing the browser tab no longer
      leaves Polder running unseen ([#236](https://github.com/polder-ai/polder/issues/236))
- [x] A file added to a normal chat answers the question, and stays with the chat for later
      questions ([#413](https://github.com/polder-ai/polder/issues/413))
- [x] Upload from the chat input: into the selected project, into the shared documents folder for
      administrators, and into a personal inbox for others
      ([#249](https://github.com/polder-ai/polder/issues/249),
      [#250](https://github.com/polder-ai/polder/issues/250),
      [#251](https://github.com/polder-ai/polder/issues/251); proposed design in
      [ADR 0020](adr/0020-upload-targets-and-incognito-sessions.md)); all three exist
      ([Add to the shared documents](shared-uploads.md),
      [Your personal inbox](projects.md#your-personal-inbox))
- [x] A file that is already in a project is not added and indexed a second time
      ([#314](https://github.com/polder-ai/polder/issues/314))
- [x] A question about a project draws on every document it needs, not on at most 5 sources
      ([#318](https://github.com/polder-ai/polder/issues/318))
- [x] [Incognito chat](incognito.md): questions and files are removed from Polder when the session
      ends ([#252](https://github.com/polder-ai/polder/issues/252); proposed design in
      [ADR 0020](adr/0020-upload-targets-and-incognito-sessions.md))
- [x] An administrator switch that detects an installed LibreOffice and opts in to it for `.doc` and
      `.xls` ([#239](https://github.com/polder-ai/polder/issues/239),
      [ADR 0021](adr/0021-installed-libreoffice-opt-in.md)); the setup wizard points to it, and
      the next indexing run reads the files again after you switch
      ([#356](https://github.com/polder-ai/polder/issues/356))
- [x] A hard time and memory limit per parse, and no retry of unchanged failed files
      ([#244](https://github.com/polder-ai/polder/issues/244))
- [x] Files indexed while the inference server is down are classified again instead of staying in
      the fallback domain ([#260](https://github.com/polder-ai/polder/issues/260))
- [x] Settings and setup wizard fixes: the product name in the wizard's sentences, a refused `{{`
      or `}}` in a product name, putting a name back to its default, one error for an unreachable
      answer model, and the chat header on a narrow screen
      ([#269](https://github.com/polder-ai/polder/issues/269),
      [#268](https://github.com/polder-ai/polder/issues/268),
      [#271](https://github.com/polder-ai/polder/issues/271),
      [#272](https://github.com/polder-ai/polder/issues/272),
      [#274](https://github.com/polder-ai/polder/issues/274))
- [x] The setup wizard also offers smaller profiles than the recommended one, with the download
      size and disk space of each
      ([#279](https://github.com/polder-ai/polder/issues/279))
- [x] Apple Silicon serving profiles per memory class: a larger model for 32 to 36 GB, and new
      profiles for 48 GB and for 64 GB or more. Measured on one 64 GB Mac; speed on 16, 32, and
      48 GB Macs is unverified ([#280](https://github.com/polder-ai/polder/issues/280))
- [x] Extracting the Windows download takes less time: it holds about 62,800 files
      ([#305](https://github.com/polder-ai/polder/issues/305))
- [x] The maximum file size is set in the Administration pages and in setup, 25 MB by default
      ([#307](https://github.com/polder-ai/polder/issues/307))
- [x] A short test in the setup wizard recommends the profile that suits the computer best
      ([#313](https://github.com/polder-ai/polder/issues/313)). It measures the chosen profile; its
      thresholds still need calibration on more computers
- [x] Inference follow-ups: check a model file against its pin before the server starts, turn
      thinking off with the current llama.cpp flag, and let the fusion evaluation recognize a
      declined answer ([#310](https://github.com/polder-ai/polder/issues/310),
      [#311](https://github.com/polder-ai/polder/issues/311),
      [#312](https://github.com/polder-ai/polder/issues/312))
- [x] `cpu-16gb` no longer says the model runs on the processor on Apple Silicon
      ([#263](https://github.com/polder-ai/polder/issues/263))
- [x] Three test fixes ([#262](https://github.com/polder-ai/polder/issues/262),
      [#264](https://github.com/polder-ai/polder/issues/264),
      [#270](https://github.com/polder-ai/polder/issues/270))
- [x] The release carries its build provenance as a file Scorecard can find. The OpenSSF Best
      Practices badge and a better Scorecard result moved to 0.1.0-rc.1
      ([#217](https://github.com/polder-ai/polder/issues/217))

## 0.1.0-rc.1: release candidate

The contracts and checks that 0.1.0 freezes. [Milestone](https://github.com/polder-ai/polder/milestone/5).

New in short:

- **Diagrams in answers.** Ask about a Mermaid diagram in a Markdown file and the answer shows the
  whole diagram, drawn in the chat in the colors of the app theme and your brand colors, with the
  code behind **Show code**. Diagrams in a PDF or an image are not read.
- **Honest coverage notes.** Under **All sources**, an answer says when a count or a total rests on
  the best sources only and points to a project. An answer that stops at the length limit now says
  so.
- **Better answers.** A question that links two kinds of document cites both. A small model no
  longer closes nearly every answer with "the sources only cover…", an earlier answer in the chat no
  longer counts as a source, and "list all documents" works in a project.
- **Smarter calculations.** Averages, totals, lowest, highest, and change across the documents of a
  project are computed in code, with a cited value per document. A price per kg reads as a price, not
  a weight.
- **Setup in your language.** The setup wizard asks for the answer language and shows errors and
  step names in the page language.
- **Polder without a terminal.** A guide for installing, starting, stopping, updating, and
  reporting a problem by clicking. The status icon can collect a redacted diagnostics report for a
  bug report; it stays on your computer.
- **Steadier and safer.** Stopping Polder during indexing no longer kills the agent, a refused
  model file is no longer reported as ready, and cancelling an ingest stops LibreOffice. On Windows
  Polder no longer starts a hidden PowerShell that antivirus software flags. `polder doctor` warns
  when other accounts can change the install folder.
- **A contract for agents.** An agent is a folder with an `agent.yaml` manifest: add
  `agents.<id>.enabled: true` to `polder.yaml` and the gateway, run-all, and the web app pick it up.
  The contract is proposed in [ADR 0025](adr/0025-agent-contract-v1-and-registry.md).
- **Evaluation sets.** A synthetic corpus per agent, retrieval measures, and a per-category
  comparison of fusion runs, so a change to the answers is judged against numbers
  ([Evaluation](operations/evaluation.md)).

In detail:

- [x] Agent contract v1 and registry: `agent.yaml` manifest, HTTP API (OpenAPI), shared contract test
      suite, and a `Document` type with required metadata (timestamps, author, source URL, access
      list). The gateway finds agents from their manifests ([#281](https://github.com/polder-ai/polder/issues/281))
- [x] Evaluation sets per agent (synthetic corpus and questions) and an end-to-end citation check,
      with retrieval measures (recall@k, MRR, nDCG) that later retrieval changes are judged against
      ([#282](https://github.com/polder-ai/polder/issues/282))
- [x] A regression gate for fusion prompt changes: a run is compared with a baseline per category,
      and several settings run against the same seed in one table
      ([#448](https://github.com/polder-ai/polder/issues/448); see `services/fusion/EVAL.md`)
- [x] Calculations over a project's documents: the average, total, lowest, highest and change of a
      value across every document, computed in code, with a cited value per document. A question
      that does not name the figure is asked to name it, and the answer follows the page language
      while no answer language is saved
      ([#319](https://github.com/polder-ai/polder/issues/319); proposed design in
      [ADR 0023](adr/0023-calculations-over-project-documents.md))
- [x] A calculation over a price per unit shows "2.40 per kg", not "2.40 kg", and never averages it
      with a weight ([#452](https://github.com/polder-ai/polder/issues/452))
- [x] Errors from a setup job are shown in the page language. Job step names and the reason for a
      refused folder path are translated since beta.4
      ([#261](https://github.com/polder-ai/polder/issues/261))
- [x] The setup wizard asks for the answer language, prefilled with the page language, so a new
      installation answers in the language of the page it was set up in
      ([#431](https://github.com/polder-ai/polder/issues/431))
- [x] Questions about a Mermaid diagram get an answer, and the chat draws Mermaid blocks: a
      Mermaid block in a Markdown source stays in one chunk. Diagrams in a PDF or an image are not
      read ([#362](https://github.com/polder-ai/polder/issues/362),
      [Diagrams in answers](diagrams.md))
- [x] The Microsoft Distributable Code conditions in CPython's license: the Windows bundle ships
      CPython's `LICENSE.txt`, which passes them on, and no further legal review is needed
      ([#426](https://github.com/polder-ai/polder/issues/426))
- [x] Manual checks left from beta.4: a second review of the last calculation fixes, Windows and
      Linux checks ([#359](https://github.com/polder-ai/polder/issues/359)), and an iPhone-sized
      screen, an input method, Word and Excel files, an upgrade, and uploads to a shared folder
      ([#417](https://github.com/polder-ai/polder/issues/417))
- [x] The macOS bundle passes the install guide in a clean standard account, moved from beta.4
      ([#277](https://github.com/polder-ai/polder/issues/277))
- [x] After an update, the setup wizard offers the missing model of the recorded profile, so a Mac
      on `apple-silicon-32gb` gets Qwen3.5-9B without deleting `state.json`
      ([#422](https://github.com/polder-ai/polder/issues/422))
- [x] Answers, from a beta tester's results on beta.3:
    - [x] Under **All sources**, say when a count or a total is based on the five best sources only,
          and point to a project ([#418](https://github.com/polder-ai/polder/issues/418))
    - [x] The small model adds a "the sources only cover…" sentence to nearly every answer
          ([#419](https://github.com/polder-ai/polder/issues/419))
    - [x] A previous answer in the same chat is treated as a source, so repeated questions
          contradict each other ([#420](https://github.com/polder-ai/polder/issues/420))
    - [x] A question that links two kinds of document is answered from both and cites both, and an
          answer that finds nothing no longer sums up unrelated documents
          ([#446](https://github.com/polder-ai/polder/issues/446))
    - [x] An answer cut off at `fusion.maxTokens` says so, and the profiles for Macs with 32 GB or
          more allow a longer answer ([#447](https://github.com/polder-ai/polder/issues/447))
    - [x] In a project, a question about the whole project ("list every document") gets an answer
          instead of the fixed no-information reply
          ([#455](https://github.com/polder-ai/polder/issues/455))
- [x] Projects and uploads, found while testing beta.4:
    - [x] Keep a minimum piece of text per source, and give profiles with a 16384-token context a
          matching budget ([#381](https://github.com/polder-ai/polder/issues/381))
    - [x] Replacing a document can remove the new version when deleting an old one fails
          ([#384](https://github.com/polder-ai/polder/issues/384))
    - [x] Limit the memory that parallel project uploads use, and pin `multer` directly
          ([#386](https://github.com/polder-ai/polder/issues/386))
    - [x] An I/O error while a file is staged ends as a 500 error with a traceback that names the
          staging path ([#387](https://github.com/polder-ai/polder/issues/387))
    - [x] An upload to a Windows network share says the refusal is permanent, instead of "cannot take
          files right now" ([#424](https://github.com/polder-ai/polder/issues/424))
    - [x] Stopping or cancelling an ingest leaves a LibreOffice conversion running
          ([#396](https://github.com/polder-ai/polder/issues/396))
- [x] Incognito chat:
    - [x] Label incognito sources everywhere, and add the missing page tests
          ([#385](https://github.com/polder-ai/polder/issues/385))
    - [x] Check that the gateway never logs questions, answers, or document text
          ([#397](https://github.com/polder-ai/polder/issues/397))
- [x] Start and setup:
    - [x] Verify the model pin again when run-all restarts llama-server after a crash
          ([#382](https://github.com/polder-ai/polder/issues/382))
    - [x] `polder start` says "Polder is ready" when the model pin was refused
          ([#388](https://github.com/polder-ai/polder/issues/388))
    - [x] Add the new filesystem agent keys to `config.example.yaml`, so profiles can set them
          ([#383](https://github.com/polder-ai/polder/issues/383))
    - [x] The hardware recommendation and the llama.cpp warning are in English on the Dutch setup
          page ([#391](https://github.com/polder-ai/polder/issues/391))
    - [x] The Windows fix texts of `polder doctor` should say `.\Polder.cmd`, so they run in
          PowerShell ([#393](https://github.com/polder-ai/polder/issues/393))
    - [x] `Polder.app` follow-ups, such as build numbers that tell betas apart
          ([#394](https://github.com/polder-ai/polder/issues/394))
    - [x] llama-server gets `--no-ui` instead of the deprecated `--no-webui`
          ([#423](https://github.com/polder-ai/polder/issues/423))
    - [x] `polder stop` during the classify phase of an index run no longer kills the agent after
          the grace period ([#454](https://github.com/polder-ai/polder/issues/454))
- [x] Web app:
    - [x] Clean up the chat's error states after a reload and after switching threads
          ([#389](https://github.com/polder-ai/polder/issues/389))
    - [x] The sign-out hint in Administration says "Polder" when the product has its own name
          ([#390](https://github.com/polder-ai/polder/issues/390))
    - [x] Bring the `chat-routes` bundle back under its size warning
          ([#398](https://github.com/polder-ai/polder/issues/398))
- [x] Housekeeping: fix the open Dependabot alerts for `minimatch` and `css-what`
      ([#392](https://github.com/polder-ai/polder/issues/392)), and fix the flaky tests on Windows
      and the macOS timing test ([#395](https://github.com/polder-ai/polder/issues/395))
- [x] Docs: how to allow `bwrap` in AppArmor so LibreOffice can run on Ubuntu 23.10 and later
      ([#467](https://github.com/polder-ai/polder/issues/467))

## 0.1.0: final release

Released on 2026-12-25. [Milestone](https://github.com/polder-ai/polder/milestone/6).

0.1.0 is the first release meant for everyday use: a person can install it, index documents, and
get cited answers. The plan was cut back on 2026-12-21 to what a new user notices in the first hour:
Polder is trusted on Windows, answers come fast and complete, and a question finds the right invoice
or contract. What did not block the release moved to
[0.1.1](#011-fixes): signing through SignPath Foundation, the antivirus check on Windows, the last
checks of the CPU profiles, and listening to the upload labels with a Windows screen reader.

- [x] Trust:
    - [x] Documentation for non-developers that assumes no terminal. The guide
          [Polder without a terminal](no-terminal.md) and the status icon's "Collect diagnostics"
          item shipped in rc.1, and a non-developer has followed the guide to a first answer
          ([#283](https://github.com/polder-ai/polder/issues/283))
    - [x] The gateway keeps logging the signed-in user name for audits, and the security
          documentation says so ([#465](https://github.com/polder-ai/polder/issues/465))
    - [x] An automated update test: a new build starts on the data folder of the previous release
          and keeps its threads, settings, and index, or rebuilds the index with a clear message
          ([#471](https://github.com/polder-ai/polder/issues/471))
- [x] Speed, measured in one round per machine:
    - [x] System profiles measured on a 64 GB Mac and an AMD Ryzen AI Max laptop, or marked as not
          measured. `amd-unified-64gb` now runs Qwen3.6-35B-A3B. Qwen4-35B-A3B was a candidate and
          was not adopted
          ([#288](https://github.com/polder-ai/polder/issues/288))
    - [x] System profiles for CPU-only machines with 32 GB or more, `cpu-32gb` and `cpu-48gb`,
          measured on one fast machine ([#429](https://github.com/polder-ai/polder/issues/429), whose
          last checks are in the backlog)
    - [x] Two long answers at once both finish: the 64 GB profiles run llama-server with two slots,
          each with its own share of the context ([#464](https://github.com/polder-ai/polder/issues/464))
    - [x] Measure and use KV-cache reuse of the fixed system prompt for a faster first token
          ([#434](https://github.com/polder-ai/polder/issues/434))
    - [x] Measure n-gram speculative decoding in llama-server: no gain on real answers, so no
          profile enables it
          ([#468](https://github.com/polder-ai/polder/issues/468))
- [x] Finding the right document:
    - [x] A larger, harder retrieval evaluation (similar invoices, contracts, and tickets across
          years, at least 20 questions per kind), so a retrieval change can show its effect
          ([#470](https://github.com/polder-ai/polder/issues/470))
    - [x] Hybrid retrieval: BM25 (SQLite FTS5) plus dense with reciprocal rank fusion, so names,
          numbers, and years are matched exactly ([#296](https://github.com/polder-ai/polder/issues/296))
    - [x] A follow-up question in a chat is rewritten into a standalone search query before
          retrieval. It ships off by default (`threads.followupRewrite`); the default waits for a
          measurement on a 16 GB machine, in the backlog
          ([#433](https://github.com/polder-ai/polder/issues/433))
    - [x] A calculation asks back when the question narrows the documents but the model extracted
          no filter, instead of computing over every document
          ([#460](https://github.com/polder-ai/polder/issues/460))
- [x] Text that is indexed today without a warning missing:
    - [x] Word text in content controls, tracked insertions, and `customXml` is indexed
          ([#463](https://github.com/polder-ai/polder/issues/463))
    - [x] Word headers, footers, footnotes, comments, and text boxes are indexed, in the same parser
          version as #463 so files are read again once
          ([#354](https://github.com/polder-ai/polder/issues/354))
    - [x] The documentation and the indexing page say plainly that the release bundle does not read
          scans; bundling OCR is in the backlog
          ([#355](https://github.com/polder-ai/polder/issues/355))
- [x] From the backlog, also in this release:
    - [x] Calculations over a selection of periods ([#353](https://github.com/polder-ai/polder/issues/353))
    - [x] One setting decides the answer language for fusion and the gateway
          ([#461](https://github.com/polder-ai/polder/issues/461))
    - [x] The gateway matches the "nothing found" answer the way fusion does ([#406](https://github.com/polder-ai/polder/issues/406))
    - [x] Retry failed files from the web app, not only with `--retry-failed`
          ([#402](https://github.com/polder-ai/polder/issues/402))
    - [x] LibreOffice opt-in: the setup wizard line, a re-parse after switching, and two message bugs
          ([#356](https://github.com/polder-ai/polder/issues/356))
    - [x] The free-space check of a model download counts Hugging Face files and re-downloads
          ([#405](https://github.com/polder-ai/polder/issues/405))
    - [x] Chat upload edge cases: an empty inbox, a silent fallback, and screen reader labels
          ([#404](https://github.com/polder-ai/polder/issues/404))
    - [x] Replacing a document never loses both versions when the agent's delete outlives the
          gateway's timeout ([#456](https://github.com/polder-ai/polder/issues/456))
    - [x] A crash between parse and classify no longer leaves a changed file with its old domain
          ([#400](https://github.com/polder-ai/polder/issues/400))
    - [x] Incognito chat: its own error code when two sessions start at the same moment ([#409](https://github.com/polder-ai/polder/issues/409))
    - [x] The per-user share of parallel uploads cannot be reset by dropping the `polder_uid` cookie
          ([#457](https://github.com/polder-ai/polder/issues/457))
    - [x] Bring `tools/run-all.py` and `tools/log_sink.py` under mypy
          ([#399](https://github.com/polder-ai/polder/issues/399))
    - [x] Run `prettier --check` in CI for the web app ([#407](https://github.com/polder-ai/polder/issues/407))
    - [x] On Windows, a start after an unclean "Run as administrator" start no longer refuses its
          own run file ([#515](https://github.com/polder-ai/polder/pull/515))

## 0.1.1: fixes

Released on 2026-12-28. [Milestone](https://github.com/polder-ai/polder/milestone/9).

Bugs found while finishing 0.1.0, and the checks that did not block it. What still needs another
computer or a third party moved to the [backlog](#backlog) on 2026-12-28.

- [x] Indexing and search:
    - [x] Vectors of another embedding model are never reused
          ([#506](https://github.com/polder-ai/polder/issues/506))
    - [x] Confluence and Jira: a question during a rebuild gets matching vectors and texts
          ([#507](https://github.com/polder-ai/polder/issues/507))
    - [x] Confluence and Jira: a higher embedding version no longer indexes every chunk twice
          ([#508](https://github.com/polder-ai/polder/issues/508))
    - [x] Confluence and Jira: an unreadable export or a failed shard ends the run with an error
          ([#509](https://github.com/polder-ai/polder/issues/509), [#510](https://github.com/polder-ai/polder/issues/510))
    - [x] A scan in a Word file with a letterhead is read with OCR again (source checkouts with OCR on)
          ([#511](https://github.com/polder-ai/polder/issues/511))
    - [x] Project files are held to the upload limit that applied to them, not the 100 MB ceiling
          ([#403](https://github.com/polder-ai/polder/issues/403))
- [x] Chat and answers:
    - [x] Stop really stops the model, hybrid search keeps good hits, and small Mermaid problems
          ([#513](https://github.com/polder-ai/polder/issues/513))
    - [x] A decline in the model's own words gets no warning about a missing source
          ([#519](https://github.com/polder-ai/polder/issues/519); the prompt part is in the backlog)
- [x] Profiles:
    - [x] The memory figures of `cpu-48gb` and `cpu-32gb` and the fit check cover what was measured
          ([#496](https://github.com/polder-ai/polder/issues/496))
- [x] Windows:
    - [x] Chat upload labels checked with NVDA or Narrator
          ([#516](https://github.com/polder-ai/polder/issues/516))
    - [x] Doctor accepts or repairs a data folder that a first start as administrator made
          ([#517](https://github.com/polder-ai/polder/issues/517))
    - [x] The doctor test no longer depends on the access lists of the test machine
          ([#475](https://github.com/polder-ai/polder/issues/475))

## 0.2.0: more of your documents, better found

Scans are read, tables and headings keep their place, and Confluence and Jira search as well as the
documents folder. [Milestone](https://github.com/polder-ai/polder/milestone/10). A ticked item is
built; an open one still needs a measurement or a decision. The checks on real computers are in
[#535](https://github.com/polder-ai/polder/issues/535).

- [ ] Documents:
    - [x] Scanned documents are read with OCR from the release bundle, with a switch for the
          administrator
          ([#472](https://github.com/polder-ai/polder/issues/472))
    - [x] Tables and heading paths are kept in the text that is searched
          ([#297](https://github.com/polder-ai/polder/issues/297))
    - [x] Calculations read figures from PDF tables with several numbers on a line
          ([#352](https://github.com/polder-ai/polder/issues/352))
    - [x] Confluence and Jira keep a diagram whole
          ([#462](https://github.com/polder-ai/polder/issues/462))
    - [ ] Hybrid search (words and meaning) for Confluence and Jira; built, to be measured with the
          real model
          ([#478](https://github.com/polder-ai/polder/issues/478))
    - [x] Confluence and Jira: a failed or interrupted run no longer loses, doubles, or leaves
          behind pages
          ([#532](https://github.com/polder-ai/polder/issues/532))
- [ ] Chat and answers:
    - [x] Pick sources with `@` and actions with `/` in the question box
          ([#480](https://github.com/polder-ai/polder/issues/480))
    - [x] The sources show which period or file type the question was limited to
          ([#479](https://github.com/polder-ai/polder/issues/479))
    - [x] That filter improves the retrieval evaluation: questions with a file type went from 0.923
          to 0.994
          ([#437](https://github.com/polder-ai/polder/issues/437))
    - [x] One source whose search hangs no longer holds up every answer, and the answer names it
          ([#537](https://github.com/polder-ai/polder/issues/537))
    - [ ] Snippets with the same text take one of the five places; built, off until measured
          ([#531](https://github.com/polder-ai/polder/issues/531))
    - [x] Answer feedback (opt-in) that flows back into the evaluation sets
          ([#299](https://github.com/polder-ai/polder/issues/299))
    - [x] `POST /api/ask` stores a failed answer, and a retry replaces it
          ([#458](https://github.com/polder-ai/polder/issues/458))
    - [ ] Follow-up rewriting on by default, after a measurement on `cpu-16gb`
          ([#433](https://github.com/polder-ai/polder/issues/433))
- [ ] Model and speed:
    - [x] Bounded concurrency, request deadlines, and schema-constrained decoding
          ([#300](https://github.com/polder-ai/polder/issues/300))
    - [ ] Two answers at a time where the model server has room; built, the default waits for a
          measurement
          ([#529](https://github.com/polder-ai/polder/issues/529))
    - [ ] The prompt cache of the model server: 0 or 1024 MB, whichever measures better
          ([#512](https://github.com/polder-ai/polder/issues/512))
    - [x] The benchmark shows how long a request waited for a place
          ([#482](https://github.com/polder-ai/polder/issues/482))
    - [ ] ADR: the model plans once, the code executes, and the model is asked again only for a new
          decision ([ADR 0027](adr/0027-plan-once-execute-in-code.md), to be accepted)
          ([#436](https://github.com/polder-ai/polder/issues/436))
- [ ] Safety:
    - [x] Local rules against instructions hidden in documents, and optional masking of personal
          data
          ([#284](https://github.com/polder-ai/polder/issues/284))
    - [ ] Prompt-injection questions that test the model; built, to be run with real models
          ([#530](https://github.com/polder-ai/polder/issues/530))
- [x] Upkeep:
    - [x] The database is copied before an update changes it, `polder backup`, and the way back to
          the previous version ([ADR 0032](adr/0032-backup-and-the-way-back.md))
          ([#536](https://github.com/polder-ai/polder/issues/536))
    - [x] The indexing page counts the files that wait for the classifier, and mentions OCR only
          when it is missing
          ([#401](https://github.com/polder-ai/polder/issues/401),
          [#486](https://github.com/polder-ai/polder/issues/486))
    - [x] Log lines are kept on Windows when two processes write the same file
          ([#525](https://github.com/polder-ai/polder/issues/525))
    - [x] LibreOffice is also stopped after run-all was killed
          ([#459](https://github.com/polder-ai/polder/issues/459))
    - [x] Windows notifications from the status icon: Polder stopped, indexing finished with errors
          ([#412](https://github.com/polder-ai/polder/issues/412))
    - [x] The unversioned agent routes are gone, per
          [ADR 0025](adr/0025-agent-contract-v1-and-registry.md)
          ([#466](https://github.com/polder-ai/polder/issues/466))

The step after this is for organizations: sign-in with any OpenID Connect provider, access per
document, a `docker compose` setup, and signed releases. Those items wait in the backlog.

## Backlog

Not tied to a release. [Milestone](https://github.com/polder-ai/polder/milestone/8). Items are
grouped by theme, roughly in order of value within each group, and each release takes from the top.
Issues labeled
[`next-up`](https://github.com/polder-ai/polder/issues?q=is%3Aopen+label%3Anext-up) go into the
current milestone first when there is room. Every open issue carries an effort estimate as an
`sp/1` to `sp/13` label (story points: 1 is a small, well-scoped change; 13 has to be split first).

- [ ] Answers and retrieval:
    - [ ] A prompt with which the small model draws a diagram and names its source; three candidates
          were measured for 0.1.1 and none passed ([#519](https://github.com/polder-ai/polder/issues/519))
    - [ ] The 9B model declines when it should under the Dutch prompt, and no model says "snippets"
          in an answer ([#493](https://github.com/polder-ai/polder/issues/493))
    - [ ] Snippets that score far below the best one after reranking are left out before they reach
          the model, off until measured ([#449](https://github.com/polder-ai/polder/issues/449))
    - [ ] The neighboring chunks of a hit are added within the context budget, so an answer that spans
          two chunks is complete ([#435](https://github.com/polder-ai/polder/issues/435))
    - [ ] A stronger multilingual reranker evaluated on the retrieval sets, and adopted only if it
          wins ([#450](https://github.com/polder-ai/polder/issues/450))
    - [ ] Calculations work out ambiguous numbers across languages instead of leaving the document out
          ([#357](https://github.com/polder-ai/polder/issues/357))
    - [ ] Query routing across agents, and model routing per system profile (small model for routing and
          classification, larger model for synthesis) ([#302](https://github.com/polder-ai/polder/issues/302))
    - [ ] Agentic retrieval: search, check the evidence, and search again within a bound, after query
          and model routing ([#438](https://github.com/polder-ai/polder/issues/438))
    - [ ] Switch large shards to an HNSW index, only when exact search gets measurably slow
          ([#440](https://github.com/polder-ai/polder/issues/440))
    - [ ] A prompt hint so the model draws the Mermaid diagram it found, for every agent
          ([#534](https://github.com/polder-ai/polder/issues/534))
- [ ] Indexing, projects, and uploads:
    - [ ] Windows upload: recognize WinFsp and Dokan drives as remote and match folder names like NTFS
          ([#408](https://github.com/polder-ai/polder/issues/408))
- [ ] Profiles and inference:
    - [ ] System profile for NVIDIA GPUs ([#286](https://github.com/polder-ai/polder/issues/286))
    - [ ] CPU-only profiles on a computer that really has 32 or 48 GB, and on a processor without
          AVX-512 ([#429](https://github.com/polder-ai/polder/issues/429))
    - [ ] More runtimes as plugins (vLLM, MLX, LM Studio) ([#301](https://github.com/polder-ai/polder/issues/301))
    - [ ] Load a LoRA adapter per domain pack; training stays outside Polder ([#439](https://github.com/polder-ai/polder/issues/439))
- [ ] Organizations and operations:
    - [ ] Generic OpenID Connect discovery and claim-to-role mapping
          ([#285](https://github.com/polder-ai/polder/issues/285))
    - [ ] Document-level access control: hits are filtered by the caller's groups *before* ranking ([#289](https://github.com/polder-ai/polder/issues/289))
    - [ ] `docker compose` quickstart ([#291](https://github.com/polder-ai/polder/issues/291))
    - [ ] Signed releases and SBOMs for every published artifact ([#303](https://github.com/polder-ai/polder/issues/303))
    - [ ] Tracing with OpenTelemetry, off by default and exported only to a self-hosted collector ([#290](https://github.com/polder-ai/polder/issues/290))
    - [ ] Domain packs: taxonomy, prompts, keywords, and sources as configuration, with a gold evaluation
          set per pack ([#294](https://github.com/polder-ai/polder/issues/294))
    - [ ] Digest service: scheduled summaries and operational alerts over email, Slack, and Teams, off by
          default ([#295](https://github.com/polder-ai/polder/issues/295))
- [ ] Desktop and Windows:
    - [ ] Uninstall with one command or click, and choose what happens to your data
          ([#538](https://github.com/polder-ai/polder/issues/538))
    - [ ] The logo icon follows a moved database or a data folder on a UNC path ([#411](https://github.com/polder-ai/polder/issues/411))
    - [ ] Confirm on Windows, with the antivirus on, that the Start menu shortcut and the gateway
          are no longer flagged. The fixes shipped in rc.1: the shortcut is left alone at start, and
          no hidden PowerShell, `whoami`, or `icacls` runs
          ([#453](https://github.com/polder-ai/polder/issues/453))
    - [ ] Signed Windows builds through SignPath Foundation, once the project meets its requirements
          ([ADR 0014](adr/0014-signing-and-distribution.md)). macOS builds stay unsigned until
          launch ([#287](https://github.com/polder-ai/polder/issues/287))
    - [ ] A Microsoft Defender scan of the published Windows bundle, on a computer where Defender is the
          active antivirus; it waits for such a test computer
          ([#278](https://github.com/polder-ai/polder/issues/278))
- [ ] Security and repository hygiene:
    - [ ] A better OpenSSF Scorecard result. The OpenSSF Best Practices badge is passing since
          2026-12-13 and shown in the README; left is a Scorecard score of 7 or higher, then its
          badge ([#217](https://github.com/polder-ai/polder/issues/217))
    - [ ] Incognito chat: close the swap race on the temporary folder ([#410](https://github.com/polder-ai/polder/issues/410))

## Considered and not planned

Ideas that were reviewed on 2026-12-14, 2026-12-15, and 2026-12-21 and dropped for now, with the reason. Each can come back
when the reason no longer holds; open a discussion with the new facts.

| Idea | Why not now | What would change that |
|---|---|---|
| HyDE: search with a drafted answer instead of the question | Every question would first cost a full drafted answer, seconds on a 16 GB machine, and an invented draft pulls retrieval the wrong way. Rewriting follow-up questions ([#433](https://github.com/polder-ai/polder/issues/433)) fixes the real gap more cheaply. | The evaluation of [#282](https://github.com/polder-ai/polder/issues/282) shows misses that neither rewriting nor hybrid retrieval fixes. |
| GraphRAG: a knowledge graph of entities and relations | Building the graph takes a model call per document part at ingest, hours on local hardware, and again after every change. Calculations over project documents ([#319](https://github.com/polder-ai/polder/issues/319)) cover the most asked case in code. | Questions about relations between people or systems become common, and a small local model can extract them fast enough. |
| pgvector or another database server | Polder runs without a database server; FAISS shards and SQLite fit a local app. | A server deployment for many users needs one shared index. |
| Fine-tuning a model (LoRA or QLoRA) inside Polder | Training needs memory for activations and optimizer state that most Polder machines lack, and a good training set; retrieval and prompts give more for questions about documents. Loading an adapter trained elsewhere stays possible ([#439](https://github.com/polder-ai/polder/issues/439)). | A domain pack has a training set and an evaluation that shows a clear gain. |
| JEPA and other new model architectures | Research architectures with no local text models that Polder's runtime can serve; they solve no problem Polder has today. | Such models appear in GGUF and beat the current models on Polder's evaluations. |
| LLM-written context per chunk (full contextual retrieval) | One model call per chunk at ingest, hours on local hardware. The light version, heading path and date in the chunk, is part of [#297](https://github.com/polder-ai/polder/issues/297). | Ingest becomes fast enough, or the evaluation shows the light version falls short. |
| Semantic Gravity Fields (SGF): a fixed-size memory instead of a growing KV cache, for contexts of millions of tokens | One single-author preprint ([arXiv 2612.17084](https://arxiv.org/abs/2612.17084)) and a press release; the only public code is an unofficial reimplementation for transformers, without a release. llama.cpp, which Polder runs, does not support it. Polder's limit is the snippet budget (`fusion.contextBudgetTokens`, 6000 tokens by default), not the length of the context. | llama.cpp supports it, and independent runs reproduce the results on models Polder can serve. |
| Amazon Ergo-1.0 open-weight model | A mixture of experts with 1.1 trillion parameters (55 billion active), about 626 GB at 4-bit, far beyond the 16 to 64 GB machines Polder targets. The weights carry Amazon's own license, and the hosted version runs on a cloud service ([The Batch](https://www.deeplearning.ai/the-batch/ergo-turbocharges-u-s-open-models/)). | A variant that fits a Polder profile appears in GGUF under a license that allows local use, and beats the current models on the evaluations of [#282](https://github.com/polder-ai/polder/issues/282). |
| An LLM observability platform (Langfuse, Phoenix) as part of Polder | Each runs as its own server with its own database, and the hosted versions send prompts and answers to a third party. Polder logs scores and timings, never document text. Tracing is planned with OpenTelemetry, off by default and exported only to a self-hosted collector ([#290](https://github.com/polder-ai/polder/issues/290)); both platforms accept that export. | An operator needs traces that the OpenTelemetry export of #290 cannot deliver to a self-hosted backend. |
| Ragas, DeepEval, or Guardrails AI as a dependency | By default they score with a cloud model as judge, or fetch validators and models at runtime, and they bring large dependency trees. Polder borrows their measures (context precision, faithfulness) in its own offline evaluations ([#282](https://github.com/polder-ai/polder/issues/282), [#448](https://github.com/polder-ai/polder/issues/448), [#449](https://github.com/polder-ai/polder/issues/449)) and keeps guardrails local ([#284](https://github.com/polder-ai/polder/issues/284), [#298](https://github.com/polder-ai/polder/issues/298)). | A version runs fully offline against a local OpenAI-compatible server, without telemetry, and measures something Polder's own evaluations cannot. |
| A desktop shell around Polder ([#292](https://github.com/polder-ai/polder/issues/292)) | The launcher, the Start menu and `Polder.app` entries, and the status icon cover starting, stopping, and opening Polder ([ADR 0006](adr/0006-packaging-and-desktop-shell.md)). | Users need something a browser tab and the status icon cannot give, such as native notifications on macOS. |
| Helm chart ([#304](https://github.com/polder-ai/polder/issues/304)) | Polder publishes no container images, and Kubernetes does not fit the laptop goal. | A `docker compose` setup ([#291](https://github.com/polder-ai/polder/issues/291)) is in use and organizations ask to run Polder on a cluster. |
| Feed monitor agent ([#293](https://github.com/polder-ai/polder/issues/293)) | Polder answers questions about your own documents; fetching public feeds adds network traffic and does not serve that goal. | Users ask to combine their documents with sources they follow, and accept an opt-in network agent. |
| Guardrails that use a local model ([#298](https://github.com/polder-ai/polder/issues/298)) | Every question would cost an extra model call on local hardware, and the rule-based pipeline ([#284](https://github.com/polder-ai/polder/issues/284)) comes first. | The rule-based guards miss attacks that the evaluation can show, and a small guard model is fast enough. |
| Polder as an MCP server for other AI tools | Most MCP clients send what they receive to a cloud model, so document snippets would leave the machine. | An opt-in on loopback only, with a clear warning, for a client that runs a local model. |
| A cloud model as a fallback on slow machines | It breaks the promise that nothing leaves the machine. The CPU profiles for more memory ([#429](https://github.com/polder-ai/polder/issues/429)) and the speed measurements ([#288](https://github.com/polder-ai/polder/issues/288)) address speed locally. | Never by default; only if an operator explicitly asks for a self-hosted model server on their own network. |
| A built-in update check | It would be a network call to GitHub, and Polder makes none it does not need. Releases are announced on the releases page and in GitHub Discussions. | An operator-configured, opt-in check against their own mirror. |
