"""Parse one project upload: the task a project ingest job runs in its parse process.

A module of its own, apart from ``projects/ingest.py``, so the parse process
(``processor/isolation.py``) imports only the parsers and not the index code
with FAISS and numpy.
"""

from __future__ import annotations

from polder_agent_filesystem.config import MediaConfig, ParsersConfig
from polder_agent_filesystem.processor.isolation import reraise_memory_error
from polder_agent_filesystem.processor.parser_registry import (
    EmptyContentError,
    OversizedError,
    ParseError,
    ScannedContentError,
    UnsupportedFormatError,
    extract_document,
)
from polder_agent_filesystem.projects import (
    ERROR_NO_TEXT,
    ERROR_PARSE_FAILED,
    ERROR_SCANNED,
    ERROR_TOO_LARGE,
)
from polder_agent_filesystem.storage.models import MediaCounters

#: (error code or None, text, harvested media, detail for a DEBUG line)
UploadOutcome = tuple[str | None, str, list[dict], str]


def parse_upload(
    task: tuple[str, str],
    parsers: ParsersConfig,
    media_cfg: MediaConfig,
    max_file_size_mb: int,
) -> UploadOutcome:
    """Parse the stored upload ``task`` = (path, extension).

    The detail never quotes the document: an exception type or an unsupported-format reason
    code. A ``MemoryError``, also one a parser wrapped, is raised for the parse process to report.
    """
    path, extension = task
    try:
        parsed = extract_document(
            path,
            extension,
            parsers,
            media_cfg,
            MediaCounters(),
            max_file_size_mb=max_file_size_mb,
        )
    except OversizedError:
        return ERROR_TOO_LARGE, "", [], "too large"
    except ScannedContentError:  # before EmptyContentError, its base class
        return ERROR_SCANNED, "", [], "scanned, no OCR"
    except EmptyContentError:
        return ERROR_NO_TEXT, "", [], "no text"
    except UnsupportedFormatError as exc:
        # Intact but unreadable (password-protected, Word 95, RTF saved as .doc, ...).
        # The wire contract has no separate code for it, so it is parse_failed; the
        # reason code says which kind it was and never quotes the document.
        return ERROR_PARSE_FAILED, "", [], f"unsupported format ({exc.reason})"
    except ParseError as exc:
        reraise_memory_error(exc)
        # Only the exception type: a parser's message may quote the document.
        return ERROR_PARSE_FAILED, "", [], f"parse error {type(exc).__name__}"
    except MemoryError:
        raise
    except Exception as exc:  # one bad file must never end the job
        reraise_memory_error(exc)
        return ERROR_PARSE_FAILED, "", [], f"unexpected {type(exc).__name__}"
    return None, parsed.text, parsed.media, ""
