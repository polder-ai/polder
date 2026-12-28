# Confluence agent

`polder-agent-confluence` indexes Confluence spaces for retrieval. It works from space exports,
runs fully offline, keeps one FAISS vector shard per space, and serves search and ask requests
over HTTP on loopback (`127.0.0.1:8888` by default).

## What it indexes

- **Space exports:** Confluence XML/ZIP space backups (`entities.xml` plus attachments).
  Historical revisions, drafts, and deleted pages are skipped, and pages that leave the export
  are pruned from the database on the next run.
- **Export snapshots:** a directory with a `manifest.json` that lists per space whether it was
  exported as XML or as PDF files (for spaces without export permission).
- **Loose documents:** PDF or DOCX files placed directly in the exports directory, indexed as
  pages of one configured space (`loose_files`).
- **Attachments and images:** PDF and DOCX attachments become documents of their own. Page
  images are harvested into a content-addressed media store and OCR'd with Tesseract
  (optionally with a second pass by a local vision model); a marker at the image position,
  `[image: name — OCR excerpt]`, puts the OCR text in place in the page text.
- **Document context:** page labels and the ancestor chain. Labels go into every chunk header,
  and a small, capped ranking bonus rewards pages whose labels or ancestors the question names.
- **Optional REST sync:** sync through the Confluence Cloud REST API (v2), off by default. It lists
  the pages of a space, fetches only those that are new or changed, and removes synced pages that are
  gone.

Each page goes through: export parsing → text and image extraction → SQLite (with a text hash
per page) → per-space shard rebuild in a subprocess. Ordinary rebuilds reuse the stored vectors of
unchanged documents and only embed what changed; `--force` and `--force-full` embed every chunk
again. `EXTRACTION_VERSION` and `EMBEDDING_VERSION` in `storage/versioning.py` decide what an
ordinary run reprocesses after an upgrade. After you change `embeddings.model`, an ordinary run embeds
every shard of the previous model again.

## Install

From the repository root:

```bash
uv sync --all-packages
```

Optional extras of `polder-agent-confluence`:

| Extra | Adds |
|---|---|
| `local-models` | In-process embeddings and generation (sentence-transformers, transformers, torch) instead of the shared embedding and inference servers |
| `ocr` | `pytesseract`; also install the Tesseract binary with the language data for every language in `ocr.languages` (default `eng`) |

Runtime services, all local: an OpenAI-compatible inference server for `/v1/ask`, and either the
shared embedding server or the `local-models` extra. Fetch models explicitly; at runtime the
agent sets `HF_HUB_OFFLINE=1`.

## Configure

```bash
cp agents/confluence/config.example.yaml agents/confluence/config.yaml
```

Then edit `config.yaml`: list your spaces and keyword routes, and set `deeplink.base_url` to
your Confluence address. The copy is gitignored. Put your space exports in
`agents/confluence/exports/` (or point `pipeline.exports_dir` elsewhere).

Every command loads its configuration in this order (the first match wins):

1. `--config <file>`
2. the `POLDER_CONFLUENCE_CONFIG` environment variable
3. `agents/confluence/config.yaml`
4. `agents/confluence/config.example.yaml`, with a warning

Key settings:

| Setting | Meaning |
|---|---|
| `language` | `en` or `nl`: language of the web UI, the answer prompt, and the fixed answers |
| `pipeline.exports_dir` | Directory with the space exports |
| `spaces.known` | Reference list of space keys and names. With `--sync-api`, a space in this list that the API does not list and that has no pages from an export is reported as failed |
| `keyword_routing` | Keywords that send a question to specific spaces; no match searches all spaces |
| `api.*` | Optional REST sync (off); credentials from `POLDER_CONFLUENCE_API_USER` and `POLDER_CONFLUENCE_API_TOKEN` |
| `deeplink.base_url` | Base URL for the page and image links built at query time |
| `media.*` | Image harvest filters, the boilerplate filter, the image relevance floor |
| `ocr.*` | The Tesseract program (`ocr.tesseract_path`; empty = the one in the Polder bundle, else the one on `PATH`), its languages (`ocr.languages`, part of the OCR cache fingerprint), the seconds one image may take (`ocr.timeout_s`), and the optional VLM second pass over weak Tesseract results |
| `retrieval.*` | Candidate window and the label/ancestor bonus weights |
| `search.hybrid.*` | Hybrid search (on by default): a keyword (BM25) index next to every shard finds exact page titles, product codes and names, and reciprocal rank fusion merges it with dense search. `enabled: false` searches dense only; switching embeds nothing again. The other keys are explained in `config.example.yaml` |
| `embeddings.*` | Model, chunking, shard directory, optional shared embedding server. `chunk_context` (on) starts every chunk with the headings above it; `chunk_diagram_max_chars` (6000): a Mermaid diagram up to this size stays in one chunk, `0` splits it like other text |
| `research.*` | Inference server URL, offline fallback models, `top_k`, prompt budget |
| `server.*` | Host (loopback only; anything else is refused) and port |

Secrets are `${ENV_VAR}` references; an unset variable without a `${VAR:-default}` stops the
process at startup. Relative paths resolve against the configuration file's directory, so all
commands find the same database, shards, and media from any working directory. A system
profile (`POLDER_PROFILE`) can override existing keys under the component name `confluence`.

The boost weights in `retrieval.boost` are conservative defaults: they lift a labeled page by a
few ranks without outvoting a clearly better content match. Tune them, and
`media.min_score_ratio_for_images`, on an evaluation set from your own corpus.

Environment overrides for the embedding run: `POLDER_CONFLUENCE_EMBED_DEVICE` (`mps`, `cuda`,
`cpu`), `POLDER_CONFLUENCE_EMBED_BATCH_SIZE`, and `POLDER_CONFLUENCE_EMBED_THREADS` (CPU
threads of the index rebuild off macOS; macOS stays single-threaded for fork safety).

## Run

```bash
uv run polder-confluence-pipeline                 # process exports + rebuild shards
uv run polder-confluence-pipeline --dry-run       # read-only look at config and database
uv run polder-confluence-pipeline --sync-api      # also sync through the REST API (api.enabled)
uv run polder-confluence-server                   # HTTP server on server.host:server.port
uv run polder-confluence-rebuild-index            # rebuild dirty shards (normally run for you)
uv run polder-confluence-rebuild-index --force-full   # embed everything again
```

The pipeline runs the rebuild as a subprocess (`python -m
polder_agent_confluence.cli.rebuild_index`), because the embedding libraries are not fork-safe
on macOS. `--dry-run` opens the database read-only and records no run.

Exit codes of `polder-confluence-pipeline`:

| Code | Meaning |
|---|---|
| 0 | The run succeeded |
| 1 | The run failed, in whole or in part (pipeline or rebuild error) |
| 2 | Warning: no exports were found while the database already holds pages. Almost certainly an environment problem (exports not fetched onto this machine), not a legitimately empty run |

A run also exits `1` when only part of it failed. An export that cannot be read (a damaged ZIP
or an incomplete `entities.xml`) or that holds no page is logged and skipped: nothing is stored from
it, and the other exports are ingested and indexed. An older export of the same space is used only
when that space has no pages yet. Every run tries a failed export again, so the exit code stays `1`
until you replace or remove that file. A shard that fails to build does not stop
the other shards; the log names it at the end. The next run tries it again, but after a failed
`--force-full` repeat that option.

Several exports of one space may stay in the directory: the newest one counts, by the date inside
the ZIP, which a copy does not change. An XML export that was ingested before is not read again
until it, the extraction version, or an image setting changes. An export from before the last
complete REST sync of its space is skipped, and a page that the REST sync stored after the export was
made keeps its newer text.

Every run ends with one media summary line, so you can see whether a harvest filter is too
strict:

```
Media summary run 42 | harvested=137 ocr=54 ocr_cached=83 dropped=61 (...)
```

## Endpoints

The agent manifest is [`agent.yaml`](agent.yaml). The `/v1` routes are the agent contract v1
([ADR 0025](../../docs/adr/0025-agent-contract-v1-and-registry.md),
[`agent-api.openapi.yaml`](../../docs/contracts/agent-api.openapi.yaml)).

| Endpoint | Purpose |
|---|---|
| `GET /` | Built-in web UI: one question at a time, others wait |
| `POST /v1/search` | Hits only, no LLM: `{"query": "...", "top_k": 5, "shards": [...]}` |
| `POST /v1/ask` | An answer with `[n]` citations and its sources, in the response: `{"question": "..."}` |
| `GET /v1/topics` | What the shards are about (see below) |
| `GET /healthz` | Liveness: `status`, `agent`, `version`, `contract`, and the spaces with a shard |
| `GET /v1/media/{media_id}` | Bytes of one harvested image (`?w=` for a thumbnail); immutable and cacheable |

`POST /v1/search` returns the hit shape of the `sources` of `POST /v1/ask` (same links,
boilerplate filter, and image floor) and never waits for the LLM; the API gateway uses it.
`shards` are space keys: without them the keyword routing picks the spaces; `[]` searches all of
them. `POST /v1/ask` waits while another answer runs, so the LLM answers one question at a time;
give the client a timeout that allows for that. `media_id` must be a SHA-256 hex digest; anything
else is a 404.

`GET /v1/topics` says what the shards are about, so the web app can propose example questions that
have an answer: `{"topics": [{"shard": "HANDBOOK", "name": "Employee handbook", "documents": 40,
"latest": null}]}`, the largest shard first. The list is empty until you name spaces in
`topics.spaces`: everyone who may search Confluence sees these names on the start screen, also of a
space whose pages are restricted in Confluence. A named space is a topic when it has a name of its
own and at least three pages that search can find now. Personal spaces (`~username`) are left out,
and no page title is returned.

## Limitations

- Page permissions are not read: every indexed page is visible to every caller of the agent.
  Index only what all intended users may see, and keep the agent behind the gateway.
- Keyword routing matches substrings and restricts the search to the routed spaces, so a short
  keyword inside an unrelated word can hide the space that holds the answer. Prefer distinctive
  keywords.
- The shard rebuild does not carry a page's export URL or modification date into the chunks,
  so links are always built from `deeplink.base_url`, and hits carry no date yet.
- The REST sync harvests no images, and re-syncing a page that a ZIP export enriched drops its
  image markers.
- The REST sync removes the pages it stored itself that Confluence no longer lists for the account in
  `api.username`: deleted, archived, or not visible to that account. Use an account that may see all
  pages you want to find. After a list that failed, is incomplete, or is empty, nothing is removed.
  Neither is it when more than `api.max_removed_share` (0.25) of the synced pages of a space, and more
  than `api.max_removed_pages` (10), would go at once: the run then reports the space as failed. After
  a real cleanup of that size, set `max_removed_share: 1.0` for one sync.
- A page whose stored copy came from an export stays until a newer export of its space, also when it
  was deleted in Confluence: the sync cannot tell that from a page its account may not see.
- Answers report `research.qa_model_path` as the model, also when the inference server
  answered.

## Tests

```bash
uv run pytest agents/confluence/tests
```

The tests run offline: in-memory or temporary SQLite databases, generated exports and images,
a fake embedder, and mocked HTTP clients.
