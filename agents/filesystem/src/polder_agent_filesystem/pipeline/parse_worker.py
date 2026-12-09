"""Hash and parse one share file: the task the pipeline's parse processes run.

A module of its own, apart from the orchestrator, so a new parse process
(``processor/isolation.py``) imports only the parsers and not the classifier
with its HTTP client: that halves the start of every parse process.
"""

from polder_agent_filesystem.config import MediaConfig, ParsersConfig
from polder_agent_filesystem.processor.isolation import reraise_memory_error
from polder_agent_filesystem.processor.parser_registry import (
    EmptyContentError,
    OversizedError,
    ParseError,
    UnsupportedFormatError,
    extract_document,
)
from polder_agent_filesystem.storage.database import compute_file_hash
from polder_agent_filesystem.storage.models import MediaCounters

#: Error tag of a file in a format the built-in readers do not handle.
UNSUPPORTED_TAG = "unsupported"

#: (content_hash, full_text, error_tag, message, media, media_counters)
ParseOutcome = tuple[str | None, str | None, str | None, str, list[dict], MediaCounters]


def parse_worker(
    task: tuple[str, str, str],
    parsers: ParsersConfig,
    media_cfg: MediaConfig | None = None,
    max_file_size_mb: int | None = None,
) -> ParseOutcome:
    """Hash + parse one file in a parse process; no database access here.

    Module-level (not a method) so it pickles into the child process;
    processes rather than threads because PyMuPDF is not thread-safe, OCR is
    CPU-bound, and only a process can be ended when a parser hangs. Returns
    (content_hash, full_text, error_tag, message, media, media_counters) with
    error_tag in {None, "hash_error", "empty", "oversized", "parse_error"} or
    "unsupported:<reason>" (the reason code of an UnsupportedFormatError; the
    exception is caught here, so only this string crosses the process boundary).

    A ``MemoryError``, also one a parser wrapped in its own error, is raised: the
    parse process then reports the file as stopped for memory and is replaced.

    The worker writes harvested image BYTES itself (the MediaStore is
    content-addressed and idempotent, so concurrent workers cannot collide)
    and returns only the row-shaped metadata: the single DB connection lives
    in the main process, which does the media/media_refs upsert.

    The counters ride back on that same path rather than being written
    from the worker: a worker has no database and no shared state, and a log
    line per image would drown the run. They are created HERE, before parsing,
    so a document that harvests images and then fails to yield text still
    reports what its harvest did.
    """
    abspath, extension, existing_hash = task
    counters = MediaCounters()
    try:
        content_hash = existing_hash or compute_file_hash(abspath)
    except OSError as e:
        return None, None, "hash_error", str(e), [], counters
    try:
        parsed = extract_document(
            abspath, extension, parsers, media_cfg, counters, max_file_size_mb=max_file_size_mb
        )
    except OversizedError as e:
        return content_hash, None, "oversized", str(e), [], counters
    except EmptyContentError as e:
        return content_hash, None, "empty", str(e), [], counters
    except UnsupportedFormatError as e:  # before ParseError, its base class
        return content_hash, None, f"{UNSUPPORTED_TAG}:{e.reason}", str(e), [], counters
    except ParseError as e:
        reraise_memory_error(e)
        return content_hash, None, "parse_error", str(e), [], counters
    except MemoryError:
        raise
    except Exception as e:  # unexpected/unpicklable: never abort the phase
        reraise_memory_error(e)
        return content_hash, None, "parse_error", f"{type(e).__name__}: {e}", [], counters
    return content_hash, parsed.text, None, "", parsed.media, counters
