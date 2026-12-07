# Filesystem agent

`polder-agent-filesystem` indexes documents on local disks and network shares for retrieval. It
runs fully offline, keeps one FAISS vector shard per domain, and serves search and ask requests
over HTTP on loopback (`127.0.0.1:7777` by default).

## What it indexes

- **Office and PDF:** `.pdf` (pypdf), `.docx` (python-docx), `.xlsx` (openpyxl), and legacy
  `.doc`/`.xls` through a LibreOffice headless pre-conversion.
- **Structured and web files:** `.json`, `.xml`, `.xsl`, `.xslt`, `.html`, `.htm`, flattened
  structure-aware instead of indexed as raw markup.
- **Images:** embedded raster images are harvested into a content-addressed media store and
  OCR'd with Tesseract (optionally with a second pass by a local vision model). A marker at the
  image position, `[image: name — OCR excerpt]`, puts the OCR text in place in the document
  text; PDF text is split into `[page N]` blocks.
- **Metadata:** modification and creation dates, the root-relative path, and a link back to the
  file (`file://`, UNC, or drive path).

Each file goes through: scan (size/mtime fast path, SHA-256 only on change) → parse → secret
redaction → domain classification (a keyword pre-pass first, then a local LLM, by default the
inference server that answers questions, with an input-hash cache) → per-domain shard rebuild in a
subprocess. Version numbers per parser, for classification, and for embedding decide what is
reprocessed after an upgrade.

## Install

From the repository root:

```bash
uv sync --all-packages
```

Optional extras of `polder-agent-filesystem`:

| Extra | Adds |
|---|---|
| `local-embeddings` | In-process embeddings (sentence-transformers, torch) instead of the shared embedding server |
| `ocr` | `pytesseract`; also install the Tesseract binary and the language data you need |
| `classifier` | The Ollama client for LLM domain classification; needed only for `classifier.backend: ollama` |
| `pdf-fallback-agpl` | PyMuPDF (`>=1.24,<2`) as a fallback PDF extractor; also required for PDF image harvesting and OCR of scanned PDFs |

> [!WARNING]
> PyMuPDF is licensed under the **AGPL-3.0**. Installing the `pdf-fallback-agpl` extra makes the
> combined work subject to the AGPL. It is never installed by default; only enable it if that
> license works for your deployment. Without it, `pypdf` still extracts the text layer, but scanned
> PDFs (no text layer) are not OCR'd and images inside PDFs are not harvested, even with the `ocr`
> extra and Tesseract installed. OCR of images in Office files and of standalone images does not
> need it.

Runtime services, all local: an OpenAI-compatible inference server, which serves `/ask` and, by
default, the classifier (`classifier.backend: openai`); and either the shared embedding server or
the `local-embeddings` extra. [Ollama](https://ollama.com) is optional. You need it for
`classifier.backend: ollama`, which the profiles without an inference server (`apple-silicon-36gb`,
`strix-halo-128gb`) set, and for vision OCR; `tools/setup.py --with-ollama` pulls its models. Fetch models explicitly; at runtime the
agent sets `HF_HUB_OFFLINE=1`.

## Configure

```bash
cp agents/filesystem/config.example.yaml agents/filesystem/config.yaml
cp agents/filesystem/domains.example.yaml agents/filesystem/domains.yaml
export POLDER_FILESYSTEM_API_KEY="$(openssl rand -hex 32)"
```

Then edit `config.yaml`: point `sources.roots` at your folders, set `domains.known_file` to
`domains.yaml`, and adapt the taxonomy in `domains.yaml`. Both copies are gitignored.

Every command loads its configuration in this order (the first match wins):

1. `--config <file>`
2. the `POLDER_FILESYSTEM_CONFIG` environment variable
3. `agents/filesystem/config.yaml`
4. `agents/filesystem/config.example.yaml`, with a warning

Key settings:

| Setting | Meaning |
|---|---|
| `language` | `en` or `nl`: language of the status page, the classifier prompt, and the synthesized answers |
| `sources.roots` | Folders to index; `key` is stored in the database, so never rename it |
| `sources.exclude_patterns` | File and folder names to skip everywhere (lock files, credential stores) |
| `domains.known_file` | Taxonomy file: one shard per domain, keywords for classification and routing |
| `parsers.*` | Per-extension toggles and limits, OCR, redaction, LibreOffice path |
| `classifier.*` | Backend (`openai` in the example configuration, `ollama` in code when the key is absent), inference server URL or Ollama host and model, confidence threshold, structured output |
| `embeddings.*` | Model, chunking, shard directory, optional shared embedding server |
| `schedule.*` | Optional cron for nightly runs (off in the example) |
| `pipeline.progress_interval_s` | How often, in seconds, a run writes its file counters to the database for `GET /status` (default 2; a new phase is always written at once) |
| `server.*` | Host (loopback only; anything else is refused), port, and the API key for the operator endpoints |
| `projects.*` | Private document collections that users upload through the web app; see [Projects](#projects) |

Secrets are `${ENV_VAR}` references; an unset variable stops the process at startup. Relative
paths resolve against the configuration file's directory, so all commands find the same database
and shards from any working directory. A system profile (`POLDER_PROFILE`) can override existing
keys under the component name `filesystem`.

**Upgrading from the Ollama default.** A `config.yaml` without a `classifier.backend` key, or with
`backend: "ollama"`, keeps using Ollama. To switch, set `classifier.backend: openai`. Every
document is then classified once more, because the cache key includes the model. Compare the two
on your own files first with the [classifier eval](eval/README.md).

## Run

```bash
uv run polder-filesystem-pipeline              # scan + parse + classify + rebuild shards
uv run polder-filesystem-pipeline --dry-run    # partition report only; writes nothing
uv run polder-filesystem-server                # HTTP server on server.host:server.port
uv run polder-filesystem-rebuild-index         # rebuild dirty shards (normally run for you)
uv run polder-filesystem-rebuild-index --force-full   # after an EMBEDDING_VERSION bump
uv run polder-filesystem-pipeline --rollback --extension pdf   # restore the previous generation
uv run polder-filesystem-project-ingest --project <project id>  # parse and index one project's queued documents
```

`--dry-run` opens the database read-only and records no run. `polder-filesystem-purge-full-text`
removes the stored text of deleted files and archived generations (dry run by default, `--yes`
to apply), for example before backing up the database.

## Endpoints

| Endpoint | Purpose |
|---|---|
| `GET /` | HTML status page (shards, files per domain) |
| `POST /search` | Ranked hits: `{"query": "...", "top_k": 5, "domains": [...]}` |
| `POST /ask` | Hits plus an answer synthesized by the local inference server, with `[n]` citations |
| `GET /media/{media_id}` | Bytes of one harvested image (`?w=` for a thumbnail); immutable and cacheable |
| `GET /healthz` | Liveness and shard inventory |
| `GET /status` | Last pipeline run, counters, potential new domains, and an `index` block: the indexed roots and the current or last run's state, phase, and file counters (see below) |
| `POST /api/run` | Start a pipeline run (requires the `X-API-Key` header) |
| `POST /api/rebuild-index` | Rebuild dirty shards in a subprocess (requires the `X-API-Key` header) |
| `/projects/...` | Store, list, delete, and search the documents of one project; for the API gateway only (bearer token; see [Projects](#projects)) |

### Index status

`GET /status` includes `index`, which the API gateway serves to administrators as
`GET /api/index/status` (issue #225):

```json
"index": {
  "roots": [{"key": "docs", "path": "/srv/docs"}],
  "run": {"id": 42, "state": "running", "phase": "parse", "files_done": 120, "files_total": 800,
          "files_failed": 3, "started_at": "2026-12-07T09:00:00+00:00", "ended_at": null, "error": null}
}
```

- `roots`: the enabled roots, in configuration order, with their resolved paths.
- `run`: the current run, else the last one; `null` before the first run. `state` is `running`,
  `finished`, `failed`, or `interrupted`; `phase` (`scan`, `parse`, `classify`, `embed`) and the
  file counters are set only while it runs, and `embed` has no counters.
- The run is tracked in the `pipeline_runs` table, so it works whether the run started through
  `POST /api/run`, the schedule, or a separate `polder-filesystem-pipeline` process. When the
  index is rebuilt after the run (`research.auto_rebuild_index_after_pipeline`, on by default, and
  no `--no-rebuild`), the run is `finished` only after that rebuild
  (`polder-filesystem-rebuild-index --run-id` records it), and a failed shard makes it `failed`;
  otherwise it is `finished` when the pipeline ends. A run whose process is gone without an
  outcome is `interrupted`.
- A rebuild started on its own (`POST /api/rebuild-index`, `--rebuild-only`) is not tracked.

The agent manifest is [`agent.yaml`](agent.yaml). These endpoints move under `/v1/` when the
agent contract in `docs/architecture/overview.md` is finalized.

## Projects

Projects are private collections of documents that signed-in users, or the single user of this
browser, upload through the web app. See [Projects](../../docs/projects.md) for the user's view and
[ADR 0017](../../docs/adr/0017-projects.md) for the design. This agent stores, parses, indexes,
and searches the files. The API gateway owns the names and owners; the agent knows only ids.

Each project gets a folder of its own under `projects.dir`, with its own database, one index
shard, its stored files, and its images. Uploads are never classified, no language model runs
while they are indexed, and a question without a project never searches them. The pipeline
scan always skips `projects.dir`, also when a source root contains it.

```yaml
projects:
  enabled: true
  dir: "data/projects"
  max_file_size_mb: 25
  allowed_extensions: ["pdf", "docx", "xlsx", "txt", "md", "html"]
  max_concurrent_jobs: 1
  job_timeout_s: 600
  max_attempts: 3
  shard_cache_size: 8
```

| Key | Meaning |
|---|---|
| `enabled` | `false` turns every `/projects` route off: they answer 503 |
| `dir` | Where the project folders live. Relative paths resolve like the other data paths: `agents/filesystem/data/projects` in a checkout, `<data>/index/filesystem/projects` with `POLDER_DATA_DIR` set. It must not be the media directory, the index directory, or a parent of either. |
| `max_file_size_mb` | Largest upload in megabytes (at least 1), checked while the file streams in. Keep it in line with `projects.maxFileSizeMb` in `polder.yaml`. |
| `allowed_extensions` | A non-empty subset of `pdf`, `docx`, `xlsx`, `txt`, `md`, `html`. Keep it in line with `projects.allowedExtensions` in `polder.yaml`. |
| `max_concurrent_jobs` | Ingest processes at the same time (at least 1). They compete for CPU with pipeline runs. |
| `job_timeout_s` | Time limit per pending document of an ingest job, in seconds (default 600). A job over its limit is killed and counts as a failed attempt. |
| `max_attempts` | Failed ingest attempts before a document ends as failed (default 3). |
| `shard_cache_size` | Project indexes the agent keeps loaded, least recently used out first (default 8). |

**Token.** The `/projects` routes need `Authorization: Bearer <token>`, and the token comes from
the `POLDER_FILESYSTEM_PROJECTS_TOKEN` environment variable. `tools/run-all.py` creates one per
run and gives it to this agent and to the API gateway only; see
[The projects token](../../docs/operations/run-all.md#the-projects-token). Without a valid token
the agent still starts, logs one warning, and answers every `/projects` route with 503
(`projects_unavailable`). If you start the agent by hand, set the same value in the gateway's shell.

**Indexing jobs.** Every upload queues a job that runs `polder-filesystem-project-ingest` as a
subprocess, as the index rebuild does. The job parses each queued document, then adds it to the
project's shard. A document moves through `queued`, `parsing`, and `indexing` to `ready`, or ends
`failed` with a reason code. The agent queues documents that a crash left half-done again when it
starts. Scanned PDFs need OCR: Tesseract, the `ocr` extra, and the `pdf-fallback-agpl` extra
(see [Install](#install)); without them such a document fails with `no_text`.

You can run one job by hand, for example to see its log output. Do it only while the server runs
no job for that project, and give it the same configuration as the server (`--config`, or
`POLDER_FILESYSTEM_CONFIG`, and `POLDER_DATA_DIR` if you use a data directory):

```bash
uv run polder-filesystem-project-ingest --project 0b6f3f5e-1c2d-4e5f-8a9b-0c1d2e3f4a5b
```

The id is a lowercase UUID, the name of the project's folder. The command exits with 0 even when
documents failed, because each document's status says why. It exits with 2 for an invalid id and
with 1 for an unexpected error.

## Limitations

- Secret redaction catches machine-shaped secrets (PEM blocks, JWTs, connection strings, labeled
  key/value pairs). A password written in prose far from its label is not caught: exclude such
  files with `sources.exclude_patterns`.
- File permissions are not read yet: every indexed document is visible to every caller of the
  agent. Index only what all intended users may see, and keep the agent behind the gateway.
- Classification quality depends on the taxonomy: keywords that occur inside unrelated words
  cause false keyword matches, and new domains only appear as suggestions in
  `logs/potential-domains.csv` until you add them.
- Browsers block `file://` links from `https` pages; the hits therefore also carry a plain path
  to copy.
- Legacy `.doc`/`.xls` need LibreOffice, and OCR needs Tesseract; without them those files are
  skipped with a warning. OCR of scanned PDFs also needs the AGPL-licensed `pdf-fallback-agpl`
  extra (see above).

## Tests

```bash
uv run pytest agents/filesystem/tests
```

The tests run offline: in-memory SQLite, temporary directories with generated documents, and a
mocked LLM backend.
