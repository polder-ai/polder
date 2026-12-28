# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project
adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.1.1] - 2026-12-28

Fixes since 0.1.0, no new features. After the update, the next indexing run reads Word files again.

### Changed

- On Windows, `polder doctor` no longer calls a permission for sandboxed apps on the install folder
  "other accounts". It is still a warning, now with its own explanation and remedy (#475).
- `--force` and `--force-full` of the index rebuild now embed every chunk again instead of reusing
  vectors, so they take longer. An ordinary run after an upgrade still reuses unchanged vectors (#506).

### Fixed

- The Linux documentation now names the system package `libgomp1` (`libgomp` on Fedora and RHEL).
  Without it, llama-server does not start on a minimal installation. See
  [Troubleshooting](docs/troubleshooting.md).
- After an update from 0.1.0 or 0.1.0-rc.1, the setup wizard can change the documents folder again.
  It took the untouched settings of those releases for a file edited by hand, and refused (#308).
- Projects: the size limit that applied to an upload is stored with the file, and the indexing job and
  calculations hold the stored file to it, instead of to the 100 MB ceiling. Changing the limit does
  not affect files that wait for indexing (#403).
- The memory check and the notes of `cpu-32gb` and `cpu-48gb` now count the memory llama.cpp's
  processor build takes for repacked weights: about 18 and 43 GB in all, not 15 and 30. Automatic
  profile choice does not change; `polder doctor` now warns when one of them was chosen by hand on a
  computer with less memory than that (#496).
- After a change of `embeddings.model`, vectors of the previous model are no longer reused or mixed
  with new ones, also when both models have the same dimension. Each shard now records its model. If
  you changed the model before this release, run the agent's rebuild command once with
  `--force-full` (#506).
- A question during an index rebuild, or a crash halfway through saving, can no longer pair the
  vectors of one version with the texts of another. An agent refuses such a pair and keeps using the
  previous version (#507). On Windows, a question at the moment of the swap waits briefly for the
  files. If they stay locked, the agent uses the previous version when it has one loaded.
- Confluence and Jira: after an upgrade that raises the embedding version, an ordinary run rebuilds
  the shard instead of adding every chunk a second time. One run with `--force-full` repairs a shard
  that already has duplicates (#508).
- Confluence and Jira: an export that cannot be read no longer passes as a successful run or stops
  the exports after it. It is skipped without a change to the database, the others are ingested and
  indexed, and the pipeline exits 1. This includes a Jira backup without `entities.xml` or with one
  that is cut off; the latter could remove comments from issues (#509).
- Confluence and Jira: `rebuild-index` and the pipeline exit 1 when a shard fails to build, after
  the other shards are built, and the log names the failed ones. Before, a scheduled run looked
  successful with part of the content missing from the index (#510).
- A scan in a Word file with a letterhead is read with OCR again, all of it. Text in a header, a
  footer, a note, or a text box no longer counts as the text of the page (#511). Upgrading: the next
  indexing run reads every `.docx` file again, and `.doc` files with it; unchanged text is not
  classified or embedded again. A file in a project is not read again: remove it and add it again.
- Code blocks and diagrams in an answer stay as the model wrote them (#513). Citation repair could
  change or remove node labels in them. Code copied from a document also keeps its `<`, `>`, `&` and
  quotes, which could show as `&lt;` or `&quot;` and kept a diagram from being drawn. An answer with
  a citation only inside a code block now gets the note that it could not be linked to a source.
  Answers already stored in a chat do not change.
- Hybrid search no longer drops its best hits: a chunk with the exact code from the question, such
  as an invoice number, comes first, and the best semantic hit always keeps a place, also in
  projects and incognito chats (#513). `search.hybrid.exact_code_places: 0` and
  `keep_first_dense: false` restore the old ranking.
- Diagrams in the chat (#513). A short Mermaid block can no longer freeze the page: a diagram that
  would take long to lay out stays code (see [Size limits](docs/diagrams.md#size-limits)), and a
  diagram's own settings (`%%{init}%%` or front matter) are ignored. A diagram with a link to a web
  page is drawn, without the link, instead of staying code. When the drawing library does not load,
  a line below the code says that reloading the page helps. Animated arrows stand still when the
  system asks for reduced motion.
- Stop now stops the model, in the chat, in a project, in a calculation, and in incognito. Before,
  the answer was generated to the end and the next question waited behind it. Leaving the page also
  ends the answer; the part already written is kept in the chat, except in incognito (#513).
- On Windows, `polder doctor`, setup, and start no longer say that the data folder "is not owned by
  you" after a first start with "Run as administrator". They accept a folder of the Administrators
  group when you are a member of that group and its permissions let in nobody but you (#517).
- An answer that only says that the sources hold no information on the question no longer gets the
  note that it could not be linked to a source, nor a note about the documents it used, also when the
  model says it in its own words. An answer that states a fact without a source keeps the note
  (#519, #493).
- `deploy/windows/install-as-task.ps1` can now register its start-at-boot tasks for a `-User`
  other than the account that runs it. It asks for that password on each run (Windows does not
  store it, so keep it) and gives the account the right "Log on as a batch job" (#521).
- Stopping a scheduled task of `deploy/windows/install-as-task.ps1` now also stops its llama-server;
  when you update, end the old llama-server once. The script also gives the task account access to
  llama.cpp, and stops before it changes anything when that account cannot read Python, the packages
  or the model. See [Deployment](docs/deployment.md#7-windows).

### Security

- The inference tiers installed with `deploy/systemd` or `deploy/windows` now need an API key, as
  the servers `run-all` starts already do, and ignore `LLAMA_ARG_*` variables. They also pass
  `--no-chat-input-special`, as `run-all` already does. If you installed them, run
  `tools/setup-llama.py` and the install steps again, then restart the tiers and Polder. Other
  installations are not affected. See [Deployment](docs/deployment.md).
- Text from documents stays plain text in more prompts: the file classifier, the explanation of a
  calculation, and the earlier answers in a follow-up question escape `<` and `>`, as answers already
  did. Files are not classified again for this.

## [0.1.0] - 2026-12-25

The first final release. The entries below are the changes since 0.1.0-rc.1.

### Added

- Hybrid search in the filesystem agent (#296): a keyword (BM25) index next to every shard, merged
  with dense search by reciprocal rank fusion, so exact invoice numbers, years, and names are found.
  On the large retrieval set, Recall@10 rises from 0.69 to 0.80 on `amd-unified-64gb`, and for
  exact terms from 0.54 to 1.00. Upgrading: existing shards get their keyword index at the next
  index rebuild, without re-embedding. `search.hybrid.enabled: false` searches dense only.
- Question filters in the filesystem agent (#437): a period or file type named in the question, in
  English or Dutch, narrows the search ("the PDFs from 2024", "facturen sinds maart", "the JSON
  price list"). A filter that would leave no hits is dropped, and the search response reports the
  filter it used. A document's day is recorded on the local clock; existing shards get it at their
  next rebuild. `search.question_filters.enabled: false` turns the filters off.
- Calculations over some of the periods (#353): "the average price of item X in March", "in Q3",
  "except the first", "from March to June", in English and Dutch. Polder reads the periods from the
  question and each document's period from its name, says which documents it used, and names those
  whose period it cannot tell.
- Two system profiles for computers without an Apple Silicon or Ryzen AI Max GPU path (#429):
  `cpu-32gb` (32 to 45 GB, Qwen3.5-9B) and `cpu-48gb` (48 GB or more, Qwen3.6-35B-A3B), both with a
  16384-token context. Setup picks them automatically instead of `cpu-16gb`. They run on the CPU and
  are measured on one fast machine only, where a long prompt took more than a minute to the first
  word. The setup speed test still offers the smaller profile when answers are too slow.
- Failed files can be retried from the web app: **Administration > Indexing** shows **Retry failed
  files** with the number of files, and `polder index --retry-failed` does the same from a terminal
  (#402). The page also shows how many files are not yet sorted into a domain, which `GET /status`
  reports as `files_unclassified` (#401).
- The start screen of a new chat greets you by the time of day, with your first name when the
  identity provider sends one (`given_name`). A Holstein cow, the one from the logo, stands on the
  question field until your first question: click her, pick her up, or drop her. Hide her in your
  own browser on the start screen, or for everyone with `branding.mascot: false`.
- Agents can say what their index is about: `GET /v1/topics`, capability `topics`. The filesystem
  agent's taxonomy takes an optional `names` per language for it. The Confluence and Jira agents
  list only the spaces and projects you name in `topics.spaces` and `topics.projects`, because
  everyone who may search the source sees those names.
- Three search options that are off by default: a follow-up question rewritten into a standalone
  search query (`threads.followupRewrite.enabled`, #433), the neighboring chunks of a hit added to
  its text (`search.neighbors.window`, #435), and snippets far below the best rerank score left out
  before they reach the model (`rerank.maxScoreGap` and `rerank.minSnippetScore`, #449).
- A profile can set the number of slots of the inference server with `llama.parallel` (#464).
  run-all logs the slots and the context of one slot at every start, shows them in `--list`, and
  warns when one slot cannot hold fusion's prompt budget plus the answer.
- Measuring tools. `tools/eval_retrieval.py --set large` asks 148 questions about 316 generated
  look-alike documents in Dutch and English, with baselines for `apple-silicon-64gb` and
  `amd-unified-64gb` (#470). `tools/bench-inference.py` measures concurrent answers (`--parallel`),
  reuse of the system prompt (`--prefix-reuse`), and names the server variant (`--label`) (#464,
  #434, #468).
- CI starts every change that touches the data folder on a data folder the previous release wrote:
  the profile, configuration, index, and chat threads must stay (#471). The install guide lists
  what an update keeps and what it builds again.

### Changed

- The profile for AMD Ryzen AI Max computers (`amd-unified-64gb`) runs Qwen3.6-35B-A3B, the
  language model of the larger Macs, instead of Qwen3.5-4B, with two slots of 8192 tokens (#288,
  #464). On an HP ZBook Ultra G1a it writes almost as fast and starts a little later on a long
  prompt (8.8 against 7.4 seconds). Upgrading: the model is a download of 22 GB, which Polder
  offers after the update.
- The `apple-silicon-64gb` profile runs the inference server with two slots of 16384 tokens, so two
  long answers at the same time both finish (#464). Before, both failed when their shared context
  ran full. It costs about 320 MiB more memory.
- The example questions on the start screen come from the topics your sources really contain,
  worked out on your own computer without a language model, in the language of the web app. When
  Polder does not know what a source is about, it proposes nothing.
- llama.cpp is pinned to b13581 (was b11803). When the KV cache of the inference server runs full,
  llama-server now pauses the newest request and recomputes it later, instead of failing every
  running answer (#468).
- The documentation and the indexing page say plainly that the release bundle does not read scans
  (OCR in the bundle is planned in #472). A PDF whose pages are pictures is reported as "scanned
  document", not as an empty file, in the shared index and in a project (reason code `scanned`)
  (#355).
- The new page [Security and privacy](docs/security.md) says what the gateway logs, including the
  signed-in user name, where the logs are, and how long they are kept (#465).
- The install guide and the no-terminal guide show their Windows and macOS steps as normal text on
  GitHub and on the documentation site. The no-terminal guide says what you need before you begin,
  how to ask a first question, and how to remove Polder step by step (#283).

### Removed

- `tools/setup-llama.py` no longer downloads a prebuilt llama.cpp for Intel Macs, because llama.cpp
  stopped publishing one (ggml-org/llama.cpp PR #34402). An Intel Mac can still run Polder with a
  self-built `llama-server` (build it from tag b13581), set with `llama.dir` in a profile or found
  on `PATH`. Polder does not verify such a binary.

### Fixed

- On Windows, Polder starts again after an earlier "Run as administrator" start that did not end
  cleanly. It refused the `run.json` that start left behind ("is not owned by you") on every later
  start, because Windows gives such a file to the Administrators group. Polder now accepts it when
  you are a member of that group and the file's permissions let in nobody but you (#515).
- Word documents are indexed with all the text Word shows: headers, footers, footnotes, endnotes,
  comments, text boxes, content controls, custom XML, and tracked insertions, in reading order;
  tracked deletions stay out (#354, #463). Confluence `.docx` attachments are read the same way and
  keep tables in place. Upgrading: the next indexing run reads every `.docx` file again, and `.doc`
  files with it, and the Confluence agent extracts every page again.
- When the documents do not answer a question, the assistant says that "the sources contain no
  information" about it, in the language of the question, and is told not to use the internal word
  "snippets" (#493).
- A calculation question that may be about only some of the periods is no longer calculated over
  every document when the language model missed the limit: the answer asks to ask again (#460).
- `POST /api/ask` records a failed answer in the thread, as the chat stream does, and asking the
  same question again after a failure replaces the failed turn (#458).
- Projects: replacing a document no longer loses both versions when deleting the old one takes
  longer than the gateway waits (#456).
- Chat uploads to your inbox: a refused file no longer creates an empty inbox, a chosen project
  that has not loaded yet no longer sends the file to the inbox, and screen reader labels name the
  real target (#404).
- After you switch the installed LibreOffice on or off, the next indexing run reads the stored
  `.doc` and `.xls` files again, also those that could not be read before. A refusal in
  Administration is fully in the page language, and the error of an earlier step disappears once
  the search it belonged to succeeds (#356).
- The API gateway refuses to start when `fusion.language` (or `POLDER_FUSION_LANGUAGE`) names
  another language than the top-level `language`; before, one answer could mix two languages.
  Upgrading: remove `fusion.language`, or set both to the same value (#461).
- The free-space check before a model download counts every byte the download will write, and a
  download that does not fit stops before it starts (#405).
- A changed file whose indexing run ended between reading and sorting it is sorted again on the
  next run (#400).
- An answer that only says nothing was found no longer gets a coverage or cut-off note (#406).
  Starting an incognito chat while another start is still on its way says so (409
  `incognito_session_starting`) (#409).
- The setup wizard's last step no longer says "Indexing has started" above a finished index status
  (#283).

### Security

- A client can no longer take more than its half of the upload memory budget by dropping or
  changing the anonymous `polder_uid` cookie. Without sign-in the share belongs to the client
  address (all uploads from the computer itself count as one), and with sign-in to the account
  (#457).
- On Linux and macOS, the filesystem agent deletes incognito session files through a handle on the
  directory it checked, so swapping that directory for a link can no longer make a delete reach the
  link's target. Windows keeps the narrower checks (#410).
- The filesystem, Jira, and Confluence agents escape `<` and `>` in document text in their answer
  prompts, as fusion already does, so text that looks like chat-template markup stays plain text.
- The llama-server processes that Polder starts no longer pick up `LLAMA_ARG_*` variables from the
  shell. Set options with `extra_args` or `env:` in `tools/run-all.yaml`.
- Dependencies: `transformers` 5.25.0 (CVE-2026-145808) and `pypdf` 7.2.0.

## [0.1.0-rc.1] - 2026-12-21

### Added

- Agent contract v1 (#281). ADR 0025 proposes an `agent.yaml` manifest the gateway reads, one
  versioned HTTP API described in `docs/contracts/agent-api.openapi.yaml`, and a common `Document`
  with timestamps, author, source URL, and access list, mirrored in the SDK and the shared types.
  The Confluence, filesystem, and Jira agents serve it next to their current routes (`/v1/search`,
  `/v1/ask`, `/v1/media/{media_id}`, and for the filesystem agent also `/v1/status` and
  `/v1/admin/*`), with a `Document` on every hit, and `GET /healthz` reports the agent id, version,
  and contract. A shared contract test suite in `polder_sdk.agent_contract` checks an agent's app
  against `agent.yaml`.
- A fourth agent works end to end (#281): put its folder with an `agent.yaml` under `agents/` and
  add an `agents.<id>` block with `enabled: true` to `polder.yaml` (a block without it, such as one
  only an environment override creates, leaves the agent off). The gateway queries it, roles can
  grant it, and the web app shows its progress and sources under the manifest's `display_name`.
  `POLDER_AGENTS_<ID>_*` environment variables override its settings.
- `tools/run-all.py` reads the agent manifests (#281). An agent that is not built in starts without
  a `tools/run-all.yaml` entry, runs only through the one console script installed for it in the
  Python that runs it, and gets a reduced environment without the llama-server key. An agent whose
  folder or manifest the gateway would skip is not started, with the reason in the log,
  `polder status`, and `polder doctor`, which also names the other rules the manifest breaks. On
  Windows, an installation in a folder that OneDrive or another cloud-sync program manages is named
  as the cause when agents go missing. run-all sets `POLDER_ROOT` to its installation when it is
  unset and refuses to start when it names another one.
- Evaluation sets per agent (#282, #448; see `docs/operations/evaluation.md`): a synthetic corpus
  with judged questions for the filesystem, Jira, and Confluence agents, and
  `tools/eval_retrieval.py`, which measures Recall@5, Recall@10, MRR, and nDCG@10 per agent and per
  question kind against a baseline per profile. The citation check gains a release set and a
  multi-source coherence rate, and runs before every release. The fusion evaluation runner compares
  a run with an earlier report (`--baseline PATH`, exit code 1 when a category loses more than
  `--max-category-drop` items) and runs several `fusion` overlays against one seed (`--variants
  DIR`); see `services/fusion/EVAL.md`.
- Polder without a terminal (#283). The status icon has a "Collect diagnostics" item, and the
  `polder` command a `diagnostics` command (`.\Polder.cmd diagnostics` or
  `./Polder.command diagnostics` in a download): both make the redacted report for a bug report
  without uv. The report stays on the computer, and says `not_running`, not "unreachable", for an
  optional service that does not answer. The new guide `docs/no-terminal.md` shows how to install,
  start, stop, update, and report a problem by clicking.
- Diagrams in answers (#362; see [Diagrams in answers](docs/diagrams.md)). The filesystem agent
  keeps a closed `mermaid` block of a Markdown source in one chunk, up to
  `embeddings.chunk_diagram_max_chars` (6000 characters), so a question about a diagram finds the
  whole diagram. The chat draws a Mermaid block in an answer, with the code behind **Show code**,
  in the light or dark theme and the brand colors from Administration → Settings (colors a diagram
  sets itself win). The library ships with the web app, loads only when an answer holds a diagram,
  and its output is sanitized. Diagrams in a PDF or an image are still not read. Upgrading: the
  first index run after the update rebuilds every shard, embedding only the chunks that changed.
- Under "All sources", an answer that leaves out documents the search found ends with a note such
  as "This answer uses the 5 best-matching documents; more documents were found.", and an answer
  with a count, a total, or a maximum says that it rests on the sources shown and points to
  Calculate in a project (#418).
- The setup wizard asks for the answer language on its last step and proposes the browser's
  language. It saves the choice as the language of Administration > Settings and keeps a language
  saved there before (#431).
- `polder doctor` warns when other local accounts may change what Polder runs from its install
  folder (the folder itself, `agents/`, `tools/`, each agent folder and its `agent.yaml`, or the
  folders above them), because Polder trusts the agent manifests there like code. A path it cannot
  read is reported as not checked. The Windows install guides now extract to a folder of your own,
  `%LOCALAPPDATA%\Programs\Polder\polder-<release>`, instead of a folder on the system drive.

### Changed

- The gateway finds agents from their `agent.yaml` manifests and talks to every agent over the v1
  contract (#281). `agents.<id>.enabled: false` turns an agent off, and the default endpoint comes
  from the manifest's port. `media.allowedSources` drops disabled agents and agents without media,
  with a warning. Jira source titles read "KEY: summary", and links with an unknown scheme, or a
  bare server path, are left out.
- On Windows, starting Polder also shows its status icon, as on macOS (`Polder.cmd start
  --no-tray` skips it). After an update, the first start from the new folder says when the Start
  menu shortcut or "Start the tray with Windows" still starts the old folder, and the icon's menu
  item "Use this folder for the shortcut and autostart" points both at the new one. A newer release
  takes over from an older one that is still installed, never the other way round (#283).
- An answer over many sources no longer cuts every excerpt to a few lines: each source keeps at
  least `fusion.minTokenBudgetPerSource` tokens (200), and when the model's context cannot hold
  that for every source, the lowest-ranked ones are left out. The source list then shows only what
  the model read (#381). The fusion service now reads the active system profile, so an unknown or
  invalid `POLDER_PROFILE` stops it at startup as a configuration error.
- The system profiles for Macs with 32 GB or more, which run the model with a 16384-token context,
  raise `fusion.contextBudgetTokens` from 6000 to 12800 and the answer length limit
  `fusion.maxTokens` from 1024 to 1536 (#381, #447). A profile can set `profile.fusion.max_tokens`
  next to `context_budget_tokens`. A profile's value wins over `polder.yaml`, and
  `POLDER_FUSION_CONTEXT_BUDGET_TOKENS` and `POLDER_FUSION_MAX_TOKENS` still win over both. The
  fusion log says at startup when a profile replaces a different `polder.yaml` value.
- The gateway asks each agent for 10 hits per question instead of 5 (`agents.filesystem.topK`,
  `agents.confluence.topK`, `agents.jira.topK`). With 5, rerank kept every hit of a single agent,
  so the note that more documents were found never appeared (#418). Upgrading: an existing
  `polder.yaml` keeps its own value, and Polder does not migrate installed configuration files.
  Change `topK: 5` to `topK: 10` under `agents` by hand, or set
  `POLDER_AGENTS_FILESYSTEM_TOP_K=10`. The gateway logs a warning at start when no agent asks for
  more hits than `rerank.topKAfterRerank` keeps.
- Polder passes `--no-ui` to llama-server instead of the older alias `--no-webui`, in run-all, the
  systemd units, and the Windows scheduled tasks. The flag that turns the web UI back on in
  `extra_args` is `--ui` (#423).
- The filesystem agent's `config.example.yaml` lists `parsers.file_timeout_s`,
  `parsers.file_memory_limit_mb`, and `classifier.max_failed_classifications` with their defaults
  (#383). Setup still replaces an unedited copy from any earlier beta release.
- The `CFBundleVersion` of `Polder.app` tells betas and release candidates of one release apart and
  rises with every one (`0.1.0b4` gives `0.1.204`, `0.1.0rc1` gives `0.1.301`, `0.1.0` gives
  `0.1.900`). The version shown to users stays `0.1.0` (#394).

### Fixed

- Project calculations read more carefully (#319, #452). A document left out now comes with its
  reason, such as a price per 100 or more than one possible value. A unit or currency comes from a
  title only when the title captions the value's own table or line, so a neighboring section, a
  footnote, or a sentence about prices gives none. A price whose unit column holds a number such as
  `100` or `100 zakken` is a price per hundred and is left out with an unknown unit. A question
  that does not name the figure asks you to name it, and "over de vier periodes" in a project of
  four documents counts as all periods. While no answer language is saved, the answer follows the
  page language, with its numbers written that way (`0,214` in Dutch). A price per unit reads "2.40
  per kg" (Dutch "2,40 per kg"), not "2.40 kg", and is never averaged with a weight.
- Word documents are read in the order of the document: each table follows its own heading, so the
  unit scoping above applies to them and search results keep a table next to its heading.
  Upgrading: the next indexing run reads every `.docx` file again, and `.doc` files with it (#319).
- The setup wizard and its jobs show errors, step names, and the hardware recommendation and
  warnings in the page language, without the internal step id, including a failed model download,
  the computer test, the Start menu shortcut, and the notice that the hardware changed (#261,
  #391). A failed job's message disappears when you try again.
- run-all checks a model against its pin again when it restarts llama-server after a crash. A
  model that changed meanwhile is refused and the service stays down, with no backoff, and
  `/status` shows the refusal as the last error (#382). `polder start` no longer says "Polder is
  ready" in that case: it names the service and the reason and exits with code 1 (#388).
- Cancelling or deleting a project, stopping Polder, or stopping a running index pass no longer
  leaves a LibreOffice conversion running on Linux and macOS. Stopping Polder during an index pass
  or a spreadsheet calculation that the filesystem agent runs itself now stops them when the stop
  arrives: the pass is recorded as interrupted, files parsed but not yet classified are classified
  on the next pass, and no index rebuild starts (#396).
- `polder stop` during the classify phase of an index run no longer leaves the filesystem agent
  hanging until run-all kills it after the grace period: a second stop signal no longer deadlocks
  the server's stop hook (#454).
- On Windows, `Polder.cmd start` no longer rewrites the Start menu shortcut or the icon's Run value
  by itself (the icon's menu offers the change after an update), and the gateway no longer starts
  a hidden PowerShell, `whoami`, or `icacls`. Antivirus software flagged both (#453). The gateway
  starts only Polder's own Python (`python -m polder_sdk.winacl`), which reads your account, writes
  the admin token file and creates a new data folder private to you from the moment they exist,
  and checks owner and permissions, all through the Windows API. The data folder check now also
  warns (`SECURITY:`) when the folder belongs to another account. A gateway started without
  `POLDER_PYTHON` (such as `pnpm --filter @polder-ai/api dev`) keeps the admin token in memory and
  does not open the threads database in a new folder it cannot make private, unless you set
  `persistence.allowUnlimitedDataFolder: true`; see `docs/operations/settings.md`.
- Answers improve (#419, #420, #446, #447, #455). The default model no longer adds a "the sources
  only cover…" sentence to nearly every answer, and a previous answer in the chat is no longer a
  source. A question that links two kinds of document says what each contributes and cites both,
  and an answer that finds nothing no longer sums up unrelated documents. An answer that stops at
  `fusion.maxTokens` says so under the text, and fusion sends the finish reason to the gateway as
  `finishReason`. In a project, "list all documents with one sentence each" gets an answer.
- After an update that gives the recorded hardware profile another model, the setup wizard shows
  the **Models** step for it, and Polder restarts its services once the model is installed;
  deleting `state.json` is no longer needed (#422).
- Chat and uploads (#384, #385, #387, #389, #424). Replacing a project document never leaves the
  project with less than it had when an old version could not be deleted. Files of an incognito
  chat show their own label and no images. A disk error while staging an upload is refused like
  any failed write, with one log line without the path. The error block of a failed answer stays
  with its thread, comes back after a reload with a retry button, and no longer shows above a new
  chat. An upload to a Windows network share says the refusal is permanent.
- On Windows, the commands that `polder doctor`, `run-all`, and the launcher print start with
  `.\Polder.cmd` or `py -3`, so they run when pasted into PowerShell (#393). The "Older Office
  files" section and the sign-out hint in Administration use the configured product name (#390).
- The docs say how to use LibreOffice on Ubuntu 23.10 and later, where AppArmor stops `bwrap`
  until an administrator allows it with its own profile (#467).

### Security

- The doctor report of the status icon's "Run doctor" is redacted like the diagnostics report, and
  both reports, and run-all's last-error lines, also mask network servers and shares, servers in
  connection errors, document file names, other accounts' folders, and the organization in a
  business OneDrive folder. A log line that names a document file is left out. Each report starts
  with a reminder to read it before sharing, and is written to a new file, never through a link
  (#283).
- The gateway bounds the memory of uploads in flight with `projects.maxUploadMemoryMb` (default
  256), of which one user may hold at most half. An upload that does not fit is refused with 503
  `upload_busy` before it is read, one without a Content-Length with 411, and one that claims more
  than the size limit with 413. A body that does not arrive within `projects.uploadTimeoutMs`
  (default 120000) is cut off. The workspace override keeps `multer` at 2.5.0 or later (#386).
- The gateway no longer writes request content into its log: not the error reply of the fusion
  service, which can quote the question and the retrieved text, not a parse error that quotes a
  reply, and not the query parameters a database error carries (#397).

## [0.1.0-beta.4] - 2026-12-13

### Added

- On Windows, `Polder.cmd shortcut` adds Polder to your Start menu, so typing "Polder" in Windows
  search starts it (`--remove` deletes it). The setup wizard's last step offers it, ticked by
  default. No administrator rights are needed, and the shortcut shows an uploaded logo. `Polder.cmd
  doctor` warns when it points to a folder that was moved or replaced (#234).
- The macOS download holds a `Polder.app` next to `Polder.command`, so Spotlight and Apps
  (Launchpad before macOS 26) find Polder. It starts Polder in Terminal, is unsigned like the rest
  of the beta, and must stay in the Polder folder (#235).
- A status icon shows whether Polder is running, starting, stopped, or has a problem, and has a
  menu to open, start, stop, and index Polder, show the log, and run doctor. On Windows it is in the
  notification area (`Polder.cmd tray`); on macOS it is in the menu bar and starts with
  `polder start` (`--no-tray` skips it). It stays when you close the browser tab. Starting it at
  login is opt-in. Notifications are not built (#236).
- The chat box's "+" menu can add a file (#250, #251). A chip shows the progress or why it failed.
  A file with a taken name asks whether to replace or keep both.
    - **To a project:** "Add to project {name} (only you)".
    - **To a personal inbox:** people who are not administrators can add a file without choosing a
      project. It goes to a project only they can ask about, created on first use.
    - **To the shared documents:** administrators can add a file for everyone, after a one-time
      confirmation. The filesystem agent saves it in `Polder uploads` and starts an index run. Not
      offered for a documents folder on a network share on Windows.
- A file added to a normal chat now answers your questions and stays with the chat, also after a
  reload or restart. Before, a dropped PDF opened the tool picker and lost the typed question. See
  [Files in a chat](docs/chat-files.md) (#413).
- Incognito chat: the **Incognito chat** button in the chat header starts a conversation that is
  not saved. Its questions and files are deleted when you leave, close the tab, stay idle, or
  restart Polder. See [Incognito sessions](docs/incognito.md) (#252).
- **Calculate** in the chat's "+" menu computes the average, total, lowest, highest, or change of a
  value across every document of a project, in code, with a cited value per document (#319). This
  is a first version and every answer says so. An administrator can turn it off with
  `projects.calculation.enabled: false`. See [Projects](docs/projects.md#calculations).
- An installed LibreOffice can be switched on for `.doc` and `.xls` files in Administration >
  Settings > Older Office files (single-user installations) or with
  `python -m polder_sdk.libreoffice`. Polder checks the program before every conversion, falls back
  to the built-in readers when one fails, and never installs or downloads LibreOffice (#239).
- An administrator sets the largest file people can add to a project under Administration >
  Settings and in the setup wizard: 25 MB by default, at most 100. One value drives the gateway,
  the documents agent, and its parsers (#307).
- The documents agent parses every file in a separate process with a time limit and a memory cap
  (`parsers.file_timeout_s`, `parsers.file_memory_limit_mb`), so one broken file no longer stalls a
  run. A file that failed is parsed again only after it changes, or with
  `polder-filesystem-pipeline --retry-failed` (#244).
- The setup wizard shows the download size and disk space of every profile, stops before a download
  that does not fit, and offers smaller profiles than the recommended one (#279). Its last step
  offers an optional "Test this computer": a short run of the chosen profile's model that shows the
  time to the first answer words and the speed, and recommends keeping or changing the profile. It
  downloads nothing and never changes the profile by itself (#313, #377).
- New `apple-silicon-48gb` and `apple-silicon-64gb` profiles give Macs with 48 GB or more a larger
  language model, and `apple-silicon-32gb` now uses Qwen3.5-9B. A Mac keeps its recorded profile
  until you choose again. Measured on one 64 GB Mac. Upgrading: a Mac on `apple-silicon-32gb` needs
  the new model file. The setup wizard does not offer it by itself yet (#422); the
  [install guide](docs/install.md#update) gives the steps (#280).

### Changed

- Releases include the signed build provenance (a Sigstore bundle) as the asset
  `polder-<release>.intoto.jsonl`, so OpenSSF Scorecard can find it (#217).
- The setup wizard uses the configured product name in its sentences, in English and Dutch (#269).
- The inference servers start llama-server with `--reasoning off` instead of the deprecated
  `enable_thinking` setting, and with a 1 GiB prompt-cache cap (`--cache-ram 1024`), because
  llama.cpp's 8 GiB default let it grow by up to 5.6 GB for no speed gain (#280, #312). Upgrading:
  install the new systemd unit and run `systemctl daemon-reload`; on Windows, run
  `deploy\windows\install-as-task.ps1` again.
- The installation guide shows a faster way to extract the Windows bundle, with `tar`.

### Fixed

- A question about a project draws on every document, up to `projects.maxSources` (16), instead of
  five passages, and says when it used fewer. Many documents with figures no longer exceed the
  answer model's context and return an empty answer: `fusion.contextBudgetTokens` (default 6000)
  now budgets the whole prompt (#318).
- A file whose content is already in a project is no longer added a second time. A file with the
  name of a document but other content asks to replace or keep both; API clients get 409
  `project_document_name_conflict` unless they send `onNameConflict` (#314).
- A file indexed while the classifier server was down no longer stays in the fallback domain; the
  next run classifies it again without parsing it again (#260).
- The setup wizard shows job step names and refused-path reasons in the page language, accepts a
  pasted path in single quotes, and refuses a product name that contains `{{` or `}}` (#261, #268).
- Administration > Settings can put the product name and assistant name back to their defaults
  (#271).
- One error block with one "Try again" shows when the answer model cannot be reached (#272).
- The chat header stays on one row at 360 and 375 px wide, and a screen reader finds the product
  name in the narrow layout (#264, #274).
- The `cpu-16gb` recommendation no longer says the model runs on the processor on a Mac (#263).
- The bundles hold far fewer files, so the Windows ZIP extracts faster where security software scans
  every new file (#305).
- A damaged `tools/models.yaml` no longer crashes startup planning, and
  `deploy\windows\install-as-task.ps1` runs in Windows PowerShell 5.1.

### Security

- LibreOffice, when switched on, no longer fetches what a document links to. Polder starts it only
  behind an operating-system network block (`sandbox-exec` on macOS, `bwrap` on Linux). Where none
  is possible (Windows, Linux without bubblewrap), the built-in readers are used (#239).
- Questions and retrieved text no longer reach the agents' logs, including the inference server's
  error replies (#252).
- `polder start` refuses a llama-server whose model file does not match its SHA-256 pin in
  `tools/models.yaml` or has no pin (#311).
- The systemd unit and the Windows inference tasks start llama-server with `--no-slots`,
  `--no-webui`, and `--no-cors-credentials`. Upgrading: as under Changed (#311).

## [0.1.0-beta.3] - 2026-12-08

The third beta reads `.doc` and `.xls` files with built-in readers, shows how far indexing is, and
adds tools to choose, check, and measure system profiles. It also fixes several problems that
beta testers found in the setup wizard, the documents folder, and `Polder.command`.

### Added

- `.doc` (Word 97 and newer) and `.xls` (Excel 5.0 and newer) are read by built-in readers
  instead of LibreOffice, so a default install indexes them offline on every platform, and
  projects accept them as uploads (#237). The `.xls` reader is Polder's own, and `olefile` is the
  only new dependency. The readers give text and numbers only: no images, and for a `.doc` only
  the main body. Uploads never run LibreOffice, and the gateway refuses a `.doc` that is really a
  `.docx`. See the
  [filesystem agent README](agents/filesystem/README.md#older-word-and-excel-files),
  [Projects](docs/projects.md#add-documents), and
  [ADR 0019](docs/adr/0019-built-in-legacy-office-readers.md).
- Files that Polder cannot read in a legacy format get a new status, `unsupported` (#237):
  password-protected `.doc`, `.xls`, `.docx`, and `.xlsx`, Word 6.0/95 and older, Excel 4.0 and
  older, and RTF or HTML saved as `.doc` or `.xls`. They are stored with the parser version, so
  they are not tried again until the file or the parser changes, and a run logs one summary line
  (counts by reason, no file names) instead of one warning per file. When a file becomes
  `unsupported`, its earlier archived versions and image references are deleted, so no old text or
  images of it stay available.
- The setup wizard's indexing and finished steps, and a new **Administration > Indexing** page,
  show how far indexing is: the step, files done of the total, failed files, and whether the run
  finished, failed (with the reason), or was interrupted. Next to it they list the folders global
  search covers (#225). The gateway serves this to administrators only, as
  `GET /api/index/status`, from a new `index` block in the filesystem agent's `GET /status`. The
  agent records progress in its database, also for runs in a separate pipeline process; new
  setting `pipeline.progress_interval_s`. A run that fails while reading or sorting files is
  recorded as failed with the reason, and when the search index is rebuilt after the run (the
  default), the run counts as done only after that rebuild. See
  [Setup wizard](docs/operations/setup-wizard.md#watching-indexing).
- The setup wizard's folder step explains how to copy a folder's path on Windows, macOS and Linux
  (#226). A path pasted with surrounding quotes, as Windows "Copy as path" gives it, is now
  accepted in the folder and model-pack steps. There is no Browse button on purpose: see
  [Why there is no Browse button](docs/operations/setup-wizard.md#why-there-is-no-browse-button).
- `python -m polder_sdk.profile select --report hardware-report.json` selects a profile for the
  hardware in a saved report, so a maintainer can reproduce a tester's recommendation without the
  tester's computer. It probes nothing and reads and writes no `state.json` (#228). The "New system
  profile" issue form now asks for the report, and the hardware detection page explains how to save
  and check it.
- `tools/bench-inference.py` measures the running inference server at several RAG prompt sizes
  (prompt and generation speed, time to first token) from the server's own timings, on synthetic
  text. It prints a block to paste under `measured:` in a profile, so profile numbers come from
  one method (#229). See [Maintenance tools](docs/operations/maintenance.md#inference-benchmark).
- `tools/setup.py` and `polder doctor` warn when the language models of a profile do not fit in the
  memory of the computer, instead of leaving the user to find out from a slow or failed start. The
  check is an estimate, never blocks, and counts only GGUF models (#230).
  `python -m polder_sdk.profile fit <id>` runs it, also against a saved hardware report, and the
  profile tests require every profile to fit the smallest machine its own `match` rules select. See
  [System profiles](profiles/README.md#memory-the-models-must-fit).
- System profile `apple-silicon-16gb` for Apple Silicon Macs with 16 to 24 GB of unified memory
  (#231). It runs the language model and the embeddings on the GPU through Metal on purpose
  (`llama.backend: metal`, `llama.gpu_layers: 99`), with the same model and context as `cpu-16gb`.
  Automatic selection now recommends it for these Macs instead of `cpu-16gb`, and no longer warns
  about a profile that a computer misses only because it has more memory than that profile's
  `memory_gb.max`. An install that recorded `cpu-16gb` keeps it until you choose the new profile
  with `python3 tools/setup.py --profile apple-silicon-16gb`. Not yet measured on a 16 GB machine.

### Changed

- `parsers.extensions.doc.method` and `parsers.extensions.xls.method` default to `native` (the
  built-in readers), and `projects.allowedExtensions` and the agent's `projects.allowed_extensions`
  default to `pdf, docx, xlsx, txt, md, html, doc, xls` (#237). `libreoffice` is an opt-in that
  keeps the old pre-conversion and its image harvesting, and needs `parsers.libreoffice_path`; if
  that path is empty or not found, the agent logs one warning per process and uses the built-in
  reader. Other values are refused when the configuration loads. An administrator switch that
  detects LibreOffice is planned in #239.
- **Upgrade note.** The parser versions of `doc` and `xls` are now 6, so the next index run parses
  every existing `.doc` and `.xls` once more (#237). The agent's `config.yaml` that beta.1 or
  beta.2 created still says `method: "libreoffice"` for `doc` and `xls`, and updates keep that
  file, with `parsers.libreoffice_path: "soffice"`. When `soffice` is on the `PATH`, LibreOffice
  is still used and the images stay; otherwise the built-in reader runs and the agent logs one
  warning per process. That file sets no `max_bytes_mb` for
  `doc` and `xls`, and through LibreOffice a password-protected or very old file fails instead of
  getting the `unsupported` status. For the built-in readers, the `unsupported` status, and the
  20 MB cap of the new example, set `method: "native"` and `max_bytes_mb: 20` for both; files
  parsed from then on have no image markers. If you never changed that
  file, choosing the documents folder again in the setup wizard or under **Administration >
  Documents folder** does this for you: it replaces the file with the current example and the
  folder you chose (#308). Projects have
  two lists of file types: `projects.allowedExtensions` in `polder.yaml` and
  `projects.allowed_extensions` in the agent's `config.yaml`. A list that holds exactly what beta.1
  and beta.2 shipped, `pdf, docx, xlsx, txt, md, html` in that order, now gets the new default. A
  list you changed stays as you wrote it, and projects accept a type only when both lists have it.
  To keep `.doc` and `.xls` out with the old types, change the order of the list in `polder.yaml`.
- The chat input now looks like a chat app and is as wide as the answers. A "+" menu at the bottom
  left holds "Analyze a PDF", and the send button turns into Stop in the same place while an answer
  streams. The project choice moves under the box. Enter no longer sends while an input method is
  still composing a word, Enter during a streaming answer is ignored instead of replacing it, and
  the 16 px text stops iOS from zooming in (#246).
- The web app uses your configured names. The product name replaces the "Workspace" header and
  appears beside the mark when you set a name but no logo, and the assistant's name appears in the
  question field, on the welcome screen, and above each answer (#248). If you replaced the default
  logo files in place and use another product name, rename your files and update `branding.json`.
- A pull request now adds its changelog entry as a file under `changelog.d/` instead of editing
  `CHANGELOG.md`, so open pull requests no longer conflict there (#247). `tools/changelog.py`
  assembles the entries at release. See [CONTRIBUTING](CONTRIBUTING.md#changelog-entries).
- CI got cheaper and steadier. The temporary `TypeScript (Node.js 24)` job is gone, and TypeScript
  is tested on Node.js 26 only (#163); Node.js 24.15 and newer stay allowed by the `engines`
  fields. A pull request that changes only documentation no longer runs the Python and TypeScript
  jobs, and a new `CI result` job replaces the per-job checks in the branch ruleset (#221). On
  `main` and `release/**`, the failed jobs rerun once when the only problem is a job that never
  got a hosted runner (#216).

### Fixed

- `Polder.command` on macOS and Linux no longer waits for Return after every non-zero exit, so
  `./Polder.command status` (exit 3 while Polder is stopped) no longer hangs a script. It now
  waits only after a failed start by double-click or with only options such as `--no-browser`.
  `stop`, `status`, `index`, `logs`, `doctor`, and `start` typed in a terminal print their message
  and return their exit code at once, the rule `Polder.cmd` follows after a run (#214).
- The setup wizard's documents step no longer shows the raw
  `${POLDER_FILESYSTEM_ROOT:-../../examples/corpus}` placeholder as the current folder. It
  shows the folder itself: the sample documents, or the folder that `POLDER_FILESYSTEM_ROOT` sets
  (no longer labeled as the sample documents). run-all's `GET /status` expands only that one
  variable, and reports `from_env: true` when it picks the folder (#215).
- Changing the documents folder after setup now restarts the documents agent, so the next index
  run reads the new folder and documents from the previous folder drop out; indexing is refused
  until then. Administration links to the folder setting in single-user mode (#224).
- A file that was missing during one index run and is back unchanged is searchable again after
  the next index run. Before, switching the documents folder away and back, or moving a file out
  and back, left those files out of search permanently (#259).
- After a documents folder is removed from the filesystem agent's configuration, or its key is
  renamed by hand, the next index run takes the documents that no configured folder contains out
  of search. Before, they kept answering questions (#273).
- `pnpm test` in `apps/api` now stops at once on Node.js older than 24.9 with one line that names
  the version and points to `.node-version`. Before, most Jest suites failed with a confusing "Must
  use import to load ES Module" error that looked like a broken checkout (#223). The Node.js
  versions Polder itself runs on (`engines` in `package.json`) are unchanged.
- The web build no longer gives a precompressed `.br` or `.gz` file the next second's
  modification time when its original was modified in the last half millisecond of a second.
  The gateway took such a copy for stale and sent the uncompressed file. The same rounding made
  the gateway's precompression test fail now and then.
- After an update from beta.1 or beta.2, projects accept `.doc` and `.xls` uploads. First setup had
  copied the example configuration files with the old list of project file types written out, and
  updates keep those files, so the gateway and the documents agent kept refusing both types. That
  exact old list now counts as unchanged and gets the current default; an edited list is kept
  (#306).
- After an update from beta.1 or beta.2, the setup wizard and **Administration > Documents folder**
  can change the documents folder again. They compared the documents agent's `config.yaml` with
  the current example only, so the unchanged copy that first setup had made of the older example
  counted as edited by hand, and choosing a folder was refused. That older example, unchanged or
  with only a folder that setup chose, now counts as unchanged, and choosing a folder replaces the
  file with the current example and the new folder. A file with any other change is still left
  alone (#308).

### Security

- Releases are immutable from the next release on: once a release is published, GitHub no longer
  lets anyone replace its ZIPs or move its tag. See
  [CONTRIBUTING](CONTRIBUTING.md#releases-maintainers).
- The SDK's media store now rejects any media id that is not 64 lowercase hex characters, and
  checks that every path it builds stays inside the media folder. Until now only the agents'
  `/media` routes checked the id, so a future caller that skipped that check could have read or
  written outside the folder. No current route was exploitable (#220).

## [0.1.0-beta.2] - 2026-12-03

The second beta moves the bundle to Node.js 26 LTS, makes the web app smaller and gives its forms
one style, and tightens Keycloak sign-in. The database schema is unchanged since 0.1.0-beta.1
(migrations up to 000012), so an existing data folder opens as it is. The downloads are still
unsigned; signed Windows builds and a desktop app move to a later beta (see the
[roadmap](docs/roadmap.md)).

### Added

- The web build precompresses the web app (#188): it writes a Brotli and a gzip file next to each
  `.js`, `.css`, `.html`, `.json`, and `.svg` file of at least 1 KiB, and the gateway serves the
  one the browser accepts. The 25 compressible files shrink from 1,024,068 bytes to 266,699 bytes
  as Brotli (306,088 bytes as gzip, which browsers mostly pick on plain `http://127.0.0.1`). The
  gateway still compresses nothing at runtime, and the bundle build checks every copy against its
  original. See the [web app README](apps/web/README.md#precompressed-files).
- Web bundle budgets near the measured sizes: initial 420 kB warning / 500 kB error, plus
  per-script and per-route limits for the chat and admin chunks (#190). CI prints a table of the
  raw and brotli size of every web chunk (`tools/web-bundle-sizes.mjs`); the baseline is in
  `apps/web/README.md`.
- [ADR 0018](docs/adr/0018-web-ui-framework.md) records the decision to keep the web app on
  Angular, and the web app README has a guide for contributors who are new to Angular (#192).

### Changed

- Node.js 26 LTS is now the recommended and bundled Node.js (#162). The bundles run Node.js
  26.13.1 (0.1.0-beta.1 ran 24.22.3). `.node-version` and `@types/node` follow. `engines` is
  unchanged (`^22.22.3 || >=24.15`), so Node.js 22.22.3 or newer and 24.15 or newer still run
  Polder from source. Setup and `polder doctor` name the LTS from `.node-version`, run-all's hint
  uses its major, and setup's minimum check now matches `engines`. During the move CI also tested
  Node.js 24, and the TypeScript tests now run on macOS too (#163).
- The bundle build runs a pinned pnpm tarball from registry.npmjs.org, verified against npm's
  SHA-512 `dist.integrity`, instead of Corepack, because Node.js 25 and newer ship no Corepack
  (#161). Nothing changes for bundle users. From source, install pnpm with
  `npm install -g pnpm@<version>`; `corepack enable` stays an option on Node.js 22 and 24. Setup,
  `polder doctor`, and run-all print that command when neither pnpm nor Corepack is found. See
  [troubleshooting](docs/troubleshooting.md#neither-pnpm-nor-corepack-found).
- The gateway reads YAML with js-yaml 5 (#206). It keeps merge keys (`<<: *defaults`), which
  js-yaml 4 and the Python services also read, and a config file that holds only blank lines or
  comments still counts as empty. An unquoted timestamp such as `access.sessionsNotBefore:
  2026-10-01T06:00:00+02:00` now arrives as a string and gets the same offset check as a quoted
  one, instead of being refused. Every YAML file in the repository parses the same as before.
- Findings from the Windows test of the Node.js 26 bundle (#164). A local bundle build without
  `--release` is now named after the SDK version plus the short commit
  (`polder-0.1.0b1+4fee473-windows-x86_64.zip`), so it cannot be mistaken for a published release;
  release builds are unchanged. `tools/build-bundle.py` stops before the build, with the right
  command, when it does not run in the workspace environment. In a bundle, `doctor` and run-all
  say that the setup wizard installs a missing model instead of naming a developer command. The
  Windows `Polder.cmd` keeps its window open only after a failed start, so `Polder.cmd status`
  and `Polder.cmd doctor` no longer ask to press a key in a terminal.
- Buttons, text fields, selects, file pickers, and color inputs in the web app share one style
  instead of the browser's defaults: the "Answer from" project picker in the chat, the search
  field in the thread list, the settings page with the logo upload, the setup wizard, and the
  access administration now match the projects page in both themes. Primary buttons in the
  access administration now use the accent color. Nothing changes in what the controls do
  (#213).
- Dependencies, net change since 0.1.0-beta.1: jose 6 (#199), typeorm 1.1 (#178, which clears the
  `pnpm audit --prod` findings in `glob` and `minimatch`), marked 18.3 (#185), and NestJS 12.6.2
  and vitest 5.1.2 (#198) in the gateway and web app; eslint 10 (#180), typescript-eslint 8.74
  (#185), jsdom 31 (#186), and `@types/uuid` 11 (#181) in the development tooling; minor and patch
  releases of four Python dependencies, among them reportlab 5.1.2 and transformers 5.24.1 (#182,
  #201); and three GitHub Actions updates (#176).

### Removed

- `ngx-markdown`: the chat renders answers with a small in-repository `<markdown>` component that
  calls `marked` with the existing extensions and always passes the result through Angular's HTML
  sanitizer (#189). The chat chunk is about 5% smaller, `marked` no longer has global state, and the
  link gate now also runs when the sources of an answer shrink.
- The unused `zone.js` development dependency and the last `NgZone` use in the web app, which
  already runs zoneless (#191). Unit tests no longer load the zone.js polyfills.

### Security

- Keycloak sign-in pins the token signing algorithm and requires `exp` (#207). The gateway accepts
  ID and access tokens only when they are signed with an algorithm listed in the new
  `identity.keycloak.tokenAlgorithms` (default `[RS256]`, Keycloak's realm default; asymmetric
  algorithms only) and carry an expiry. Before, a token without `exp` that the realm signed never
  expired. Realms that sign with another algorithm, such as `ES256`, must set the key.
- Keycloak sign-in allows 30 seconds of clock skew between the gateway and the identity provider
  on token expiry and not-before times (`identity.keycloak.clockToleranceSeconds`, 0 to 300), so a
  slightly fast or slow clock no longer fails sign-ins (#209). The access-token fallback of the
  callback now also checks that the token was issued to Polder's client (`azp`, or `aud` when
  `azp` is absent).
- The config loader refuses a YAML file with more than 100 aliases and stops resolving `${NAME}`
  references past 100,000 values, so aliases that point at aliases cannot blow up memory (#209). A
  `__proto__` key in the config stays a plain key.
- Patched `cross-spawn`, `glob`, and `minimatch` in the development tooling (eslint, jest) to
  close five Dependabot alerts (#205). Nothing the gateway or the bundle runs was affected.

## [0.1.0-beta.1] - 2026-11-29

The first beta: a download per operating system, a setup wizard in the browser, the `polder`
command, private document projects, runtime settings, and a security pass over every service.
**Upgrading from 0.1.0-alpha.3:** run `polder index` (or the full pipeline) once, because the index
text changed (see Changed); the gateway database migrates itself (migrations 000010 to 000012);
running the API unit tests needs Node.js 24.9 or newer.

### Added

- Per-OS downloads and an install guide (#49). `tools/build-bundle.py` builds one ZIP for Windows
  x64 or macOS on Apple silicon (Linux best effort) with `Polder.cmd` or `Polder.command` at its
  root: CPython with every Polder package installed from `uv.lock` with hashes, Node.js 24 with the
  built gateway and web app, and llama.cpp. Every runtime download is pinned by SHA-256
  (`tools/bundle.yaml`, `tools/llama.yaml`) and checked before it is unpacked, and the build
  refuses local changes, models, data, secrets, and build-machine paths. A `bundle.json` marker
  makes `tools/run-all.py` use the bundled Python and Node.js, without uv or pnpm. A release
  workflow builds both bundles from a tag and creates a draft release. On macOS,
  `Polder.command` checks the quarantine mark and prints the `xattr` command instead of letting
  the system kill the bundled Python. See the [install guide](docs/install.md).
- Setup wizard in the browser (`/setup`, #48). A fresh single-user install goes from `polder start`
  to the first cited answer without a typed command: it detects the hardware and the profile,
  installs the models (a download only after you confirm the hosts it contacts, or an offline model
  pack it finds in the Polder folder, Downloads, or Desktop), sets the optional branding and the
  documents folder, starts the services, and starts indexing. It resumes after a reload or a
  restart. On a fresh install `polder start` starts only the gateway (setup mode) and opens the
  admin sign-in with `next=/setup`. Behind it, run-all's control channel runs allow-listed setup
  jobs (hardware detection, model download or pack import, pack search, documents folder, reload
  into the recorded profile) and records the profile only after every model is verified. The
  gateway's `/api/setup/*` routes are single-user admin only (404 under sign-in). A folder that is,
  contains, or lies inside Polder's installation or data directory is refused.
- The `polder` command (new package `packages/launcher`): `polder start` checks the ports (naming
  the program that holds a taken one), starts `tools/run-all.py` in the background, waits until the
  gateway and the services an answer needs (`start_waits: true` in `tools/run-all.yaml`) answer,
  and opens <http://127.0.0.1:3000>. Also `polder status`, `polder index`, `polder logs
  [--follow]`, `polder stop`, and `polder doctor`, which gives a plain-language fix for each
  problem. Double-click `Polder.command` (macOS) or `Polder.cmd` or `polder.ps1` (Windows) to start;
  they run offline. The run-all commands stay for developers.
  - Supervisor and stop protocol (ADR 0015, ADR 0016). run-all listens on a free loopback port and
    writes the port and a random token to an owner-only `run.json`; `GET /status`, `POST /stop`,
    and `POST /index` need the token and refuse non-loopback clients, foreign `Host` headers, and
    browser requests. A stop asks the services one by one, waits for the grace period (`shutdown:`
    block in `tools/run-all.yaml`), kills what still runs, and reports which services stopped
    cleanly. After a crash or `kill -9` of run-all on macOS and Linux, `polder stop` and
    `polder start` stop the services it left running. New run-all options: `--detached`,
    `--preflight`, `--no-control`, and `--parent-pid`.
- A per-user data directory. With `POLDER_DATA_DIR` set (a bundle sets it), setup, run-all, the
  agents, and the gateway keep everything they write in one folder: `config/`, `models/`,
  `index/<agent>/`, `db/`, and `logs/`. The default is `~/Library/Application Support/Polder` on
  macOS, `%LOCALAPPDATA%\Polder` on Windows, and `${XDG_DATA_HOME:-~/.local/share}/polder` on
  Linux. A Git checkout without the variable keeps every path as before. `paths.modelsDir` in
  `polder.yaml` puts the models on another disk. `tools/cleanup-models.py --apply` deletes only
  regular `.gguf` files, and without asking only in a folder marked by
  `tools/download-models.py`. See [What lives where](docs/what-lives-where.md).
- Hardware detection and automatic profiles (ADR 0010, profile contract v2). `python -m
  polder_sdk.hardware` prints a JSON report of the OS, CPU, memory, and GPUs (standard library
  only, every probe has a timeout). A profile's `match` gains `os`, `arch`, `gpu_vendor`,
  `backends`, `memory_gb`, `gpu_memory_gb_min`, and `unified_memory`, and `python -m
  polder_sdk.profile select` recommends the most specific matching profile, falling back to
  `cpu-16gb`. `tools/setup.py --profile auto` records the choice and a hardware fingerprint in
  `state.json`; after a hardware change Polder proposes a profile but never switches on its own.
  A profile's `inference` block sets the model and context size of the inference server, and
  `profiles/schema.json` describes a profile. New serving profiles: `amd-unified-64gb` and
  `apple-silicon-32gb` (not measured yet). See `docs/operations/hardware-detection.md`.
- Model downloads and offline packs (ADR 0008). `tools/download-models.py` fetches Hugging Face
  snapshots itself and contacts only an allow-list of hosts, checks every redirect hop, resumes an
  interrupted download only when the server confirms the same file, retries with backoff, and
  checks the SHA-256 of every file. Every `hf` entry in `tools/models.yaml` now pins its `revision`
  to a commit and lists `files:` with hashes; an entry without them is refused unless you pass
  `--allow-unpinned`. The `bge-m3` snapshot is limited to the files sentence-transformers loads.
  New flags: `--no-proxy` and `--progress json`. `tools/model-pack.py create` and `import` move a
  profile's models to an air-gapped machine, and `import` checks every file before it writes
  anything. Ctrl-C ends a download with one line and exit code 130. See
  [Model downloads and packs](docs/operations/model-downloads.md).
- Runtime settings, administration, and branding (ADR 0011, ADR 0012, #50). An admin changes the
  product name, the brand colors, the assistant's name and gender, and the language under
  Administration > Settings, without a restart. The gateway stores them as overrides in the new
  `app_settings` table (migration 000010) over the new `branding` and `assistant` sections of
  `polder.yaml` and `language`, and audits every change. New routes: the public `GET
  /api/branding` and the admin `GET`/`PUT /api/settings`; `settings.locked: true` makes them
  read-only. A language saved here now reaches fusion and takes precedence over `fusion.language`;
  reset it to keep fusion's own (#124).
  - Single-user admin. With sign-in off, the gateway creates an admin token (`data/admin-token`,
    owner-only, or `POLDER_ADMIN_TOKEN`) and never logs it. `python3 tools/admin-url.py` prints a
    one-time sign-in link (valid five minutes) that sets a 12-hour `polder_admin` cookie; in an
    installed Polder, start it again with the launcher. "Sign out of administration" ends every
    session. Settings and role routes need it (403 `admin_required`). Delete the file and restart
    to rotate the token. See [Settings and the admin token](docs/operations/settings.md).
  - Branding. A logo upload (PNG) produces the favicons and app icons and proposes brand colors that
    pass WCAG 2.2 AA. The gateway checks and stores one set in `<data>/branding/` and serves it with
    a strict Content-Security-Policy. A save with colors that fail the contrast check is refused
    (400 `invalid`, ratios in `fieldErrors`), and the page offers the nearest passing tone. The
    neutral colors take the accent's hue. The default light secondary color is now `#7a5810`, and
    the default product name is "Polder AI". The logo, name, and colors apply before the first
    paint.
- The assistant has a name, `Berta` by default (`assistant.name` and `assistant.gender` in
  `polder.yaml`, or `POLDER_ASSISTANT_NAME` and `POLDER_ASSISTANT_GENDER`). The gateway answers
  "what is your name?" and close variants itself, before retrieval, with `answerCode: 'identity'`;
  fusion's prompt introduces the assistant by name. The gateway and fusion refuse an invalid name
  (over 24 characters, or anything but letters, digits, spaces, and `. ' -`). The gender is never
  part of a prompt.
- Projects: private, named collections of your own documents to ask questions about (ADR 0017,
  [Projects](docs/projects.md)). Upload PDF, DOCX, XLSX, TXT, Markdown, and HTML files on the new
  `/projects` page, follow each document's status until it is searchable, and pick a project in
  the chat composer: the answer then draws only on that project's documents. A project is visible
  only to the user who created it (in anonymous single-user mode: this browser). Deleting a
  document or project removes its files, index entries, and excerpts from earlier answers.
  - Gateway: `/api/projects` routes with ownership, size, content, and per-user limit checks;
    `projectId` on `POST /api/ask` and `POST /api/chat/stream` (not combinable with `sources`);
    `projects` in the capabilities response and in `polder.yaml`; migration 000012 adds the
    `projects` and `project_documents` tables.
  - Filesystem agent: each project has its own folder, database, and index under `projects.dir`,
    which the shared index never scans. A background job (`polder-filesystem-project-ingest`)
    parses and indexes uploads without classification, with a time limit and a retry limit.
  - run-all creates a random per-run projects token (`POLDER_FILESYSTEM_PROJECTS_TOKEN`,
    environment only, never logged) for the agent and the gateway. Without it, `/projects` answers
    503.
- Tools for testers. `uv run python tools/diagnostics.py` prints a redacted JSON report to paste
  into an issue (versions, hardware, profile, models on disk, service health, last log lines); it
  masks the home folder, user name, tokens, and account SIDs, withholds log lines that may hold
  document text, and sends nothing. A "Beta test report" issue form asks for it. The classifier
  eval (`agents/filesystem/eval/classifier_eval.py`) and `tools/eval_citations.py` measure
  classifier backends and how often answers are cited. See
  `docs/operations/reporting-a-problem.md` and the fusion `EVAL.md`.
- ADRs 0006 to 0017, a [known issues](docs/known-issues.md) page, an updated
  [roadmap](docs/roadmap.md), and `THIRD-PARTY-LICENSES.md`, which
  `tools/third_party_licenses.py` generates from every Python and Node runtime dependency.
- The example `exclude_patterns` of the filesystem agent also skip credential file names in German,
  French, and Spanish. Add the words for your language.

### Changed

- The gateway serves the web app: open <http://127.0.0.1:3000>, one address for the app and its
  API, instead of the `ng serve` server on :4200. It serves the build from `api.webRoot` (default
  `apps/web/dist/web/browser`, or `POLDER_API_WEB_ROOT`) with a strict Content-Security-Policy
  (`script-src 'self'`), `nosniff`, `no-referrer`, and `X-Frame-Options: DENY`. `tools/run-all.py`
  builds the web app when it is missing or stale; `--dev` starts the development server, and
  `--skip-build` skips the build. `api.corsOrigins` is now empty by default and counts only while
  the gateway does not serve the web app; `--dev` sets it.
- The filesystem agent classifies through the inference server that already runs
  (`classifier.backend: openai`, an OpenAI-compatible `/v1/chat/completions` endpoint on loopback
  unless `classifier.openai_allow_remote`), so a fresh install needs no Ollama (#51). The serving
  profiles drop their `ollama:` block; the `ollama` service in `run-all.yaml` is optional. An
  existing `config.yaml` keeps Ollama until you set `classifier.backend: openai`, which
  reclassifies every document once.
- Text that agents write into the index is in English, so the index format no longer assumes one
  language: image markers read `[image: name — OCR excerpt]`, the filesystem agent writes `[page
  N]` and `[title]`, and JSON and XML labels are English. **The next `polder index` run
  re-processes the affected documents once;** run the full pipeline, not only the index rebuild, so
  image links are kept. The Tesseract languages of the Confluence agent (`ocr.languages`) and the
  Jira agent (`media.ocr_languages`) are configurable and default to `["eng"]` (they were fixed at
  English plus Dutch); changing them re-runs OCR on all images once. For Dutch documents, set
  `["eng", "nld"]`.
- Document tools are generic. `GET /tools` describes each tool's result fields (a key, a label, and
  a kind), and the web app renders from it, so a tool needs no web or gateway change. The new
  default tool `pdf-info` reads a PDF's page count, title, author, dates, text layer, and word
  count, offline and without a model. `documentTools.enabledTools` chooses the tools and their
  order (default `["pdf-info"]`); `pdf-origin`, an example for trade documents, is off by default.
  In `@polder-ai/shared-types`, `DocumentToolResult` is one generic type and `PdfOriginPayload`
  and `PdfOriginResult` are removed.
- A fresh install no longer creates database tables that no code uses. Migration 000011 drops them
  from existing databases, and the API logs a warning with the table names and row counts if a
  dropped table still held rows.
- Dependencies, net change since 0.1.0-alpha.3. Gateway: NestJS 11 to 12 (`@nestjs/config` 4 to
  12), nestjs-pino 4 to 5, pino 9 to 10, pino-pretty 11 to 13, pino-roll 2 to 4, uuid 11 to 14, and
  Jest 29 to 30. Web app: Angular 22.1 to 22.3 (fixes three denial-of-service advisories in
  `@angular/router`) and vitest 4 to 5.1. Python: pypdf 6 to 7, FastAPI 0.162 to 0.165,
  faiss-cpu 1.15 to 1.16, transformers 5.22 to 5.24, and sentence-transformers 6.2 to 6.3. The
  `pdf-fallback-agpl` extra pins `pymupdf>=1.24,<2`, because PyMuPDF 2.x pulled two packages with no
  declared license (`pymupdf-layout`, `pymupdf4llm`). The docs now say that OCR of scanned PDFs in
  the file-share agent needs this AGPL extra. **New requirements:** the API unit tests need Node.js
  24.9 or newer, and running from source needs Node.js `^22.22.3 || >=24.15` (`engines`, as
  Angular requires). The dependency review on pull requests uses an explicit `allow-licenses` list.
- Examples and evaluation data use fictional names: the fusion evaluation set's `legislation`
  source kind is now `policy`, and `access.roleGroupPrefixes` in `polder.example.yaml` lists only
  `Polder_`. The docs say `minRerankScore: -5.0` is not tuned for any domain and should be
  re-measured on your own corpus.

### Removed

- The automatic conversion of `.pkl` index metadata to JSON, in `polder_sdk.metadata` and the
  Confluence agent. Polder never writes `.pkl` files, and such a file is now ignored.
- The automatic renaming of an old `bge-m3-confluence.index` file in the Confluence index rebuild.
- The code in the filesystem agent that added its own folder to Python's import path.

### Fixed

- Indexing and search work again when the data folder path has characters outside the Windows code
  page (for example a user profile named Jörg): FAISS index files are opened through Python (#77).
- run-all no longer starts Ollama when no configured component uses it, and starts it with
  `OLLAMA_NO_CLOUD=1`. Before, every start launched Ollama, which on macOS opened a connection to
  ollama.com within half a second. Ollama now starts only for `classifier.backend: ollama` or for
  vision OCR. Naming `ollama` in `--only` still starts it. An Ollama you run yourself is not
  touched (#130).
- run-all starts the llama.cpp build the profile's `llama.backend` asks for, instead of whatever
  `active.json` names, and checks that record (one folder name, a path inside the install
  directory, the `llama-server` binary) before it starts anything. It warns for an unpinned build
  and whenever it falls back (#78, #69).
- The CPU check of a profile (`match.cpu_contains`) uses the processor brand name on Windows too, so
  run-all no longer warns on every start that a Ryzen AI Max machine does not contain "Ryzen AI
  Max" (#60).
- `POST /api/ask` answers HTTP 503 `fusion_unavailable` ("Polder is still starting, or the answer
  model is not running. Try again in a moment.") instead of HTTP 500 while fusion refuses the
  connection or is not ready (#99).
- The chat no longer shows "Source gateway was skipped" when nothing was found (#129).
- The gateway's CORS policy allows `PUT`, so the web app on its own port (development, the
  quickstart) can save a role edit.
- The gateway logs the web app's successful 10-second `GET /healthz` poll at debug level, so
  `polder logs` shows the other services. The request log also censors `X-User-Id` and
  `Proxy-Authorization`, and a mismatched `X-User-Id` is no longer printed.
- On macOS, the agents' servers and index rebuilds use a proxy set in the environment
  (`HTTPS_PROXY`, `HTTP_PROXY`, `ALL_PROXY`, `NO_PROXY`) for a remote model server, as on Linux and
  Windows; they still ignore the proxy in the macOS network settings. run-all merges `NO_PROXY`
  from `.env` with its loopback entries instead of ignoring it, and importing the agents' command
  modules no longer changes the environment (#103).
- A `polder.yaml` with only the key you meant to change is no longer suggested: it replaces
  `polder.example.yaml` as a whole, and without `identity.allowAnonymousIdentity` the gateway
  refuses to start. The docs now say to start from a copy of the example (#38).
- Ingesting a large Jira backup is much faster: status changes and links are grouped once instead
  of scanned for every issue, and the control bytes in `entities.xml` are no longer counted one by
  one (about 18 seconds per GiB) (#115, #116). A backup that fails to parse no longer leaves
  `entities.xml` open (on Windows it stayed locked until the process exited).
- document-tools: the country lookup for text without an exact country name is about five to six
  times faster, with the same results (#117).

### Security

- Web pages and other hosts (#53). The gateway refuses any request whose `Host` is not its own
  address and any write from a foreign `Origin` (403 `untrusted_request`), so DNS rebinding cannot
  reach answers, media, or searches; the admin and settings routes also refuse a write whose body
  is not JSON (415). The agents and the fusion, rerank, and document-tools services answer only
  loopback `Host` names. run-all starts every llama-server with a random per-run API key (in the
  environment and the owner-only run file, never logged) plus `--no-slots`, `--no-webui`, and
  `--no-cors-credentials`; without the key it answers only `/health`. Internal HTTP clients ignore
  proxy settings for loopback servers, and run-all adds the loopback addresses to `NO_PROXY`, so
  document text never goes to a system proxy.
- Rendering and uploads (#53). Chat answers render model-written HTML as text, keep links only to
  this origin or one of the answer's sources, and show only images from the gateway's media route.
  Media is served with a sandboxing Content-Security-Policy, `nosniff`, and
  `Cross-Origin-Resource-Policy`, and SVG images as attachments. `POST /api/documents/extract`
  accepts one file and two small fields, and error responses and logs no longer repeat upstream
  messages.
- Untrusted files (#53). The filesystem agent skips a .docx or .xlsx file as oversized instead of
  decompressing it when its zip holds more than 10,000 members or would inflate past the limits
  (64 MB per markup part, 128 MB together, 20 times the size limit or 512 MB for the package), and
  no longer follows a Windows junction unless `follow_symlinks` is on. Document tools read at most
  `maxPages` pages (default 200), skip an OCR render over `maxRenderPixels`, and mark a job failed
  after `jobTimeoutSeconds` (default 300). The filesystem classifier no longer writes model output,
  which can quote documents, to logs above debug level, error messages, or the evaluation report
  without `--show-model-text`.
- Document tools: every route except `GET /healthz` needs a random bearer token that run-all
  creates per run and hands only to the service and the gateway (`POLDER_DOCUMENT_TOOLS_TOKEN`,
  environment only, never logged). A gateway started by hand, or a service and gateway split over
  two runs with `--only`, needs the same token as the service. The token keeps out other accounts
  and web pages, not programs that run as the same user. The gateway sends it only to a loopback
  address, follows no redirect, and reports a refusal as 502 `document_service_error` (#120).
- Data on disk. Folders Polder creates in its data directory are private to the current user (on
  Windows an owner-only access list that drops the SYSTEM, Administrators, and OWNER RIGHTS entries
  Python 3.12.4 and later add; `icacls` is started by its absolute path). The gateway creates its
  data folder owner-only, warns at start-up when other users can read it, and writes the admin
  token through a private staging folder; when it cannot verify the owner and access list, it
  keeps the token in memory. `polder doctor` reports any other account with the `icacls` command
  that removes it.
- run-all refuses to start the reverse proxy without Keycloak sign-in, and the gateway refuses
  anonymous identity when `api.publicUrl` is set or `POLDER_MODE=prod`. The filesystem agent
  refuses a bind address that is not loopback, like the Confluence and Jira agents.
- The gateway's `multer` is 2.5.0 (was 2.4.0; GHSA-q7qp-rjg7-q26m) and `zod` is 4.6.7 (was 4.4.3;
  GHSA-mrhx-c7xc-m3w5), both pinned through `overrides` in `pnpm-workspace.yaml`.
  `pnpm audit --prod` still reports two moderate advisories in `glob` and `minimatch` through
  `typeorm`; their fix is a major upgrade.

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

[Unreleased]: https://github.com/polder-ai/polder/compare/v0.1.1...main
[0.1.1]: https://github.com/polder-ai/polder/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/polder-ai/polder/compare/v0.1.0-rc.1...v0.1.0
[0.1.0-rc.1]: https://github.com/polder-ai/polder/compare/v0.1.0-beta.4...v0.1.0-rc.1
[0.1.0-beta.4]: https://github.com/polder-ai/polder/compare/v0.1.0-beta.3...v0.1.0-beta.4
[0.1.0-beta.3]: https://github.com/polder-ai/polder/compare/v0.1.0-beta.2...v0.1.0-beta.3
[0.1.0-beta.2]: https://github.com/polder-ai/polder/compare/v0.1.0-beta.1...v0.1.0-beta.2
[0.1.0-beta.1]: https://github.com/polder-ai/polder/compare/v0.1.0-alpha.3...v0.1.0-beta.1
[0.1.0-alpha.3]: https://github.com/polder-ai/polder/compare/v0.1.0-alpha.2...v0.1.0-alpha.3
[0.1.0-alpha.2]: https://github.com/polder-ai/polder/compare/v0.1.0-alpha.1...v0.1.0-alpha.2
[0.1.0-alpha.1]: https://github.com/polder-ai/polder/releases/tag/v0.1.0-alpha.1
