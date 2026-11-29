# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project
adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- Projects: private, named collections of your own documents to ask questions about (ADR 0017,
  [Projects](docs/projects.md)). Upload PDF, DOCX, XLSX, TXT, Markdown, and HTML files on the new
  `/projects` page (picker or drag-and-drop), follow each document's status until it is
  searchable, and pick a project in the chat composer: the answer then draws only on that
  project's documents and cites them. A project is visible only to the user who created it (in
  anonymous single-user mode: this browser). Deleting a document or a project removes its files,
  its index entries, and its excerpts from earlier answers.
  - Gateway: `/api/projects` routes for projects and documents, checked for ownership, size, file
    type and content, and per-user limits before a file reaches the agent; `projectId` on
    `POST /api/ask` and `POST /api/chat/stream` (mutually exclusive with `sources`, refused
    before any streaming starts); the capabilities response gains `projects`; a new `projects`
    section in `polder.yaml`; migration 000012 adds the `projects` and `project_documents`
    tables. Display names stay in the gateway database and are never logged.
  - Filesystem agent: each project has its own folder under `projects.dir` with its own
    database, index, and images, separate from the shared index, which never scans it. Uploads
    are size-capped while they stream in, must match their file type by content, and are parsed
    and indexed without classification by a background job (`polder-filesystem-project-ingest`)
    with a time limit per document and a retry limit. New `projects:` settings in the agent
    configuration.
- Document tools: a `pdf-info` tool, now the default, that reads a PDF's page count, title,
  author, creation and modification dates, whether it has a text layer, and its word count. It
  runs offline, uses no model, and needs no new dependency.
- The filesystem agent's example `exclude_patterns` also skip credential file names in German,
  French, and Spanish, next to Dutch and English. Add the words for your language.
- The setup wizard lists the model packs it finds on this computer (`polder-models-*.zip` in the
  Polder folder, its parent, Downloads, and Desktop), so you choose one instead of typing its
  path. The path hint now says how to copy a path on macOS and Windows. The search is a read-only
  run-all setup job, `find-packs`, behind the admin-only route `POST /api/setup/models/find-packs`;
  its places and limits, including a time limit (`timeout_s`), are in `tools/run-all.yaml` under
  `setup_jobs.find_packs` (#131).
- A release workflow (`.github/workflows/release.yml`) that builds the Windows x64 and macOS arm64
  bundles from a tag on main and creates a draft release a maintainer publishes, and an install
  guide (`docs/install.md`) for downloading, checking, extracting, starting, updating and removing
  a bundle (part of #49).
- A bundle-build workflow (`.github/workflows/bundle.yml`) builds the macOS arm64 bundle as the
  release does on pull requests that change the bundle build, and uploads nothing (#100).
- Setup wizard in the browser (`/setup`): a fresh single-user install goes from `polder start` to
  the first cited answer without a typed command. It detects the hardware and the profile,
  installs the models (a download only after confirming the hosts it contacts, or an offline model
  pack), sets the optional branding (name, colors, assistant name, logo) and the documents folder,
  starts the services and waits until they answer, and starts indexing; it resumes after a page
  reload or a restart. In an installed Polder, `polder doctor` points to the wizard instead of
  `tools/setup.py` (#48).
- Setup from the browser, supervisor part: on a fresh install `polder start` starts only the
  gateway (setup mode) and opens the admin sign-in with `next=/setup`. run-all's control channel
  runs allow-listed setup jobs (hardware detection, model download or model pack import, the
  documents folder) and an asynchronous reload into the recorded profile, records the profile only
  after every model is verified, refuses installing jobs and reload once setup is done, and gives
  its address and token to the gateway only (part of #48).
- Setup from the browser, gateway part: `/api/setup/*` runs hardware detection, model download
  (only with explicit network confirmation) or pack import, and the folder choice as jobs under
  run-all's control channel, and reports the setup status from run-all. Finish and indexing are
  separate steps. Single-user admin only (404 under sign-in). The admin sign-in link can open
  `/setup` directly (part of #48).
- `tools/build-bundle.py` builds the per-OS download: one ZIP for Windows x64 or macOS on Apple
  silicon (Linux best effort) with `Polder.cmd` or `Polder.command` at its root, CPython with
  every Polder package installed from `uv.lock` with hashes, Node.js 24 with the built gateway and
  web app, and llama.cpp. Every runtime download is pinned by SHA-256 in `tools/bundle.yaml`
  (llama.cpp in `tools/llama.yaml`) and checked before it is unpacked. The build refuses a
  checkout with local changes, models, data, secrets, untracked files, development dependencies
  and build-machine paths, pins its build backend and every wheel by hash, ships the license texts
  of the libraries CPython links, and writes a SHA-256 file next to the ZIP;
  `tools/third_party_licenses.py --bundle` adds the bundled runtimes to the bundle's license file
  (part of #49).
- Administration > Settings takes a logo. The browser checks the PNG, makes the favicons and app
  icons from it (16, 32, 180, 192, 512, and a maskable 512 pixels), and proposes brand colors for
  both themes that pass the WCAG 2.2 AA contrast check. The gateway checks every file again
  (signature, checksums, exact sizes, an allow-list of chunk types each at most once, a color
  profile of at most 64 KB, no animation, text, or trailing data), keeps one set in
  `<data>/branding/` (`data/branding/` in a checkout), serves it from memory with `nosniff`, a
  Content-Security-Policy that allows nothing and a per-address rate limit, and writes the web
  manifest from the current branding. The logo, favicon, and start-up image apply before the first
  paint (#50).
- Bundle mode for the coming per-OS downloads: a `bundle.json` marker at the installation root
  makes `tools/run-all.py` start the Python services with the bundled Python
  (`python -I -m polder_sdk.bundle run <command>`) and the API gateway with the bundled Node.js
  (`node apps/api/dist/main.js`), without uv or pnpm, and serve the prebuilt web app without
  building it. The launcher starts run-all with `-E -s`, so another Python install cannot shadow
  the bundle's packages. In a bundle, `polder start` sets `POLDER_DATA_DIR` to the per-user data
  directory and creates it with `polder.yaml` and the filesystem agent's config on the first
  start, messages name `Polder.cmd` or `./Polder.command` instead of uv, and `polder doctor`
  reports the bundled runtimes. `deploy/bundle/Polder.cmd` and `deploy/bundle/Polder.command`
  start the bundled launcher. A Git checkout behaves as before (part of #49).
- A per-user data directory. With `POLDER_DATA_DIR` set (the bundled install will set it), setup,
  run-all, the agents, and the API gateway keep everything they write in that one folder:
  `config/` (`polder.yaml` is read from there first, and setup writes the filesystem agent's
  `config.yaml` there), `models/` (GGUF files, with `HF_HOME` in `models/huggingface`),
  `index/<agent>/` (each agent's database, index files, and media), `db/` (the gateway's
  `threads.db`), and `logs/`. `polder_sdk.paths` resolves the layout and gives the OS default:
  `~/Library/Application Support/Polder` on macOS, `%LOCALAPPDATA%\Polder` on Windows, and
  `${XDG_DATA_HOME:-~/.local/share}/polder` on Linux. A Git checkout without the variable keeps
  every path exactly as before. See [What lives where](docs/what-lives-where.md). Setup, run-all,
  and the model download create the data directory and its folders owner-only and warn about a
  config or models folder other users can write to; a relative path that would climb out of the
  data directory is refused; and `tools/cleanup-models.py --apply` deletes only regular `.gguf`
  files, never in your home folder or a filesystem root, and without asking only in a models
  folder that `tools/download-models.py` marked with `.polder-models`.
- `paths.modelsDir` in `polder.yaml`: an absolute folder for the models (and their Hugging Face
  cache), for example on a larger disk. `tools/download-models.py`, `tools/run-all.py`, and
  `tools/cleanup-models.py` follow it.
- The assistant has a name, `Berta` by default, set with the new top-level `assistant` section of
  `polder.yaml` (`name`, and `gender`: `female`, `male`, or `neutral`, default `female`) or
  `POLDER_ASSISTANT_NAME` / `POLDER_ASSISTANT_GENDER`. The API gateway answers "what is your
  name?", "who are you?", "hoe heet je?", "wie ben je?" and close variants itself, before
  retrieval, with "My name is Berta. I answer questions from your documents and cite the source."
  in the platform `language` and the new `answerCode: 'identity'`, on `/api/ask` and
  `/api/chat/stream`, stored with the thread. Fusion requests carry the name as the optional
  `persona`, and fusion's prompt now introduces the assistant by it ("You are Berta, an assistant
  that answers from the user's documents.") and ends with one paragraph that lets the model give
  its name when asked; the grounding rules are unchanged. Such a one-sentence answer with the name
  (at most 200 characters) is not marked `uncited`. `GET /api/config/capabilities` returns
  `assistantName`, and the web app names the assistant in the identity answer. The gateway and
  fusion both refuse to start on an invalid name (more than 24 characters, or anything but
  letters, digits, spaces, and `. ' -`). The gender is never part of a prompt.
- Filesystem classifier backend `openai` (`classifier.backend: openai`): the same prompt and
  JSON schema as the Ollama backend, sent to an OpenAI-compatible `/v1/chat/completions` server
  such as llama-server (`classifier.openai_base_url`, loopback only unless
  `classifier.openai_allow_remote`), with thinking turned off. Its answers are cached under their own key, so switching backends
  re-classifies. It is the default since #51 (see Changed).
- Classifier eval `agents/filesystem/eval/classifier_eval.py`: classifies a labeled set with two
  or more backends and reports per-file domains, accuracy, agreement, per-domain confusion,
  latency p50/p95, and failures as JSON and Markdown. It ships with a labeled set for the sample
  corpus and accepts a private one.
- Live citation check `tools/eval_citations.py`: asks a running gateway the demo questions (or
  your own set) several times and reports how often answers are cited, uncited, or abstained,
  the expected-source hit rate, and latency p50/p95. See the fusion `EVAL.md`.
- Hardware detection: `python -m polder_sdk.hardware` prints a JSON report of the OS and CPU
  architecture, memory, CPU features (AVX2, AVX-512, NEON), and GPUs with their memory (DXGI on
  Windows, `system_profiler` on macOS, `/sys/class/drm` and `nvidia-smi` on Linux), and with
  `--with-llama` the devices `llama-server --list-devices` reports. Standard library only, no WMI,
  and every probe has a timeout. See `docs/operations/hardware-detection.md`.
- Automatic profile selection (profile contract v2, ADR 0010). A profile's `match` gains `os`,
  `arch`, `gpu_vendor`, `backends`, `memory_gb` (`min`/`max`), `gpu_memory_gb_min`, and
  `unified_memory` (as hardware detection reports or infers it), and
  `python -m polder_sdk.profile select [--with-llama PATH] [--json]`
  recommends the most specific matching profile in one sentence ("Recommended: … This computer
  has 96 GB of memory and …, so …"), falling back to `cpu-16gb` with a warning. The choice and a
  hardware fingerprint are recorded in `state.json` (the data directory, or `data/` in a
  checkout); after a hardware change Polder proposes a profile but never switches on its own.
  `tools/setup.py --profile auto` detects, chooses, and records; `tools/run-all.py --profile
  auto` starts the recorded profile. `profiles/schema.json` is the JSON Schema of a profile, and
  the tests validate every profile against it and fail when two profiles tie.
- A profile's `inference` block (`model`: a `tools/models.yaml` name, `ctx_size`) sets the
  inference server's model and context size through the new `from_profile` and `ctx_size` keys
  of a `llama-server` service; `tools/run-all.yaml` keeps today's Qwen3.5-4B with 8192 tokens as
  the fallback, and `cpu-16gb` sets the same values.
- Serving profiles `amd-unified-64gb` (AMD Ryzen AI Max, 64-128 GB unified memory, Vulkan,
  Windows or Linux; measurements from the community profile `strix-halo-serving`) and
  `apple-silicon-32gb` (Apple Silicon, 32 GB or more, Metal; not measured yet).
- `THIRD-PARTY-LICENSES.md`, generated by `tools/third_party_licenses.py`: the license of every
  Python package (default install and each optional extra) and every Node runtime dependency, with
  the packages whose license is unknown marked. A NOTICE paragraph says that Confluence and Jira
  are trademarks of their owners.
- Architecture decision records 0006 to 0015 (status Proposed) for the beta: packaging and
  desktop shell, per-user data directory, network policy and model provisioning, one inference
  runtime, hardware detection and profile contract v2, settings store and local administrator,
  branding and theme contract, assistant persona, signing and distribution, and the process
  model and stop protocol. See `docs/adr/`.
- A contrast check for the brand colors (ADR 0012). The settings page and `PUT /api/settings`
  refuse a theme whose colors changed unless it reaches WCAG 2.2 AA: the accent as text on the
  page, panel, and hover backgrounds (4.5:1), the text on an accent button (4.5:1), the focus ring
  (3:1), and the secondary color as text on the page (4.5:1). The gateway answers 400 `invalid`
  with the ratios per failing color in `fieldErrors`. Under each color the page lists its checks
  with the ratios, offers the nearest passing tone (same hue, other OKLCH lightness) in one click
  with the ratio before and after, and previews both themes live. The math is one dependency-free
  module, `apps/web/src/app/services/palette.util.ts`, copied byte for byte to
  `apps/api/src/common/palette.ts`; a gateway test fails when the copies differ, and both run the
  same test vectors. The default light secondary color is now `#7a5810` (was `#a87a12`, 3.7:1 on
  the page), so the built-in palette passes. See
  [Settings and the admin token](docs/operations/settings.md#branding-product-name-and-colors).
- The neutral colors (page background, panels, borders, body and gray text) take the accent's hue
  at a low chroma in both themes, so a non-green brand no longer sits on green-gray surfaces. The
  default accent keeps the current values; the success, error, and warning colors never change.
- The product name and brand colors apply before the first paint: the web app caches the last
  branding the gateway reported in local storage (`polder.branding`), and `theme-init.js` sets the
  title, the start-up screen's label and background, and the colors from it. Page titles follow a
  saved product name at once. `index.html` names "Polder AI" by default, and its no-script note
  names no product.
- The `polder` command (new package `packages/launcher`), so nobody needs to keep a terminal open:
  `uv run polder start` checks the ports (naming the program that holds a taken one), starts
  `tools/run-all.py` in the background, waits until the gateway answers, and opens
  <http://127.0.0.1:3000>; `polder status`, `polder index` (indexing without a second terminal),
  `polder logs [--follow]`, `polder stop`, and `polder doctor` (uv, Node.js, pnpm, profile, data
  directory, models, llama.cpp, ports; a plain-language fix for each problem). Double-click
  `Polder.command` (macOS), `Polder.cmd` or `polder.ps1` (Windows) to start; they run offline and
  never download anything. The docs show a Linux desktop entry. Setup now ends with these commands;
  the run-all commands stay for developers.
- run-all's control channel (ADR 0015): it listens on a free port on `127.0.0.1` and writes the port
  and a random token to an owner-only `run.json` next to `state.json`, which it removes on exit.
  `GET /status`, `POST /stop`, and `POST /index` need the token and refuse non-loopback clients,
  foreign `Host` headers, browser requests, and slow or malformed requests. `polder` uses only a run
  file that you own and nobody else can read (on Windows an owner-only access list), opens only a
  loopback gateway address, proves the supervisor knows the token before it sends it, never follows
  redirects, and strips terminal escapes from what it prints. A stop asks the services one by one,
  the last of the inventory first (`SIGTERM` to each service's process group, `CTRL_BREAK` on
  Windows), waits up to the grace period, kills what still runs, and reports which services stopped
  cleanly. `SIGTERM` to run-all and the exit of a `--parent-pid` process stop it the same way. New
  run-all options `--detached`, `--preflight` (ports, prerequisites, and configuration as JSON),
  `--no-control`, and `--parent-pid`; new inventory keys `gateway`, `index`, and a top-level
  `shutdown:` block (`grace_s`, `step_s`). A busy-port warning now names the program that holds the
  port.
- A feedback channel for beta testers. `uv run python tools/diagnostics.py` (`--markdown` for a
  code fence, `--out FILE`) prints a redacted JSON report to paste into an issue: version and git
  commit, operating system and Python, the hardware report, the active profile, whether the
  models of that profile are on disk, the uv, node, pnpm, and llama.cpp versions, the health of
  every `tools/run-all.yaml` service on `127.0.0.1` (no redirect is followed), and the last lines
  of the run-all log. The home folder, user name, URL query strings, tokens, and long key-like
  strings are masked, log lines that may hold a question, answer, or document text are withheld,
  and nothing is sent anywhere. The new "Beta test report" issue form asks for it, with the
  hardware, the BIOS video memory setting of AMD Ryzen AI Max machines, and a privacy check.
  `.github/labels.yml` lists every label, with new `sev/*`, `os/*`, and `hw/*` triage labels, and
  `tools/sync-labels.py` applies it with the `gh` CLI (dry run unless `--apply`). See
  `docs/operations/reporting-a-problem.md`.
- Model downloads follow ADR 0008. `tools/download-models.py` contacts only an allow-list of
  hosts in code (`huggingface.co` and its LFS and Xet download hosts), checks every redirect hop
  against it, and stops at any other host. An interrupted download resumes with an HTTP range
  request, but only for a `.part` file this tool created for the same URL and pin and only when
  the server confirms with `206` and the same `ETag` or `Last-Modified`; otherwise it starts over.
  Transient errors are retried with backoff (`--retries`, default 5), and the SHA256 is checked
  over the whole file before it is moved into place. A partial file is reopened only when `lstat`
  shows a regular file (no link, FIFO, or Windows reparse point) with the recorded file id; a file
  never grows past its listed `size` or 64 GiB. Repository paths are refused when they would
  misbehave on some OS (Windows device names, trailing dots or spaces, control and bidirectional
  characters, non-NFC names).
- Per-file SHA256 pins for Hugging Face snapshots: every `hf` entry in `tools/models.yaml` now lists
  `files:`, a list of `path` and `sha256` items, one for every file it fetches, and the download,
  `verify`, and the model pack check them. Like a GGUF entry without `sha256`, an `hf` entry without
  `files:` is refused unless `--allow-unpinned` is passed; setup never passes it on its own. The new
  `pin` command takes the hashes of LFS files from the repository listing (`?blobs=true`) and hashes
  only small Git files, and `--write-hashes <copy>` writes them into a copy of `models.yaml` for
  review. The pins in this release were obtained that way. `hf` entries must now pin `revision` to a
  commit, and `cache_ref` must be a plain branch name.
- The full `bge-m3` snapshot (in-process embeddings) is limited to what sentence-transformers
  loads: the module configs, the tokenizer files, and `pytorch_model.bin`, the only PyTorch weights
  at the pinned revision. The ONNX export, the FlagEmbedding heads (`*.pt`), and the images are no
  longer downloaded.
- `--no-proxy` for `tools/download-models.py`: connect directly, ignoring the proxy environment
  variables and the macOS and Windows system proxy settings that are used by default.
- `--progress json` for `tools/download-models.py` and `tools/model-pack.py`: one JSON object per
  event (`model`, `file`, `phase`, `bytes`, `total`, `rate`, `eta`) on standard output, for the
  setup wizard.
- Offline model packs for air-gapped machines: `tools/model-pack.py create --profile <id> --out
  <pack.zip>` packs the GGUF files and snapshot files a profile needs, with a `manifest.json` of
  sizes, hashes, and pinned revisions; `tools/model-pack.py import <pack.zip>` checks every file
  against `tools/models.yaml` and refuses unsafe names, links, compressed or unlisted files, sizes
  that differ from `models.yaml`, other revisions, and packs that do not fit on the disk before it
  writes anything. It never uses the network. See
  [Model downloads and packs](docs/operations/model-downloads.md).
- Runtime settings (ADR 0011): an admin changes the product name, the four brand colors (accent
  and secondary, light and dark), the assistant's name and gender, and the language in the web
  app under Administration > Settings, without a restart. The gateway stores them as overrides in
  the new `app_settings` table (migration 000010) over the new `branding` section of
  `polder.yaml`, the `assistant` section, and `language`, and audits every change. It reads the
  language and the assistant per request, for its own answers and fusion's `persona`. New
  endpoints: the public `GET /api/branding` (product name, colors, assistant name) and the admin
  `GET`/`PUT /api/settings` (partial update; 400 `invalid` with `fieldErrors`). With
  `settings.locked: true` the settings are read-only (409 `locked`). The settings routes refuse a
  foreign `Host` or `Origin` (403 `untrusted_request`).
- Single-user admin, for a single-user machine: with sign-in off, the gateway creates a
  per-installation admin token (`data/admin-token`, mode 0600 or an owner-only ACL on Windows, or
  `POLDER_DATA_DIR`, or `POLDER_ADMIN_TOKEN`) and logs where it lives, never the token.
  `python3 tools/admin-url.py` (standard library only) prints a sign-in link
  `http(s)://127.0.0.1:<api.port>/admin/claim?code=…` whose claim code is derived from the token,
  works once and expires after five minutes. Opening it sets the `polder_admin` cookie (12 hours)
  that makes this browser the admin of the settings and of roles and permissions (403
  `admin_required` without it) and returns to the web app, on the gateway's own origin when it
  serves the app. "Sign out of administration" on the Settings page (`POST /admin/logout`) ends
  every admin session. `GET /api/config/capabilities` reports the admin as `admin`; the audit
  records `local-admin`. Delete the file and restart to rotate the token. See
  [Settings and the admin token](docs/operations/settings.md).
- A [known issues](docs/known-issues.md) page for the limitations of the current main branch, and
  a refreshed [roadmap](docs/roadmap.md) with a beta section.

### Changed

- Dependency updates: uuid 14, pino-pretty 13, and pino-roll 4 in the gateway; vitest 5.1 with
  `@vitest/coverage-v8` 5.1 in the web app and shared types. The gateway's unit tests get a
  30-second timeout, because the SQLite migration specs ran past Jest's 5-second default on a
  cold Windows runner.
- The API gateway runs on NestJS 12 (`@nestjs/*` 12.x, `@nestjs/config` 12) with nestjs-pino 5,
  pino 10, and pino-http 11, and the web app on Angular 22.3. Minor and patch updates:
  typescript-eslint 8.73, prettier 3.10, `@nestjs/throttler` 6.8, better-sqlite3 13.2, supertest
  7.3.2, `@types/supertest` 7.2, marked 18.2, tslib 2.9, zone.js 0.16.3.
- The API unit tests run on Jest 30 and need Node.js 24.9 or newer. Running Polder from source
  needs Node.js 22.22.3 or newer on the 22 line, or 24.15 or newer (`engines`, as Angular
  requires).
- Dependabot no longer proposes major updates of `@types/node`, which follows the Node.js major
  in `.node-version`, and skips `@material/material-color-utilities` 0.4.0, whose broken ESM
  imports fail the web unit tests (upstream issue #195).
- The bearer-token middleware of the document-tools service moved to `polder_sdk.bearer`, where
  the filesystem agent uses it for `/projects`; its behavior is unchanged.
- Document tools: a tool can be added without changes to the web app or the gateway. `GET /tools`
  returns a result description per tool: the payload's fields, each with a key, a label in the
  service language, and a kind (`text`, `number`, `boolean`, `date`, `list`, `countries`, or
  `table`), and the web app renders results from it. In `@polder-ai/shared-types`,
  `DocumentToolResult` is one generic type with `payload: Record<string, unknown>`;
  `PdfOriginPayload` and `PdfOriginResult` are removed.
- Document tools: `documentTools.enabledTools` chooses which tools are offered and in what order
  (default `["pdf-info"]`). `pdf-origin` is an optional example for trade documents and is off by
  default; add it to `enabledTools` to keep offering it.
- Text that agents write into the index is in English, so the index format no longer assumes one
  language. Image markers read `[image: name — OCR excerpt]` in every agent. The filesystem agent
  writes page headers as `[page N]`, HTML titles as `[title]`, names PDF images
  `pageN-imageM.png`, and uses English labels for JSON and XML (`flow overview`, `connected to`,
  `receives from`, `required`, `(part N)`). The Confluence agent titles an attachment without a
  name `(attachment)`. The filesystem parser versions and the Confluence and Jira extraction
  versions are bumped, so the next `polder index` run re-processes the affected documents once.
  Run the full pipeline, not only the index rebuild, so image links are kept.
- The Tesseract languages of the Confluence agent (`ocr.languages`) and the Jira agent
  (`media.ocr_languages`) can be configured, as in the filesystem agent. The default is
  `["eng"]`; it used to be fixed at English plus Dutch. Changing the setting re-runs OCR on all
  images once. For Dutch documents, set `["eng", "nld"]`; that also keeps the existing OCR cache.
- A fresh install no longer creates database tables that no code uses. A new migration (000011)
  drops those tables from existing databases if they are present, so upgraded and fresh
  databases end with the same schema. The migration chain keeps every name and number, so
  existing databases upgrade as usual. If a dropped table still held rows, the API logs a
  warning with the table names and row counts at startup.
- The fusion evaluation set, the embedding-parity check, and the example configuration no longer
  use real-world names: the `legislation` source kind is now `policy`, laws, bodies, and tickets
  are fictional, and the parity sentences match the bundled sample corpus. The evaluation set
  stays in Dutch on purpose, to cover a non-English corpus.
- `access.roleGroupPrefixes` in `polder.example.yaml` lists only `Polder_`, and the role form hint
  uses `Polder_Finance`.
- The relevance gate documentation says `minRerankScore: -5.0` is not tuned for any domain and
  should be re-measured on your own corpus.
- The filesystem agent classifies through the inference server that already runs
  (`classifier.backend: "openai"` in `config.example.yaml`), so a fresh install needs no Ollama.
  The ingest profiles keep Ollama through their overlay; the serving profiles drop their `ollama:`
  block and run at most 2 classifications in parallel. The `ollama` service in `run-all.yaml` is
  `optional`: when it is not installed, run-all skips it with a notice and `polder doctor` reports
  it as OK. A `config.yaml` without a `backend` key still uses Ollama, and an existing
  `config.yaml` keeps Ollama until you set `classifier.backend: openai`, which reclassifies every
  document once (#51).
- The API gateway serves the web app: open <http://127.0.0.1:3000>, one address for the app and
  its API, instead of the `ng serve` development server on :4200. The gateway serves the build
  from `api.webRoot` (default `apps/web/dist/web/browser`, override `POLDER_API_WEB_ROOT`) with a
  strict Content-Security-Policy (`script-src 'self'`), `X-Content-Type-Options: nosniff`,
  `Referrer-Policy: no-referrer`, and `X-Frame-Options: DENY`; hashed bundles are cached for a
  year and `index.html` is revalidated on every load. Deep links fall back to `index.html`;
  `/api/*` and `/healthz` are never shadowed. Without a build the gateway serves its API only,
  as before.
- `tools/run-all.py` builds the web app before it starts the services when the build is missing
  or older than its sources, and no longer starts `ng serve`. The new `--dev` flag starts the
  development server on :4200 (the `dev:` block in `tools/run-all.yaml`); `--skip-build` now
  also skips the web build in the default mode.
- The web app's theme bootstrap moved from an inline script in `index.html` to
  `public/theme-init.js`, and the production build no longer inlines critical CSS (which added
  an inline `onload` handler), so the app runs under `script-src 'self'`.
- The web app calls the API on its own origin whenever the gateway (or a reverse proxy in front of
  it) served the page, on any port; only a page from the development server on :4200 calls the
  gateway on :3000.
- The dependency review on pull requests now uses an explicit `allow-licenses` list instead of the
  deprecated `deny-licenses`, with PyMuPDF exempted by name because it only lives in an optional
  extra.
- The `pdf-fallback-agpl` extra pins `pymupdf>=1.24,<2`: PyMuPDF 2.x pulled `pymupdf-layout` and
  `pymupdf4llm` (no license declared on PyPI). The lock drops those two and four packages only
  they needed. The docs now say that OCR of scanned PDFs in the file-share agent needs this AGPL
  extra, and what the `model` and `local-models` extras install (PyTorch, NVIDIA wheels on Linux).
- The web app moves from Angular 22.1 to 22.2, which fixes three denial-of-service advisories in
  `@angular/router`.
- `tools/download-models.py` fetches the files of Hugging Face snapshots itself, with the standard
  library, instead of through `huggingface_hub`, so they pass the same host allow-list, resume,
  and hash checks as GGUF files. They land in the same cache layout; without the right to create
  links (Windows without Developer Mode) each file is moved into the snapshot folder.
- The default product name is now "Polder AI". The web app takes the product name and colors from
  `GET /api/branding` at startup and keeps `branding.json` (now with an optional
  `secondaryColor`) as the fallback while the gateway is unreachable.

### Removed

- The automatic conversion of `.pkl` index metadata to JSON, in `polder_sdk.metadata` and the
  Confluence agent. Polder never writes `.pkl` files, and such a file is now ignored.
- The automatic renaming of an old `bge-m3-confluence.index` file in the Confluence index rebuild.
- The code in the filesystem agent that added its own folder to Python's import path, left over
  from the layout before the agent became a package.

### Fixed

- Windows: the gateway keeps its admin token on disk in three cases where it kept it in memory
  with a security warning, so that sign-in links from `tools/admin-url.py` did not work and the
  token changed on every restart: when Polder runs as the computer's built-in Administrator
  (Windows Server and many cloud images); when Polder was started from PowerShell 7, whose module
  path kept Windows PowerShell from loading `Get-Acl` (the gateway now reads permissions without
  it); and when its private folder kept SYSTEM and Administrators, which `icacls /inheritance:r`
  leaves in place for a new folder in the user profile or `%TEMP%` (the gateway now removes them,
  as the Python services already did). The data-folder check no longer warns, wrongly, that the
  built-in Administrator's folder is open to other accounts.
- The setup wizard returns to the indexing step after a restart until an index run has started;
  run-all records it in `index-state.json`. The wizard now shows run-all's reason for a refused
  index request instead of "run-all cannot do this yet" (#129).
- `polder doctor` warns when no index run has started since the setup, because questions find
  nothing until the documents are indexed (#129).
- The chat no longer shows "Source gateway was skipped" when nothing was found (#129).
- On macOS, `Polder.command` now checks for the quarantine mark before it runs the Python (every
  command except `stop`) and, if the mark is there, explains it and prints the `xattr` command
  without running the Python. Before, "Open Anyway" let the Python run on macOS 27 and macOS then
  refused each native library, so the services stayed down with no explanation. `polder doctor`
  now reports the mark and points to the install guide for a "library load disallowed by system
  policy" error (#128).
- run-all no longer starts Ollama when no configured component uses it, and starts it with
  `OLLAMA_NO_CLOUD=1`. Before, every start launched Ollama, which on macOS opened a connection to
  ollama.com within half a second to fetch model recommendations. Ollama now starts only for
  `classifier.backend: ollama`, or for vision OCR in the filesystem, Confluence, or Jira agent.
  Naming `ollama` in `--only` starts it even when nothing uses it, alongside the other services
  you name. A `tools/run-all.<profile>.yaml` without `needed_when` still starts Ollama as before,
  now with `OLLAMA_NO_CLOUD=1`. An Ollama you run yourself is not touched (#130).
- `tools/build-bundle.py` no longer stops at the package install with "the argument
  '--no-compile-bytecode' cannot be used with '--compile-bytecode'": uv refuses the flag next to
  the `UV_COMPILE_BYTECODE` variable, whatever its value, and the build set that variable itself.
  The build now passes the flag only and leaves the variable out (part of #49).
- A language saved under Administration > Settings now reaches the fusion service: the gateway
  sends it with each question as the optional `language` of `FusionRequest`, and fusion's prompt,
  its "nothing found" answer and the uncited check follow it at once. A saved language now takes
  precedence over `fusion.language`; to keep fusion's own, reset the language under
  Administration > Settings. Before, fusion kept the language from `polder.yaml` even after a
  restart. An unknown `language` is a 422 (#124).
- Indexing and search work again when the data folder path has characters outside the Windows
  code page (for example a user profile named Jörg): FAISS index files are opened through
  Python instead of the ANSI code page (#77).
- run-all starts the llama.cpp build the profile's `llama.backend` asks for, so a bundle runs its
  Vulkan build for a GPU profile instead of the CPU build `active.json` names. It uses a build
  folder only when setup-llama's marker matches it, warns for an unpinned build and whenever it
  falls back, the setup wizard's hardware job probes the most capable verified build, and
  `tools/diagnostics.py` reports the binary run-all runs (#78).
- run-all and `tools/diagnostics.py` check `runtime/llama.cpp/active.json` the way `setup-llama.py`
  does (one folder name, a path inside the install directory, the `llama-server` binary, only
  `llama-server.exe` on Windows) and refuse a record that fails instead of starting whatever it
  points at (#69).
- The model downloader follows Hugging Face's current download host `us.aws.cdn.hf.co` again,
  so a fresh install can fetch the `hf` snapshots (bge-m3 tokenizer, mmarco reranker) and the GGUF
  files instead of stopping with "redirect refused". The host is allowed by its exact name, and
  every file is still checked against its pinned SHA-256 (#79).
- `tools/eval_citations.py` scores every 2xx answer of `POST /api/ask`: the gateway answers
  `201 Created`, which counted every real answer as an error (#36).
- `tools/third_party_licenses.py` starts pnpm (or `corepack pnpm`) by the path `shutil.which`
  found, so the `.cmd` shims on Windows no longer fail with `FileNotFoundError` (#37).
- A `polder.yaml` with only the key you meant to change is no longer suggested: it replaces
  `polder.example.yaml` as a whole, and without `identity.allowAnonymousIdentity` the gateway
  refuses to start. The docs now say to start from a copy of the example, and in data-directory
  mode `tools/setup.py` creates that copy as `<data>/config/polder.yaml` when it is missing,
  unless `POLDER_CONFIG` is set or the checkout has a `polder.yaml` (#38).
- The filesystem classifier's `openai` backend asks the server for its model
  (`GET /v1/models`) on start and uses that name in its log line, the eval report's Model column,
  and the classification cache key, so starting llama-server on another model re-classifies; it
  falls back to `classifier.model`, and says so, when the route fails. Its structured-output log
  line now comes from the `openai` backend's logger. The Ollama cache key is unchanged; files the
  `openai` backend cached under a `classifier.model` that the server does not serve are
  classified again once (#39). A path-like id the server reports, such as llama-server's
  `--model` path, is reduced to its file name in the log line, the eval report, and the cache
  key, so moving the models folder no longer re-classifies. Installs from `main` that used the
  `openai` backend since that fix classify their LLM-classified files again once. The eval
  report's Configuration and Labeled-set lines now show paths relative to the repository root,
  or the file name, instead of absolute paths (#59). Its error texts (a file that does not parse,
  a failed request, a backend that could not start) now show a path relative to the repository,
  under `~`, or as its file name only, and the home folder and repository root are redacted on
  macOS and Linux too, including a home with a space in its name. A path deeper below the home
  shows as `~/…/<file name>`, so a cloud-storage folder that names an account stays out, and the
  home is also recognized through a symlink, in another letter case or Unicode normalization,
  and in a `file:` URL (#67, #101, #104).
- Hardware detection infers `unified_memory: true` on Windows, where the pinned llama.cpp builds
  print no `uma` flag, for an AMD or Intel GPU whose firmware carve-out is its dedicated memory or
  whose llama.cpp device sees well beyond it, such as the AMD Ryzen AI Max (Radeon 8060S); a
  new `unified_memory_source` says `reported` or `inferred`. Discrete cards stay `null`
  (unknown) (#40).
- On Windows, a failure while `run.json` or the launcher's console log is being secured now
  raises the original error. Before, it was hidden by `[WinError 32]`, the file handle leaked, and
  a `.run.json.*.tmp` file stayed behind. The run-all control-channel tests no longer replace
  `subprocess.Popen` for the whole test process, and a run file that never appears fails the test
  instead of hanging it. The CI Python jobs time out after 30 minutes (#56).
- `polder start` saw Polder ready only when run-all's process id matched the process it started,
  which never happens on Windows, where the venv's `python.exe` starts run-all as a child: it now
  recognizes its run by a launch id that run-all writes to `run.json` (#55).
- `polder doctor` names the example config to copy for an agent without a config. A service that
  another program already serves (such as Ollama) is fine when it can tell which program that
  is, and a warning to check the port when it cannot, since Polder sends its requests there. An
  older run-all that does not know `--launch-id` is still recognized by its process id (#55).
- The settings page finds the nearest passing tone of a brand color with a coarse-then-fine
  lightness search instead of a step-by-step scan. It is about 7 times faster and suggests the
  same colors, so the palette sweep test in `apps/web` stays well within vitest's 5 s limit and
  `pnpm -r test` passes again (#57).
- `tools/third_party_licenses.py` reads the output of `uv` and `pnpm` as UTF-8, so it no longer
  crashes on Windows. A locked package that is not installed in the current environment (uvloop
  on Windows, or a package from an extra you did not sync) keeps its row from the committed file
  when the version matches, instead of turning **UNKNOWN**, so `--check` gives the same answer on
  every OS, and `--check` prints a diff. `THIRD-PARTY-LICENSES.md` now lists the licenses of
  `accelerate`, `sentencepiece`, and `pymupdf` (#58).
- The CPU check of a profile (`match.cpu_contains`) uses the processor brand name on Windows too,
  not the family string in `PROCESSOR_IDENTIFIER`. run-all no longer warns that a Ryzen AI Max
  machine does not contain "Ryzen AI Max" (#60).
- After a hardware change where the recommended profile is the recorded one, `setup --profile auto`
  records the new hardware and continues instead of asking. Only the refusal line of a real
  switch is shown as an error (#60).
- `setup --profile auto` asks the installed GPU build of llama.cpp which devices it can use, so
  the backend no longer has to be inferred. The new `tools/setup-llama.py --active-server` prints
  that build as JSON (#60).
- The gateway's CORS policy allows `PUT`, so the web app on its own port (development, the
  quickstart) can save a role edit and the settings.
- `tools/diagnostics.py` no longer masks package versions as e-mail addresses (`python@3.14` in a
  Homebrew path, `name@1.2.3` in a pnpm path); real addresses are still replaced by `<email>`
  (part of #52).
- With a data directory, the skip hints of run-all, `polder status` and `polder doctor` for an
  agent without a config file name `<data>/config/agents/<id>/config.yaml` and the full path of
  the example, instead of the repository-relative `agents/<id>/config.yaml` (part of #52).
- `polder logs` shows the other services and indexing again: the gateway logs a successful
  `GET /healthz` (the web app's 10-second connectivity poll) at debug level instead of info. The
  request log now also censors the `X-User-Id` and `Proxy-Authorization` headers, like the
  identity cookie, and the warning about an `X-User-Id` that does not match the cookie no longer
  prints either value (part of #52).
- Ctrl-C during `tools/download-models.py` or `tools/model-pack.py` prints one line instead of a
  traceback and exits with code 130. A partial download is kept and the next run resumes it; an
  unfinished pack or extracted file is removed (part of #52).
- `polder start` stops waiting as soon as the gateway fails to start and prints its last error
  line; `polder status` and `polder doctor` show that redacted line for any service that does not
  answer, marked when it comes from an earlier start. The gateway now runs without a file watcher
  by default (`--dev` keeps `nest start --watch`), so a failed start ends the process. The
  diagnostics report now also withholds log lines with an `input`, `input_value` or `detail`
  field (part of #52).
- On macOS and Linux, after a crash or `kill -9` of run-all, `polder stop` and `polder start` stop
  the services it left running (SIGTERM gateway first, then SIGKILL after the grace period), and
  `polder status` names them. `run.json` records the run's session and service process groups for
  this; a process counts only if it is yours and in the dead supervisor's session. If any survive,
  the run file is kept and `polder start` does not start (ADR 0016, part of #52).
- On macOS and Linux, `tools/build-bundle.py` removes the console-script launchers and scripts
  the package install writes to `runtime/python/bin` (it looked in `bin/bin`), so the build no
  longer stops with "files in the bundle name a folder of the build machine" (part of #49).
- On macOS, when the bundled Python is stopped at launch because the extracted files still carry
  the quarantine mark, `Polder.command` says so instead of showing `Killed: 9`. It prints the
  `/usr/bin/xattr -drs com.apple.quarantine` command for its install folder only when that folder
  holds nothing but Polder's own files, and never removes the mark itself. The `-s` flag keeps the
  command off files that links point to outside the folder. The install guide now makes removing
  the mark, after the checksum check, a step of the macOS install (part of #49).
- `Polder.command` also treats Unicode C1 controls (U+0080 to U+009F), the line and paragraph
  separators (U+2028, U+2029) and bidi controls (U+061C, U+200E, U+200F, U+202A to U+202E,
  U+2066 to U+2069) in the path of its folder as control characters: it asks you to move Polder to
  a folder whose path has only ordinary characters and prints no command. `tools/build-bundle.py`
  refuses a macOS or Linux bundle whose top level has a name `Polder.command` does not accept
  (#107).
- The admin sign-in docs, the web app's sign-out hint, and `polder.example.yaml` say how to get a
  sign-in link in an installed Polder: start it again with the launcher, or run the bundled
  Python with `POLDER_DATA_DIR`. `tools/admin-url.py` points to the launcher when it runs in a
  bundle without that variable (part of #49).
- `polder start` reports Polder ready only once the services an answer needs answer too
  (`start_waits: true` in `tools/run-all.yaml`, set for fusion and rerank). It names the ones that
  still do not answer when it gives up, and stops waiting when one of them fails before it
  answered (#99).
- `POST /api/ask` answers HTTP 503 `fusion_unavailable` ("Polder is still starting, or the answer
  model is not running. Try again in a moment.") instead of HTTP 500 while the fusion service
  refuses the connection or is not ready (#99).
- In an installed Polder, the gateway's startup line about the admin token, and its error for an
  invalid, expired or used sign-in link, say to start Polder again with `Polder.command` (macOS) or
  `Polder.cmd` (Windows) for a sign-in link, instead of running `python3 tools/admin-url.py`,
  which does not work there. A checkout keeps the old text (#106).
- On macOS the Confluence and Jira agent servers and the index rebuilds of all three agents use a
  proxy set in the environment (`HTTPS_PROXY`, `HTTP_PROXY`, `ALL_PROXY`, `NO_PROXY`, either case,
  also from `.env`) for a remote model server, as on Linux and Windows. They still ignore the proxy
  in the macOS network settings. run-all now merges `NO_PROXY` from `.env` with its loopback
  entries instead of ignoring it. Importing the agents' command modules no longer changes the
  environment, so the test suite no longer depends on test order on macOS (#103).
- `tools/build-bundle.py` passes `--no-compile-bytecode` to uv, so a `UV_COMPILE_BYTECODE` or
  `compile-bytecode` setting on the build machine can no longer make uv write bytecode that names
  the build folder, which made the build refuse the bundle (#100).
- Ingesting a large Jira backup no longer slows down with the square of the number of issues:
  status changes and links are grouped once instead of scanned for every issue (#115).
- Ingesting a large Jira backup no longer spends about 18 seconds per GiB counting the control
  bytes it strips from `entities.xml` (#116).
- document-tools: the country lookup for text without an exact country name is about five to six
  times faster. The fuzzy comparison runs inside rapidfuzz instead of once per word and country
  name in Python; the results are the same (part of #117).
- Jira agent: a backup that fails to parse no longer leaves `entities.xml` open (on Windows the
  file stayed locked until the process exited).

### Security

- run-all creates a random projects token for each run and passes it only in the environment, as
  `POLDER_FILESYSTEM_PROJECTS_TOKEN`, to services with the new `projects_token: true` flag (the
  filesystem agent and the API gateway). It is never on the command line, never logged, not in
  `run.json` or `--list`, and stays the same across restarts and reloads; an inherited value or
  one in `.env` is ignored. Without it, the agent answers every `/projects` route with 503.
- Document tools: every route except `GET /healthz` (uploads, job results, the tool list, `/docs`
  and `/openapi.json`) needs a random bearer token that run-all creates per run and hands only to
  the service and the API gateway (`POLDER_DOCUMENT_TOOLS_TOKEN`, environment only, never logged).
  A refused upload is never read. The gateway sends the token only to a loopback address, follows
  no redirect, and reports a refusal as 502 `document_service_error`. A gateway started by hand,
  or a service and gateway split over two runs with `--only`, needs the same token as the service.
  The token keeps out other accounts on the machine and web pages, not programs that run as the
  same user. The service takes the token out of its own environment at startup, so a child process
  such as Tesseract does not inherit it. The gateway logs one warning, naming the likely cause and
  the fix, the first time the service refuses its token (#120).
- Filesystem agent: a .docx or .xlsx file is skipped as oversized instead of decompressed when its
  zip holds more than 10,000 members, when its markup parts would inflate past 64 MB each or
  128 MB together (streamed worksheets excepted), or when the whole package would inflate past
  20 times the size limit or 512 MB. Embedded images and drawings are checked against their size
  limit before they are read (#53).
- Filesystem agent: a Windows junction inside a documents folder is no longer followed unless
  `follow_symlinks` is on, so a scan cannot leave the folder through one (#53).
- Document tools: PDF extraction reads at most `maxPages` pages (default 200) and stops walking
  the page tree there, OCR skips a page whose render would exceed `maxRenderPixels`, and a job that
  runs longer than `jobTimeoutSeconds` (default 300) is marked failed; the next job waits until
  the late run has ended, and its upload is deleted then (#53).
- Windows: folders Polder creates in its data directory get an access list that grants only the
  current user, and `icacls` is started by its absolute path; when restricting fails, setup and
  run-all warn (#53).
- Setup wizard: a folder to index that is, contains, or lies inside Polder's installation or data
  directory is refused, so Polder's own configuration and keys never reach the index (#53).
- Media served by the gateway carries a sandboxing Content-Security-Policy, `nosniff` and
  `Cross-Origin-Resource-Policy`, and SVG images are served as attachments, so an SVG from an
  indexed source cannot run script on the gateway's origin (#53).
- Chat answers render model-written HTML as text, keep links only when they point to this origin
  or to one of the answer's sources, and show only images from the gateway's own media route.
  Other links (`file:`, UNC, `search-ms:`, `ms-word:`, `data:`, `mailto:`, other sites) and images
  show as text, and only the app's own citation chips stay clickable (#53).
- `POST /api/documents/extract` limits multipart uploads to one file and two small fields, and
  the gateway's error responses and logs no longer repeat upstream messages (#53).
- The gateway creates its data folder readable by the current user only (on Windows with an
  owner-only access list) and warns at start-up when an existing data folder can be read by other
  users (#53).
- Windows: the admin token file is written through a private staging folder whose owner and access
  list are checked before the token is written, and an existing file is read only after its owner
  and access list are verified. When that cannot be done (for example PowerShell is blocked), the
  gateway keeps the token in memory instead. A token file that other users could read is replaced
  by a new token instead of being reused (#62).
- DNS rebinding: the gateway refuses any request whose `Host` is not its own address, and any
  write from a foreign `Origin`, with 403 `untrusted_request`; the agents and the fusion, rerank
  and document-tools services answer only loopback `Host` names (400 otherwise). A web page can no
  longer reach answers, media or searches through a rebound name (#53).
- llama-server no longer answers any web page: run-all starts every llama-server with a random
  per-run API key (passed through the environment, kept in the owner-only run file, never logged)
  plus `--no-slots`, `--no-webui` and `--no-cors-credentials`. Without the key it answers only
  `/health`. The SDK inference and embedding clients send the key to loopback servers only, and
  programs started outside run-all read it from the run file (#53).
- Internal HTTP clients (inference, embeddings, vision OCR, the Ollama classifier) ignore proxy
  settings for local (loopback) servers, and run-all adds the loopback addresses to `NO_PROXY` for
  every child, so document text never goes to a system proxy; a remote server you opted in to
  still goes through your proxy (#53).
- run-all refuses to start the reverse proxy without Keycloak sign-in, and the gateway refuses
  anonymous identity when `api.publicUrl` is set or `POLDER_MODE=prod` (#53).
- The filesystem agent refuses a bind address that is not loopback, like the Confluence and Jira
  agents (#53).
- The filesystem classifier no longer writes model output, which can quote documents, to logs
  above debug level, error messages, stored rationales on failure, or the evaluation report
  without `--show-model-text` (#53).
- The API gateway's `multer` is now 2.5.0 (was 2.4.0), which fixes a denial of service through a
  pending asynchronous `fileFilter` (GHSA-q7qp-rjg7-q26m); `zod` is 4.6.7 (was 4.4.3), which fixes
  unbounded memory use on oversized input (GHSA-mrhx-c7xc-m3w5). Both are pinned through
  `overrides` in `pnpm-workspace.yaml`. `pnpm audit --prod` still reports two moderate advisories
  in `glob` and `minimatch` through `typeorm`; their fix is a major upgrade.
- The admin routes (settings, roles and permissions, sign-in, sign-out) refuse a foreign `Host` or
  `Origin` (403 `untrusted_request`) and a write whose body is not JSON (415). `api.corsOrigins`
  is empty by default and counts only while the gateway does not serve the web app; `run-all
  --dev` sets it for the `ng serve` dev server.
- On Windows, Polder's data directory and its folders are private to your account alone. Python
  3.12.4 and later created them with entries for SYSTEM, Administrators and OWNER RIGHTS, which the
  owner-only `icacls` call kept. run-all and setup's model download now repair folders (including
  those under `config`) that still carry exactly that default, and setup, run-all and
  `polder doctor` report any other account with the `icacls` commands that remove it. Diagnostics
  reports also mask Windows account SIDs (part of #52).

## [0.1.0-alpha.3] - 2026-11-13

The first round of beta feedback, tested on Windows 11 with an AMD Ryzen AI Max: answers cite more
reliably and say so when they cannot, the quickstart abstains on questions its documents do not
answer, credential redaction catches far more labeled forms, and CI now runs on Linux, macOS, and
Windows. **Upgrading:** follow the re-index steps under Security so text redacted by the new rules
also leaves existing indexes.

### Added

- CI runs `pnpm -r test` on `windows-latest` in its own job, next to the Python checks that
  already run on Windows through the job matrix (#5).
- Community profile `profiles/community/strix-halo-serving.yaml`: a Strix Halo machine (Ryzen AI
  Max, 128 GB, Vulkan) that runs the whole serving stack, with the measurements from one machine
  reported in #6.
- An answer that ends up without a single valid citation is marked `uncited` by fusion on both
  endpoints, passed through by the gateway on `/api/ask` and `/api/chat/stream` (and stored with
  the thread, migration 000009), and shown in the web app with a note to check it before relying
  on it (#26).

### Changed

- The quickstart is now also verified on Windows 11 x86-64 (AMD Ryzen AI Max, `cpu-16gb` profile,
  partly warm install; [#10](https://github.com/polder-ai/polder/issues/10)). The README, tutorial,
  and roadmap say so, Linux stays unverified, and troubleshooting explains the harmless Hugging
  Face symlink warning on Windows.
- Fusion answers are sampled at temperature 0.1 instead of the SDK default 0.7, which let the same
  question produce different answers and occasionally none with a citation (#3). New settings
  `fusion.temperature` and `fusion.seed` (reproducible runs); `seed` is also an optional parameter
  of the SDK inference client.
- One top-level `language` in `polder.yaml` (`en` or `nl`, default `en`) now sets the language of
  the gateway's "nothing found" answer, which was always English, and of fusion unless
  `fusion.language` is set; `answerCode` is unchanged
  ([#9](https://github.com/polder-ai/polder/issues/9)).
- `polder.example.yaml`, which the quickstart reads when there is no `polder.yaml`, turns the
  fusion relevance gate on with `fusion.minRerankScore: -5.0`, so an unanswerable question gets the
  fixed abstain answer instead of a list of cited documents that looks grounded (#22). The value is
  calibrated for the pinned rerank model `cross-encoder/mmarco-mMiniLMv2-L12-H384-v1` (raw logits)
  on one corpus of 8 Dutch documents; re-measure it from the `best_rerank_score` log field when you
  change the rerank model or corpus. The code default stays off, and a `polder.yaml` copied from an
  older example keeps `minRerankScore: null` until you set it.

### Fixed

- The Confluence agent registers its startup and shutdown steps with a FastAPI `lifespan` handler
  instead of the deprecated `on_event` hooks, and the test run now fails on a deprecation raised
  from Polder's own modules (#8).
- `tools/run-all.py` no longer starts serving services on an ingest profile: each service in
  `tools/run-all.yaml` names its `roles:`, and services the profile's role does not run are
  skipped with one notice each and marked in `--list` (#6).
- `llama.gpu_layers` in a profile now reaches the llama.cpp servers: run-all adds
  `--n-gpu-layers <value>` to every `llama-server` service that does not pass it itself (#6).
- For a question the sources do not cover, fusion listed every retrieved snippet, with ids as raw
  text such as `(fs-2-0)` (#2). The new relevance gate `fusion.minRerankScore` returns the fixed
  abstain answer without asking the model; the quickstart turns it on (see Changed, #22).
- Citations the model writes in another form now count (#2, #20, #26). `(fs-2-0)`,
  `[Cite: fs-0-0]`, and `[oncall-runbook.md:fs-0-0]` become `[fs-0-0]`. A bracketed slug of a
  document name, also when truncated with `…`, becomes the citation of the one retrieved snippet
  it names (through its title, a heading, its file name, or a one-word name of at least twelve
  characters); any other slug is removed and listed in `invalidCitations`. The system prompt shows
  one example of the exact citation form.
- The issue templates applied labels that do not exist in the repository (`kind/*`, `area/*`,
  `needs-triage`), so new issues arrived without any label. They now apply `bug` or
  `enhancement`, the labels the project uses (#7).
### Security

- The filesystem agent redacts labeled credentials it missed before: compound, plural, and
  shorthand labels (`beheerwachtwoord`, `wachtwoorden`, `credentials`, `ww`), `API key` and
  `API-sleutel`, and numeric `pincode`, `toegangscode`, and `PIN` values. Lowercase prose after
  "is" or "wordt", such as "Het wachtwoord is verlopen", is no longer redacted; after `:`, `=`, or
  `|` the value is always redacted (#1).
- Every parser version is bumped, so the next pipeline run re-parses and redacts every indexed
  file. The re-parse moves the old, unredacted text into `file_versions`, and
  `polder-filesystem-pipeline --rollback` would restore it. After the first run, run
  `polder-filesystem-purge-full-text --yes` and then `polder-filesystem-rebuild-index --force-full`
  so the old text leaves the database and every index shard (#1).
- `sources.exclude_patterns` ignore case on every OS, and the example configuration excludes
  Dutch credential file names (`*wachtwoord*`, `*inloggegevens*`, `*toegangscode*`) (#1).

## [0.1.0-alpha.2] - 2026-11-13

Makes the quickstart work on a clean machine. In 0.1.0-alpha.1 it stopped at the indexing step;
this release reaches a cited answer from a fresh clone with empty model caches, without editing a
configuration file and without documents of your own (verified on macOS with Apple Silicon and the
`cpu-16gb` profile). It also moves the project to trunk-based development: `main` is the default
branch. Still open for v0.1.0: the agent contract and registry, generic OpenID Connect,
document-level access control, guardrails, tracing, evaluation sets per agent, and a first CI run.

### Added

- Shared Claude Code configuration in `.claude/`: a conservative permission file, the skills
  `verify`, `add-agent`, `add-profile`, and `release`, and role subagents. `AGENTS.md` stays the
  tool-neutral source for every assistant.
- A sample corpus in `examples/corpus/`: eight invented English and Dutch documents, with demo
  questions and expected answers in `examples/README.md`. The filesystem agent's example
  configuration indexes it by default; `POLDER_FILESYSTEM_ROOT` points it at a folder of your own.
- The filesystem agent indexes `.txt` and `.md` files and logs one line per scan for files it
  skipped because of an unsupported extension.
- `tools/setup.py` creates `agents/filesystem/config.yaml` from the example when it is missing.
- A first-answer tutorial, a troubleshooting page keyed by the messages you see, and a page on
  what setup downloads and creates and where it lands. The README quickstart is the short version
  of the tutorial.

### Changed

- The branch model moves from Gitflow to trunk-based development: contributors branch from and open
  pull requests against `main`, and a release is a tagged version-bump commit on `main` (see
  ADR 0005).
- CI, security, and Scorecard workflows target `main` and `release/**`. All actions are pinned to
  commit SHAs, and Dependabot runs monthly with grouped minor and patch updates and a seven-day
  cooldown.
- The documentation says "alpha" instead of "pre-alpha", separates what works today from the goal
  in the README principles and the roadmap, and no longer lists CI as done.

### Fixed

- Setup downloads the bge-m3 tokenizer files for the `cpu-16gb` profile and records the pinned
  revision in the Hugging Face cache, so indexing works offline on a clean machine. In
  0.1.0-alpha.1 the quickstart stopped at the indexing step.
- The reranker download shrinks from about 3.7 GiB to about 490 MB: only the files the service
  loads are fetched. Hugging Face entries in `tools/models.yaml` accept `allow_patterns` for this,
  and `cache_ref` to record the pinned revision under a branch name. Both bge-m3 entries use
  `cache_ref: main`, so the `apple-silicon-36gb` and `strix-halo-128gb` profiles also load the
  model offline after setup.
- `setup.py --with-ollama` checks for a running Ollama before it downloads anything, and its
  closing lines and dry run print real commands, including the indexing step.
- `run-all` skips an agent that has no `config.yaml` of its own, with one notice naming the file to
  create.
- A failed embedding preflight in the filesystem agent prints one line of cause and one command,
  and no longer suggests a download at runtime.
- The DCO check no longer fails Dependabot pull requests, and it rejects an empty author email.
  Scorecard and the scheduled CodeQL run are limited to the canonical, public repository.
- On Windows, setup's closing lines start run-all through `uv run`, and run-all's pnpm hint names
  the setup phase that exists (`--only node`).

## [0.1.0-alpha.1] - 2026-11-04

First pre-release. All v0.1 components are in place and the quickstart was verified end to
end on macOS (Apple Silicon) with the `cpu-16gb` profile. Not yet done for v0.1.0: the agent
contract and registry, generic OpenID Connect, document-level access control, guardrails, tracing,
and evaluation sets per agent (see the roadmap).

### Added

- Repository skeleton: Apache-2.0 license, governance and contribution guides, Gitflow branch model.
- Public-hygiene check that blocks private IP addresses, non-example email addresses, and Windows
  drive paths from being committed.
- GitHub Actions workflows for CI (Python, TypeScript, docs, hygiene) and security scanning.
- Documentation site (MkDocs Material) with the architecture overview, operations guides, and ADRs.
- Polder brand: logo, favicon, palette, and usage guide.
- `polder-sdk`: strict `${VAR}` environment references, system profile overlays, device
  detection, OpenAI-compatible inference and embedding clients (optional model name), VLM OCR
  with a configurable description language, chunking, document context, retrieval boosts,
  language detection, shard metadata and incremental shard reuse, media store,
  decompression-bomb guard, `locale` message catalogs, `platform_config` for the shared
  `polder.yaml`, and `net.require_loopback`.
- `polder-agent-filesystem`: file-share agent (PDF, Office, HTML, text, structured files, images
  with OCR) with domain sharding, secret redaction, scheduled ingestion, and search/ask endpoints.
  PyMuPDF is an opt-in extra (`pdf-fallback-agpl`) because of its AGPL license.
- `polder-agent-confluence`: wiki-export agent (Confluence XML/ZIP, PDF spaces, loose files, optional
  REST sync) with per-space shards, media, and OCR.
- `polder-agent-jira`: issue-tracker backup agent (Jira XML) with per-project shards, attachments,
  and OCR.
- `polder-fusion`, `polder-rerank`, `polder-document-tools`: platform services for grounded answer
  fusion with citation validation, cross-encoder reranking, and on-demand document tools (first tool:
  country of origin and dispatch from PDFs). Configuration lives in the root `polder.example.yaml`.
- `@polder-ai/api`: NestJS API gateway with streaming chat, persisted threads, role-based access to
  sources with audit log, OIDC sign-in through a BFF session, an anonymous single-user mode on
  loopback, and stable error and answer codes.
- `@polder-ai/web`: Angular web app for chat and administration, in English and Dutch, with light
  and dark themes and operator branding through `public/branding.json`.
- `@polder-ai/shared-types`: API contracts and the draft agent HTTP contract.
- Operator tooling: `tools/setup.py` bootstrap (uv, pnpm, llama.cpp, models per profile),
  `setup-llama.py` with SHA256-pinned llama.cpp release downloads (no vendored binaries),
  `download-models.py` with a license per model and opt-in for restricted licenses, and the
  `run-all.py` process supervisor with a single service-type table.
- System profiles `cpu-16gb`, `strix-halo-128gb`, and `apple-silicon-36gb`, plus a
  `profiles/community/` convention; every committed profile is validated in CI.
- Maintenance tools (config snapshots, embedding parity, DB checkpoints, media pruning and stats,
  media evals, pipeline runner) that discover agents from their `agent.yaml`.
- Deploy templates: a hardened systemd unit for the inference tiers and Windows scheduled-task
  scripts.
- Paragraph packing (`embeddings.chunk_pack_chars`, on in the example configs): short paragraphs
  such as checklist lines are merged into one chunk, so a procedure is retrieved as a whole.
- `links.path_map` in the file-share agent: show users the share path instead of the server's
  directory layout.

### Security

- Fusion escapes retrieved snippets, the user question, and the previous answer before they reach
  the prompt, so none of them can close its prompt envelope.
- Internal services refuse to start on a non-loopback host.
- The agents' status pages escape every interpolated value, and jira search runs off the event
  loop.
- The file-share agent's admin endpoints (`/api/run`, `/api/rebuild-index`) are disabled when no
  API key is configured.
- The API checks the id_token nonce, requires a session secret of at least 32 characters, and
  allows anonymous mode only on loopback.

[Unreleased]: https://github.com/polder-ai/polder/compare/v0.1.0-alpha.3...main
[0.1.0-alpha.3]: https://github.com/polder-ai/polder/compare/v0.1.0-alpha.2...v0.1.0-alpha.3
[0.1.0-alpha.2]: https://github.com/polder-ai/polder/compare/v0.1.0-alpha.1...v0.1.0-alpha.2
[0.1.0-alpha.1]: https://github.com/polder-ai/polder/releases/tag/v0.1.0-alpha.1
