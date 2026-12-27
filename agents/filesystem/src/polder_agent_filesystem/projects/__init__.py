"""Projects: private, user-uploaded document collections (ADR 0017).

The API gateway owns projects (names, owners, display names of documents); this agent only
stores, parses, indexes and searches their files, keyed by ids the gateway generates. Every
project is a directory of its own, apart from the shared domain shards::

    <projects.dir>/<project id>/
        project.db     documents (status, error code, extracted text) and media bookkeeping
        files/         the uploads as <document id>.<extension>; no client name is ever a path
        index/         one FAISS shard (project_documents.faiss + metadata)
        media/         images harvested for OCR; never served (GET /v1/media reads media.dir only)

Modules:
    store    paths, id checks, the project database, directory removal
    ingest   parse and index one project's pending documents (run in a subprocess)
    jobs     the server's job queue that runs those subprocesses
    search   search one project's shard
    api      the /projects routes (bearer token, see polder_sdk.bearer)

The HTTP contract mirrors the "Projects" section of ``@polder-ai/shared-types``: the statuses,
the error codes and the id pattern below must stay equal to the ones there.
"""

from __future__ import annotations

import re
from typing import Final

#: Environment variable with the per-run token the gateway sends (run-all sets it).
ENV_TOKEN: Final = "POLDER_FILESYSTEM_PROJECTS_TOKEN"

#: shared-types PROJECT_ID_PATTERN: a lowercase UUIDv4. Matched with fullmatch, so a trailing
#: newline does not slip through the way it would past ``$``.
ID_PATTERN: Final = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"
)

#: shared-types PROJECT_DOCUMENT_STATUSES.
STATUS_QUEUED: Final = "queued"
STATUS_PARSING: Final = "parsing"
STATUS_INDEXING: Final = "indexing"
STATUS_READY: Final = "ready"
STATUS_FAILED: Final = "failed"
STATUSES: Final = (STATUS_QUEUED, STATUS_PARSING, STATUS_INDEXING, STATUS_READY, STATUS_FAILED)
#: Statuses a job still has to work on.
PENDING_STATUSES: Final = (STATUS_QUEUED, STATUS_PARSING, STATUS_INDEXING)

#: shared-types PROJECT_DOCUMENT_ERROR_CODES.
ERROR_NO_TEXT: Final = "no_text"
ERROR_SCANNED: Final = "scanned"
ERROR_UNSUPPORTED_TYPE: Final = "unsupported_type"
ERROR_TOO_LARGE: Final = "too_large"
ERROR_PARSE_FAILED: Final = "parse_failed"
ERROR_INDEX_FAILED: Final = "index_failed"
ERROR_FILE_MISSING: Final = "file_missing"
ERROR_CODES: Final = (
    ERROR_NO_TEXT,
    ERROR_SCANNED,
    ERROR_UNSUPPORTED_TYPE,
    ERROR_TOO_LARGE,
    ERROR_PARSE_FAILED,
    ERROR_INDEX_FAILED,
    ERROR_FILE_MISSING,
)


def is_valid_id(value: object) -> bool:
    """True when ``value`` is a project or document id (a lowercase UUIDv4 string)."""
    return isinstance(value, str) and ID_PATTERN.fullmatch(value) is not None
