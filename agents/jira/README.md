# Jira agent

A Polder data-source agent for Jira Server. It ingests Jira **system XML backups**, splits
them into one vector shard per project (a "mini-RAG" per project), and answers questions
with issue-key citations that deep-link back to Jira. Everything runs locally and offline:
the pipeline makes no network calls, and answers come from a local model or an inference
server you run yourself.

## What it indexes

The source is a Jira Server system backup ZIP (*Administration > System > Backup system*).
The backup holds `entities.xml` with every issue, comment, changelog entry, link, custom
field, and attachment record, plus the attachment files under `attachments/`.

Per issue, the agent composes one plain-text document from:

- the key, summary, type, status, priority, resolution, reporter, assignee, and dates;
- the description and comments (Jira wiki markup converted to plain text);
- custom fields, outgoing issue links, and status transitions;
- the attachment list with mimetypes;
- image attachments: stored content-addressed, OCR'd with Tesseract, and placed as an
  image marker, `[image: name — OCR excerpt]`, where the issue text references them.

`entities.xml` is parsed as a stream (`lxml.iterparse`), so multi-gigabyte backups stay
memory-bounded. Project keys come from the backup itself; `projects.known` only adds
display names.

## Install

From the repository root, with [uv](https://docs.astral.sh/uv/):

```bash
uv sync                                  # installs polder-agent-jira into the workspace
uv sync --extra ocr                      # optional: OCR (also needs the tesseract binary)
uv sync --extra local-models             # optional: in-process embeddings and generation
```

OCR uses the Tesseract languages in `media.ocr_languages` (default `["eng"]`), so install the
traineddata for each of them next to the binary. The Polder bundle ships Tesseract with `eng` and
`nld`; `media.tesseract_path` names another one. Without the binary, images are still stored,
just without OCR text.

Models are never downloaded at runtime (`HF_HUB_OFFLINE=1`). Either point
`embeddings.service_url` and `research.qa_inference_url` at servers you run, or fetch the
models into the Hugging Face cache (or `models/`) once, explicitly.

## Configure

The configuration is one YAML file. Which file is loaded (the first match wins):

1. `--config <file>` on any command;
2. the file named by `POLDER_JIRA_CONFIG`;
3. `agents/jira/config.yaml` (gitignored);
4. `agents/jira/config.example.yaml`, with a warning.

Start from the example:

```bash
cp agents/jira/config.example.yaml agents/jira/config.yaml
```

- Relative paths resolve against the directory of the configuration file.
- `${VAR}` references are resolved from the environment; an unset variable without a
  default (`${VAR:-default}`) stops the process.
- A system profile (`POLDER_PROFILE`) can override existing keys under its `jira`
  component.
- `language` (`en` or `nl`) selects the page text, the answer prompt, and the fixed
  answers from `src/polder_agent_jira/locales/<language>/`.
- `server.host` must be a loopback address; anything else stops the process.

| Key | Purpose |
| --- | --- |
| `pipeline.exports_dir` | Directory with the backup ZIPs (`*.zip`) |
| `projects.known` | Display names for project keys |
| `keyword_routing` | Query keywords that select project shards; `fallback_all_projects` searches all shards when nothing matches |
| `deeplink.base_url`, `deeplink.attachment_base_url` | Issue and attachment deep links, composed at query time |
| `storage.database_path` | SQLite database |
| `search.hybrid.*` | Hybrid search (on by default): a keyword (BM25) index next to every shard finds exact issue keys, error codes and names, and reciprocal rank fusion merges it with dense search. `enabled: false` searches dense only; switching embeds nothing again. The other keys are explained in `config.example.yaml` |
| `embeddings.*` | Embedding model, chunk size, shard directory, optional shared embedding server. `chunk_diagram_max_chars` (6000): a Mermaid diagram up to this size stays in one chunk; `0` splits it like other text |
| `research.*` | Answer synthesis backend and limits |
| `media.*` | Image harvest filters, OCR (`media.ocr_languages`, `media.ocr_timeout_s`), optional VLM second pass |
| `server.host`, `server.port` | Bind address (loopback) and port (default `127.0.0.1:9999`) |
| `logging.*` | Log level, format, and rotating log file |

Environment variables:

| Variable | Purpose |
| --- | --- |
| `POLDER_JIRA_CONFIG` | Configuration file (step 2 of the load order) |
| `POLDER_JIRA_EMBED_DEVICE` | Embedding device override (`mps`, `cuda`, `cpu`) |
| `POLDER_JIRA_EMBED_BATCH_SIZE` | Embedding batch-size override |
| `POLDER_JIRA_EMBED_THREADS` | CPU threads for the index rebuild (default `min(cores, 16)`; macOS stays single-threaded) |
| `POLDER_JIRA_API_USER`, `POLDER_JIRA_API_PASSWORD` | Referenced by the example's `api` section (REST sync is not implemented yet) |

### Answer backends

`research.qa_backend: auto` picks the first that applies:

1. `inference_server` when `research.qa_inference_url` is set (an OpenAI-compatible server);
2. `llama_cpp` when `research.qa_model_gguf_path` is set and `llama-cpp-python` is installed;
3. `transformers` with the model directory at `research.qa_model_path`.

### Images from attachments

Image attachments are harvested during ingest. Bytes go to a content-addressed store at
`media.dir` (`<sha256[:2]>/<sha256>.<ext>`), which is gitignored and can be rebuilt from the
backups with a new pipeline run. Next to each image an OCR sidecar caches the Tesseract
result, keyed by an OCR-settings fingerprint, so an unchanged image is never OCR'd twice.

Older Jira versions store a pasted screenshot as `application/octet-stream` or without a
mimetype. Those attachments qualify on their file-name extension (`media.allowed_ext`) and
are confirmed by a magic-byte check (PNG, JPEG, GIF, WEBP); an extension alone is never
enough.

`media.boilerplate_ref_threshold` drops images referenced by more issues than the
threshold (logos, letterheads) from answers. It works at query time, so changing it needs
a server restart, not a re-ingest.

## Run

```bash
uv run polder-jira-pipeline              # ingest the ZIPs, then rebuild the shards
uv run polder-jira-server                # serve on server.host:server.port
```

Pipeline options:

```bash
uv run polder-jira-pipeline --no-rebuild     # ingestion only
uv run polder-jira-pipeline --rebuild-only   # rebuild the shards only
uv run polder-jira-pipeline --force-full     # embed everything again
uv run polder-jira-pipeline --dry-run        # check config + database, writes nothing
uv run polder-jira-rebuild-index --project PROJ --force   # embed one shard again
uv run polder-jira-rebuild-index --migrate-metadata       # upgrade shard sidecars, no embedding
```

The pipeline runs the index rebuild as a subprocess
(`python -m polder_agent_jira.cli.rebuild_index`), because the embedding libraries are not
fork-safe on macOS. Ordinary rebuilds reuse the vectors of unchanged chunks from the previous
shard and log the split as `N reused / M newly embedded`. `--force` and `--force-full` embed every
chunk again, which can take long without a GPU. After you change `embeddings.model`, an ordinary run
embeds every shard of the previous model again.

`--dry-run` opens the database through a read-only `file:...?mode=ro` URI: no schema, no
migrations, and no `pipeline_runs` row, so the database file stays byte-identical.

Exit codes of `polder-jira-pipeline`:

| Code | Meaning |
| --- | --- |
| `0` | Run completed |
| `1` | The pipeline or the index rebuild failed, in whole or in part |
| `2` | Run completed, but there were **no export ZIPs** while the database already holds issues |

A run also exits `1` when only part of it failed. An export that cannot be read (a damaged ZIP,
no `entities.xml`, or an `entities.xml` that is cut off) is logged and skipped without a change
to the database, and the other exports are ingested and indexed. Every run reads every export
again, so the exit code stays `1` until you replace or remove that file. An issue that the database
already holds in a later state (by its `updated` time) is left as it is, so an older backup next to a
broken one puts nothing back. A shard that fails to
build does not stop the other shards; the log names it at the end. The next run tries it again,
but after a failed `--force-full` repeat that option.

Code `2` catches a silent no-op: zero ZIPs against a populated database almost always means
the exports were not copied onto this machine. The run logs a warning with the searched path
and the number of known issues. A genuinely empty database (first run) still exits `0`.

Every run ends with one media summary line in the log, for example:

```text
media harvest: 128 harvested, 31 OCR'd, 97 OCR cache hits, 44 dropped
(min_bytes=39, min_dimensions=3, max_bytes=0, max_pixels=0, undecodable=0, allowed_ext=2,
non_image_mime=0, magic_mismatch=0), 1 missing from ZIP, 0 store errors
```

## Endpoints

The server binds to loopback; the API gateway is the only intended client. The agent manifest is
[`agent.yaml`](agent.yaml). The `/v1` routes are the agent contract v1
([ADR 0025](../../docs/adr/0025-agent-contract-v1-and-registry.md),
[`agent-api.openapi.yaml`](../../docs/contracts/agent-api.openapi.yaml)).

| Endpoint | Purpose |
| --- | --- |
| `GET /` | Minimal HTML page for asking and searching |
| `GET /healthz` | Liveness: `status`, `agent`, `version`, `contract`, and the shard inventory |
| `POST /v1/search` | Semantic search only, no LLM: `{"query": "...", "top_k": 5, "shards": ["OPS"]}`. `shards` are project keys: absent routes by keyword, `[]` searches all of them |
| `POST /v1/ask` | Search plus a synthesized answer with `[n]` citations: `{"question": "..."}` |
| `GET /v1/media/{media_id}` | Bytes of a harvested image; `?w=` asks for a thumbnail |
| `GET /v1/topics` | What the shards are about (see below) |

`/v1/search` and `/v1/ask` run their embedding, FAISS, and database work in a worker thread, so a
slow request does not block the others. Every hit and source carries an `images` list of
`{media_id, file_name, mime, ...}`; entries with a known attachment id also get a
`source_url` deep link to Jira.

`GET /v1/media/{media_id}` accepts only a 64-character lowercase sha256; anything else, and any
unknown id, is the same `404`. Responses carry `etag`, `cache-control: public, max-age=31536000,
immutable`, and `x-content-type-options: nosniff`.

`GET /v1/topics` says what the shards are about, so the web app can propose example questions that
have an answer: `{"topics": [{"shard": "OPS", "name": "Operations", "documents": 120, "latest":
null}]}`, the largest shard first. The list is empty until you name projects in `topics.projects`:
everyone who may search Jira sees these names on the start screen, also of a project that is
restricted in Jira. A named project is a topic when it has a name of its own and at least three
issues that search can find now. No issue summary is returned.

The HTML page escapes every value the server inserts, and its script renders answers and
hits as text nodes only, with links restricted to `http` and `https`.

## Versioning

`src/polder_agent_jira/storage/versioning.py` holds two version numbers:

| Version | Bump when |
| --- | --- |
| `EXTRACTION_VERSION` | The XML parser, the content extractor, or the attachment harvest changes the composed `full_text` |
| `EMBEDDING_VERSION` | The chunker, the embedding model, or `embeddings.chunk_max_chars` changes |

After an `EMBEDDING_VERSION` bump, the next ordinary run rebuilds every shard and reuses the
vectors of chunks that did not change. Server, UI, logging, and refactors that leave `full_text`
unchanged need no bump.

## Known limitations

- **No REST API sync.** Only system XML backups are ingested; the `api` section is a
  placeholder and must stay disabled.
- **No authentication.** The agent relies on the API gateway for access control.
- Elements in a Jira backup can appear in any order; attachments are resolved after the whole
  file is read. A backup made without attachment files still yields attachment records and
  deep links, but no images.
