# polder-sdk

Shared Python library for Polder agents and services.

> [!NOTE]
> Alpha. Module APIs may still change before v0.1.0.

## Install

```bash
uv add polder-sdk            # core: config, profiles, clients, retrieval helpers
uv add "polder-sdk[media]"   # adds Pillow for image extraction and thumbnails
```

## Modules

| Module | Purpose |
|---|---|
| `polder_sdk.env` | Resolve `${NAME}` / `${NAME:-default}` references in config; missing variables fail loudly |
| `polder_sdk.locale` | Message catalogs per language (`locales/<lang>.yaml` or `locales/<lang>/*.yaml`), English fallback per key |
| `polder_sdk.net` | Loopback guard for internal services that must never bind to a routable interface |
| `polder_sdk.platform_config` | Shared platform file `polder.yaml`: one section per service (`POLDER_CONFIG` overrides the location) |
| `polder_sdk.profile` | System profiles: sparse, strict overlays on a component's base config (`POLDER_PROFILE`) |
| `polder_sdk.device` | Device, dtype, batch-size, and CPU-thread detection with platform-specific safety rules |
| `polder_sdk.inference_client` | Sync and async client for OpenAI-compatible `/v1/chat/completions`, with streaming and an optional model name |
| `polder_sdk.embedding_client` | Client for OpenAI-compatible `/v1/embeddings`, with token-window truncation |
| `polder_sdk.tesseract` | Which Tesseract reads images: the configured one, the one in the bundle, or the one on `PATH`; its version and languages |
| `polder_sdk.ocr_choice` | The administrator's OCR switch, `ocr.json` next to the filesystem agent's `config.yaml` |
| `polder_sdk.vlm_ocr` | Vision-language OCR and image descriptions through a local VLM |
| `polder_sdk.chunking` | Paragraph-aware chunking that splits long paragraphs instead of truncating them |
| `polder_sdk.document_context` | Document context (labels, ancestors, categories) for retrieval |
| `polder_sdk.retrieval_boost` | Query-time context boost (labels, ancestors) on top of dense scores |
| `polder_sdk.language` | Lightweight language detection with stopword tables (en, nl, de, fr) |
| `polder_sdk.metadata` | Versioned sidecar format for vector shard metadata |
| `polder_sdk.shard_files` | A vector shard and its sidecar as one pair: checked when read, swapped into place together |
| `polder_sdk.shard_index` | One vector shard with its keyword file: load, add, rebuild with vector reuse, save, dense and keyword rows |
| `polder_sdk.hybrid_search` | Dense and keyword hits of the shards fused into one ranking, with places kept for exact codes |
| `polder_sdk.diagram_chunks` | Chunking that keeps a Mermaid diagram in one chunk |
| `polder_sdk.mermaid_text` | Finds the Mermaid diagram in a code block of a wiki and writes it as a fenced block |
| `polder_sdk.structure_chunks` | Chunks that know the headings above them, and tables cut between their rows |
| `polder_sdk.log_files` | A rotating log file that several processes can write to, also on Windows |
| `polder_sdk.sigterm` | Ends child processes before the process itself on SIGTERM |
| `polder_sdk.shard_reuse` | Incremental shard rebuilds that reuse vectors of unchanged documents |
| `polder_sdk.mediastore` | Content-addressed image store with thumbnails and an OCR cache |
| `polder_sdk.imageguard` | Decompression-bomb guard for untrusted images |
| `polder_sdk.docx_text` | All text of a Word `.docx` in reading order: headers, body, footers, notes, comments (needs python-docx) |

## Environment references

```python
from polder_sdk.env import resolve_env_refs

config = resolve_env_refs({"smtp": {"password": "${SMTP_PASSWORD}", "port": "${SMTP_PORT:-587}"}})
```

Write `$${` to produce a literal `${`.

## System profiles

A profile is a YAML overlay selected with `POLDER_PROFILE=<id>`. Profiles are read from
`POLDER_PROFILES_DIR` if set, otherwise from `profiles/` under the project root. The project root
is `POLDER_ROOT` if set, otherwise the nearest ancestor of the working directory that contains a
`profiles/` directory.

An overlay may only override keys that already exist in the base configuration. An unknown key
is an error by default; set `POLDER_PROFILE_STRICT=0` to downgrade it to a warning. Lists are
replaced as a whole, and every component logs the active profile and the keys it overrode.
