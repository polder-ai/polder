# Document tools service

`polder-document-tools` is a small local FastAPI service that runs deterministic document
analyzers on uploaded files behind a **tool registry**. The bundled example tool is `pdf-origin`:
it finds the countries of origin and the country of dispatch in a PDF, fully offline and without
any model.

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

For OCR of scanned PDFs, also install the optional `ocr` extra and the Tesseract binary (plus the
language data you need):

```bash
uv sync --all-packages --extra ocr
```

OCR is requested per job with the option `{"ocr": true}` and only runs on PDFs that have (almost)
no text layer. Without the extra, the option is ignored and a warning is logged.

## Endpoints

Every endpoint except `GET /healthz` needs `Authorization: Bearer <token>`, with the token from
`POLDER_DOCUMENT_TOOLS_TOKEN`; so do `/docs` and `/openapi.json`. Without it the answer is 401
`{"detail":"unauthorized"}` with `WWW-Authenticate: Bearer`, whatever was wrong, and an upload is
refused before it is read.

| Endpoint | Description |
|---|---|
| `GET /healthz` | Liveness: `{status, service, version}`; the only route without the token |
| `GET /tools` | The registry, with labels and descriptions in the configured language |
| `POST /extract` | Multipart `file` plus form fields `tool_id` and optional `options` (a JSON object as a string). Returns a `jobId` |
| `GET /jobs/{jobId}` | Job status; the final status is `done` or `error` |

`GET /tools` returns entries like this (in the configured `language`):

```json
{
  "tools": [{
    "id": "pdf-origin",
    "label": "Determine countries of origin and dispatch",
    "description": "Deterministically detects the countries of origin and ...",
    "supportedMime": ["application/pdf"],
    "kind": "deterministic",
    "estimatedSeconds": 8,
    "extractionVersion": 1
  }]
}
```

A finished job carries the tool result. `payload` belongs to the tool; for `pdf-origin` it lists
ISO 3166-1 alpha-2 codes (the United Kingdom is `GB`):

```json
{
  "status": "done",
  "result": {
    "toolId": "pdf-origin",
    "bestConfidence": 0.82,
    "evidence": [{ "page": 1, "confidence": 0.82, "snippet": "Country of origin: Germany" }],
    "extractionVersion": 1,
    "payload": { "originCountries": ["DE"], "dispatchCountries": [] }
  }
}
```

`extractionVersion` is an audit-trail value: it changes whenever a tool's heuristics change what it
returns for the same input.

Validation on `POST /extract`: unknown tool 404; declared MIME type not in `allowedMimeTypes` 415;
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
| `jobTimeoutSeconds` | `POLDER_DOCUMENT_TOOLS_JOB_TIMEOUT_SECONDS` | `300` | A job that runs longer is marked failed |
| `uploadDir` | `POLDER_DOCUMENT_TOOLS_UPLOAD_DIR` | empty | Upload directory; empty = a private temporary directory per process |
| `language` | `POLDER_DOCUMENT_TOOLS_LANGUAGE` | `en` | Language of tool labels and descriptions (`en`, `nl`) |

## Adding a tool

1. Put the logic in `src/polder_document_tools/extractors/<name>.py` and keep its own
   `EXTRACTION_VERSION`.
2. Create `src/polder_document_tools/tools/<name>.py` and register the tool. `pdf-origin`
   (`tools/origin.py`) is the worked example:

   ```python
   from dataclasses import dataclass
   from pathlib import Path
   from typing import Any

   from polder_document_tools.schema import DocumentToolSpec
   from polder_document_tools.tools import register


   @dataclass
   class _MyTool:
       metadata: DocumentToolSpec

       def run(self, path: Path, options: dict[str, Any] | None) -> dict[str, Any]:
           # Return payload, best_confidence, evidence rows, and extraction_version.
           ...


   register(
       _MyTool(
           metadata=DocumentToolSpec(
               id="my-tool",
               supported_mime=("application/pdf",),
               kind="deterministic",  # or "llm" for a tool that calls a local inference server
               estimated_seconds=10,
               extraction_version=1,
           )
       )
   )
   ```

3. Add the label and description to **every** language catalog,
   `src/polder_document_tools/locales/<language>/tools.yaml`, under `tools.my-tool.label` and
   `tools.my-tool.description`. The service refuses to start if the configured language lacks
   them, and a test checks that all languages define the same keys.
4. Import the module in `tools/__init__.py`, next to the existing tool import.
5. Add tests under `tests/`. Build test PDFs with `reportlab`; never use real documents.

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
| [pycountry](https://github.com/pycountry/pycountry) | **LGPL-2.1** | Country names and codes. It is used unmodified as an installed library, which the LGPL allows without affecting the Apache-2.0 license of Polder. If you redistribute a bundle that includes it, keep the LGPL notices and let users replace the library. |
| pdfplumber | MIT | PDF text extraction |
| RapidFuzz | MIT | Fuzzy country-name matching |
| pytesseract (optional `ocr` extra) | Apache-2.0 | Needs the separately installed Tesseract binary (Apache-2.0) |

The service ships no model weights.
