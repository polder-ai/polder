# Document tools service

`polder-document-tools` is a small local FastAPI service that runs deterministic document
analyzers on uploaded files behind a **tool registry**. Every tool describes its own result, so the
web app shows any tool without code of its own for it. Two tools ship, both fully offline and
without any model:

- `pdf-info` (enabled by default): page count, title, author, creation and modification dates,
  whether the PDF has a text layer, and its word count.
- `pdf-origin` (an optional example for trade documents): the countries of origin and the country
  of dispatch in supplier specifications, ingredient lists, and customs documents. Off unless you
  enable it; see [Example: countries of origin](#example-countries-of-origin-pdf-origin).

- **Loopback only:** binds to `127.0.0.1:8007` by default and refuses any non-loopback host.
- **Token required:** every route except `GET /healthz` needs the per-run bearer token that
  run-all hands to this service and the API gateway.
- **Privacy:** uploads are deleted right after the tool has run, and raw filenames never reach the
  logs (only a short hash and the byte length).
- **No ML imports** in the bundled tools.

## Install and run

From the repository root:

```bash
uv sync --all-packages
uv run polder-document-tools
```

run-all (`polder start`) gives the service and the gateway the same random token in
`POLDER_DOCUMENT_TOOLS_TOKEN`. When you start the service by hand, set that variable yourself, and
set the same value in the shell of the gateway, or the gateway's document requests fail with 502.
Any 16 to 512 characters from `A-Z a-z 0-9 . _ ~ + / = -` will do, for example the output of
`python -c "import secrets; print(secrets.token_urlsafe(32))"`. Without a valid token the service
still starts, logs a warning, and refuses everything except `GET /healthz`.

For OCR of scanned PDFs with `pdf-origin`, the Polder bundle has all it needs. In a source checkout,
also install the optional `ocr` extra and the Tesseract binary (plus the language data you need):

```bash
uv sync --all-packages --extra ocr
```

## Endpoints

Every endpoint except `GET /healthz` needs `Authorization: Bearer <token>`, with the token from
`POLDER_DOCUMENT_TOOLS_TOKEN`; so do `/docs` and `/openapi.json`. Without it the answer is 401
`{"detail":"unauthorized"}` with `WWW-Authenticate: Bearer`, whatever was wrong, and an upload is
refused before it is read.

| Endpoint | Description |
|---|---|
| `GET /healthz` | Liveness: `{status, service, version}`; the only route without the token |
| `GET /tools` | The enabled tools, with labels, descriptions, and result descriptions in the configured language |
| `POST /extract` | Multipart `file` plus form fields `tool_id` (an enabled tool) and optional `options` (a JSON object as a string). Returns a `jobId` |
| `GET /jobs/{jobId}` | Job status; the final status is `done` or `error` |

`GET /tools` returns the tools named in `enabledTools`, in that order, with their texts in the
configured `language`:

```json
{
  "tools": [{
    "id": "pdf-info",
    "label": "Show PDF details",
    "description": "Reads the page count, title, author, and creation and modification ...",
    "supportedMime": ["application/pdf"],
    "kind": "deterministic",
    "estimatedSeconds": 3,
    "extractionVersion": 1,
    "result": {
      "fields": [
        { "key": "title", "label": "Title", "kind": "text" },
        { "key": "pageCount", "label": "Pages", "kind": "number" },
        { "key": "created", "label": "Created", "kind": "date" },
        { "key": "hasTextLayer", "label": "Text layer", "kind": "boolean" }
      ]
    }
  }]
}
```

(The example shows four of the eight `pdf-info` fields.)

A finished job carries the tool result. `payload` belongs to the tool and holds the keys its
`result.fields` name; a value the document does not carry is `null`:

```json
{
  "status": "done",
  "result": {
    "toolId": "pdf-info",
    "bestConfidence": 1.0,
    "evidence": [],
    "extractionVersion": 1,
    "payload": {
      "title": "Quarterly report",
      "author": null,
      "pageCount": 12,
      "created": "2024-01-02T03:04:05+01:00",
      "modified": "2024-01-02T03:04:05+01:00",
      "hasTextLayer": true,
      "wordCount": 3150,
      "pagesRead": 12
    }
  }
}
```

`extractionVersion` is an audit-trail value: it changes whenever a tool's heuristics change what it
returns for the same input. `evidence` lists page snippets that support an inferred answer; a tool
that only reads values, such as `pdf-info`, leaves it empty.

### Result description

Each field of `result.fields` has a `key` in the payload, a `label` in the configured language,
and a `kind` that says how the web app renders the value:

| Kind | Value | Shown as |
|---|---|---|
| `text` | string | one line |
| `number` | number | formatted in the UI language |
| `boolean` | `true` or `false` | yes or no |
| `date` | ISO 8601 date or date-time string | formatted in the UI language |
| `list` | list of strings | chips |
| `countries` | list of ISO 3166-1 alpha-2 codes | chips with flag and country name in the UI language |
| `table` | list of objects | a table; the field's `columns` (key, label, and a `text`, `number`, `boolean`, or `date` kind each) say which keys to show |

`columns` is present only on a `table` field. The web app shows a kind it does not know as text.
The kinds are the `DOCUMENT_TOOL_FIELD_KINDS` of `@polder-ai/shared-types`; a test keeps the
service's list in step.

Validation on `POST /extract`: unknown or not enabled tool 404; declared MIME type not in
`allowedMimeTypes` 415;
leading bytes (`%PDF-` for PDFs) that do not match the declared type 415; file larger than
`maxFileSizeMb` 413 (checked while streaming and again after saving).

## Configuration

The service reads the `documentTools` section of the platform config file (`polder.yaml` in the
project root, or the path in `POLDER_CONFIG`). Environment variables with the prefix
`POLDER_DOCUMENT_TOOLS_` win over the file. See
[`polder.example.yaml`](../../polder.example.yaml) in the repository root.

| YAML key | Environment variable | Default | Purpose |
|---|---|---|---|
| `host` | `POLDER_DOCUMENT_TOOLS_HOST` | `127.0.0.1` | Bind address; must be a loopback address |
| `port` | `POLDER_DOCUMENT_TOOLS_PORT` | `8007` | Bind port |
| `maxFileSizeMb` | `POLDER_DOCUMENT_TOOLS_MAX_FILE_SIZE_MB` | `25` | Largest accepted upload |
| `allowedMimeTypes` | `POLDER_DOCUMENT_TOOLS_ALLOWED_MIME_TYPES` (JSON list) | `["application/pdf"]` | Declared MIME types that may be uploaded |
| `jobRetentionMinutes` | `POLDER_DOCUMENT_TOOLS_JOB_RETENTION_MINUTES` | `30` | How long finished jobs stay pollable |
| `janitorIntervalSeconds` | `POLDER_DOCUMENT_TOOLS_JANITOR_INTERVAL_SECONDS` | `30` | How often expired jobs are scrubbed |
| `maxPages` | `POLDER_DOCUMENT_TOOLS_MAX_PAGES` | `200` | PDF pages read per job; later pages are never parsed |
| `maxRenderPixels` | `POLDER_DOCUMENT_TOOLS_MAX_RENDER_PIXELS` | `80000000` | OCR skips a page whose render would exceed this many pixels |
| `tesseractPath` | `POLDER_DOCUMENT_TOOLS_TESSERACT_PATH` | empty | Tesseract program for OCR; empty = the one in the Polder bundle, else the one on `PATH` |
| `jobTimeoutSeconds` | `POLDER_DOCUMENT_TOOLS_JOB_TIMEOUT_SECONDS` | `300` | A job that runs longer is marked failed |
| `uploadDir` | `POLDER_DOCUMENT_TOOLS_UPLOAD_DIR` | empty | Upload directory; empty = a private temporary directory per process |
| `language` | `POLDER_DOCUMENT_TOOLS_LANGUAGE` | `en` | Language of tool labels and descriptions (`en`, `nl`) |
| `enabledTools` | `POLDER_DOCUMENT_TOOLS_ENABLED_TOOLS` (JSON list) | `["pdf-info"]` | Tools offered, in picker order; an id that names no tool stops the service at startup |

## Example: countries of origin (`pdf-origin`)

`pdf-origin` is an example of a domain tool, written for trade documents: supplier
specifications, ingredient lists, and customs declarations. It reads labels such as "Country of
origin" in English, Dutch, German, French, and Spanish, applies the customs rule of the last
substantial transformation, and falls back on a Dutch postcode in the sender address for the
country of dispatch. Its heuristics fit the documents it was built for; check them against your
own before you rely on it.

Enable it next to `pdf-info` in the `documentTools` section:

```yaml
documentTools:
  enabledTools:
    - "pdf-info"
    - "pdf-origin"
```

Its payload has two `countries` fields, `originCountries` and `dispatchCountries`, with ISO
3166-1 alpha-2 codes (the United Kingdom is `GB`), and its evidence rows quote the lines it found:

```json
{
  "toolId": "pdf-origin",
  "bestConfidence": 0.82,
  "evidence": [{ "page": 1, "confidence": 0.82, "snippet": "Country of origin: Germany" }],
  "extractionVersion": 1,
  "payload": { "originCountries": ["DE"], "dispatchCountries": [] }
}
```

OCR is requested per job with the option `{"ocr": true}` and only runs on PDFs that have (almost)
no text layer. It needs the `ocr` extra (see [Install and run](#install-and-run)); without it, the
option is ignored and a warning is logged. It reads English and Dutch when Tesseract has the data for
both, else the one it has. The pages it reads share `jobTimeoutSeconds` equally: one that takes longer
than its part is skipped.

## Adding a tool

1. Put the logic in `src/polder_document_tools/extractors/<name>.py` and keep its own
   `EXTRACTION_VERSION`. Read PDF pages through `extractors/pdf_pages.py`, so the `maxPages`
   cap holds.
2. Create `src/polder_document_tools/tools/<name>.py`, register the tool, and describe its
   payload in `result_fields`. `pdf-info` (`tools/info.py`) is the worked example:

   ```python
   from dataclasses import dataclass
   from pathlib import Path
   from typing import Any

   from polder_document_tools.schema import DocumentToolSpec, ResultFieldSpec
   from polder_document_tools.tools import register


   @dataclass
   class _MyTool:
       metadata: DocumentToolSpec

       def run(self, path: Path, options: dict[str, Any] | None) -> dict[str, Any]:
           # Return payload (the keys of result_fields), best_confidence, evidence rows,
           # and extraction_version.
           ...


   register(
       _MyTool(
           metadata=DocumentToolSpec(
               id="my-tool",
               supported_mime=("application/pdf",),
               kind="deterministic",  # or "llm" for a tool that calls a local inference server
               estimated_seconds=10,
               extraction_version=1,
               result_fields=(
                   ResultFieldSpec("summary", "text"),
                   ResultFieldSpec("pageCount", "number"),
               ),
           )
       )
   )
   ```

   For a `table` field, also pass `columns=(ResultColumnSpec("name"), ...)`.
3. Add the texts to **every** language catalog,
   `src/polder_document_tools/locales/<language>/tools.yaml`: `tools.my-tool.label`,
   `tools.my-tool.description`, one `tools.my-tool.fields.<key>` per result field, and for a
   table one `tools.my-tool.columns.<field>.<column>` per column. The service refuses to start if
   the configured language lacks them, and a test checks that all languages define the same keys.
4. Import the module in `tools/__init__.py`, next to the existing tool imports.
5. Add the id to `enabledTools` to offer the tool. The web app and the gateway need no change.
6. Add tests under `tests/`. Build test PDFs with `reportlab`; never use real documents.

A tool that imports torch, transformers, sentence-transformers, or faiss must set the macOS
fork-safety environment variables before the import (see `tools/__init__.py`).

## Tests

```bash
uv run pytest services/document-tools/tests
```

## Privacy and security

- An upload is stored as `<job-id>.bin` and deleted as soon as the tool is done, whether it
  succeeded or failed. Leftover files in a configured `uploadDir` are removed at the next start.
- The original filename is never logged; the log carries a SHA-256 fingerprint and the length.
- The service binds to loopback only and makes no outbound network calls.
- Loopback does not keep other programs on the machine out, so every route except `GET /healthz`
  needs the per-run bearer token (`POLDER_DOCUMENT_TOOLS_TOKEN`), compared in constant time. The
  check runs before the request body is read, so a refused upload never reaches the disk. The
  token is read once at startup, then removed from the service's environment, and never logged.
  It keeps out other accounts on the machine and web pages in a browser. A program that runs as
  the same user can still get it, from run-all or from the environment a process was started
  with. See
  [The document-tools token](../../docs/operations/run-all.md#the-document-tools-token).

## Licenses

| Dependency | License | Note |
|---|---|---|
| [pycountry](https://github.com/pycountry/pycountry) | **LGPL-2.1** | Country names and codes (`pdf-origin`). It is used unmodified as an installed library, which the LGPL allows without affecting the Apache-2.0 license of Polder. If you redistribute a bundle that includes it, keep the LGPL notices and let users replace the library. |
| pdfplumber | MIT | PDF text extraction and document information |
| RapidFuzz | MIT | Fuzzy country-name matching (`pdf-origin`) |
| pytesseract (optional `ocr` extra) | Apache-2.0 | Needs the separately installed Tesseract binary (Apache-2.0) |

The service ships no model weights.
