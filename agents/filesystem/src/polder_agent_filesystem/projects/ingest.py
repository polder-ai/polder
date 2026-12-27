"""Parse and index one project's pending documents.

Runs inside ``polder-filesystem-project-ingest --project <id>`` (``cli/project_ingest.py``), a
subprocess the server's job queue starts: embedding libraries are not fork-safe on macOS, and a
separate process keeps the server's memory flat. The queue runs at most one job per project, so
a document in ``parsing`` or ``indexing`` when a job starts was left there by a job that died; it
is processed again. Endless retries cannot happen: the server counts each failed or timed-out job
against the documents it was working on, and a document that reached ``projects.max_attempts``
is already ``failed`` (``ProjectDatabase.record_failed_job``).

One job:

1. every ``queued`` document is parsed with the agent's own parsers
   (:func:`~polder_agent_filesystem.processor.parser_registry.extract_document`: redaction, the
   OOXML zip-bomb guard, OCR, defusedxml) into ``indexing``, or ends ``failed`` with an error code
   from shared-types ``PROJECT_DOCUMENT_ERROR_CODES``. No classification and no LLM call. The
   parse runs in a child process with the agent's limits (``processor/isolation.py``): a file
   over ``parsers.file_memory_limit_mb``, or over ``parsers.file_timeout_s`` (at most half of
   ``projects.job_timeout_s``, so it ends before the job limit ends the whole job), ends
   ``failed`` with ``too_large``, the code for a file over a parse limit. When no parse process
   can start at all (a broken installation, a memory cap too low for Python), or the parse work
   was stopped (``ParseStopped``), the job fails with that error and the documents stay
   ``queued``: it is not their fault, so no attempt is counted.
2. the new documents are embedded into the project's one shard: appended
   (``add_documents_incremental``) when nothing else changed, or the shard is rebuilt
   (``rebuild_from``, which reuses every stored vector) when a deletion left vectors to drop,
   a crash left some of these documents in the shard already, or the shard cannot be appended to
   (another embedding model, or files that do not belong together). Then they are ``ready``.

Logs carry ids, counts, sizes and error codes; never text, and the agent never knows a display
name.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field, replace
from functools import partial
from typing import Any

from polder_agent_filesystem.config import (
    PROJECT_MAX_FILE_SIZE_MB_CEILING,
    ParserExtensionConfig,
    ParsersConfig,
    Settings,
)
from polder_agent_filesystem.processor.isolation import (
    CRASHED,
    FAILED,
    ParseLimits,
    ParseProcessError,
    ParseProcesses,
    ParseStopped,
    Stopped,
)
from polder_agent_filesystem.processor.parser_registry import sniff_matches_extension
from polder_agent_filesystem.projects import (
    ERROR_FILE_MISSING,
    ERROR_INDEX_FAILED,
    ERROR_PARSE_FAILED,
    ERROR_TOO_LARGE,
    ERROR_UNSUPPORTED_TYPE,
    STATUS_FAILED,
    STATUS_INDEXING,
    STATUS_PARSING,
    STATUS_QUEUED,
    STATUS_READY,
)
from polder_agent_filesystem.projects.parse_worker import UploadOutcome, parse_upload
from polder_agent_filesystem.projects.store import (
    SHARD_DOMAIN,
    InvalidIdError,
    ProjectDatabase,
    ProjectPaths,
    ProjectStore,
    embeddings_config,
    exceeds_upload_cap,
    open_project_db,
    remove_file,
    remove_media_files,
)
from polder_agent_filesystem.rag.index_manager import IndexManager, _shard_paths
from polder_sdk.metadata import load_shard_metadata

logger = logging.getLogger("filesystem.projects.ingest")


@dataclass
class IngestResult:
    """What one job did, for the log line and the tests."""

    parsed: int = 0
    ready: int = 0
    failed: dict[str, int] = field(default_factory=dict)
    rebuilt: bool = False

    def fail(self, code: str) -> None:
        self.failed[code] = self.failed.get(code, 0) + 1


def doc_key(record: dict) -> str | None:
    """Attribute a project chunk record to its document (vector reuse in ``rebuild_from``)."""
    document_id = str(record.get("document_id") or "").strip()
    return f"doc:{document_id}" if document_id else None


def project_parsers(settings: Settings) -> ParsersConfig:
    """The agent's parser settings with exactly the project file types switched on.

    Per-type limits (``max_pages``, ``max_rows_per_sheet``, ...) come from
    ``parsers.extensions`` when the type is configured there; ``include_globs`` (a scan filter)
    never applies, and the native parsers always run (project types never need LibreOffice).
    The size cap is not the type's ``max_bytes_mb`` but PROJECT_MAX_FILE_SIZE_MB_CEILING, so a
    parser never refuses for size a file the upload let in (a 20 MB ``.doc`` cap under a 25 MB
    upload limit did, #307). The stored file is held to its own upload's cap before the parse
    (:func:`_parse`, #403); the ceiling here only scales the guard on the unpacked size of
    ``.docx`` and ``.xlsx``, which a lower cap would make refuse accepted, repetitive workbooks.
    The per-parse time and memory limits (:func:`parse_limits`) still guard the parse, and the
    parser gets the same time limit, so its tables and OCR stop at half of what it really has.
    """
    extensions: dict[str, ParserExtensionConfig] = {}
    for ext in settings.projects.allowed_extensions:
        base = settings.parsers.extensions.get(ext) or ParserExtensionConfig()
        extensions[ext] = replace(
            base,
            enabled=True,
            method="native",
            include_globs=[],
            max_bytes_mb=PROJECT_MAX_FILE_SIZE_MB_CEILING,
        )
    return replace(settings.parsers, extensions=extensions, file_timeout_s=_time_limit(settings))


def _time_limit(settings: Settings) -> float:
    """Seconds one parse may take: below the job's own limit (see the module docstring)."""
    return min(settings.parsers.file_timeout_s, settings.projects.job_timeout_s / 2)


def parse_limits(settings: Settings) -> ParseLimits:
    """The agent's parse limits, with the time limit below the job's own (see the docstring)."""
    return ParseLimits(
        timeout_s=_time_limit(settings),
        memory_mb=settings.parsers.file_memory_limit_mb,
        log_level=settings.logging.level,
    )


def _parse(
    settings: Settings,
    paths: ProjectPaths,
    doc: dict[str, Any],
    runner: ParseProcesses[tuple[str, str], UploadOutcome],
) -> tuple[str | None, str, list[dict]]:
    """Parse one stored upload in ``runner``: (error code or None, text, harvested media)."""
    document_id = doc["id"]
    extension = doc["extension"]
    try:
        path = paths.file_path(document_id, extension)
    except InvalidIdError:
        return ERROR_UNSUPPORTED_TYPE, "", []
    if not path.is_file():
        return ERROR_FILE_MISSING, "", []
    try:
        if exceeds_upload_cap(path, doc):
            return ERROR_TOO_LARGE, "", []
    except OSError:  # deleted meanwhile
        return ERROR_FILE_MISSING, "", []
    if not sniff_matches_extension(path, extension):
        return ERROR_UNSUPPORTED_TYPE, "", []
    outcome = runner.run((str(path), extension))
    if isinstance(outcome, Stopped):
        # Over a limit is too_large (the content exceeds a parse limit); a crash or an
        # unexpected failure of the parse process is parse_failed. The reason names no file.
        logger.info("Project document %s: parse stopped: %s", document_id, outcome.message)
        if outcome.kind in (CRASHED, FAILED):
            return ERROR_PARSE_FAILED, "", []
        return ERROR_TOO_LARGE, "", []
    code, text, media, detail = outcome
    if code is not None and detail:
        logger.debug("Project document %s: %s", document_id, detail)
    return code, text, media


def _shard_document_ids(mgr: IndexManager) -> set[str]:
    """Document ids that already have vectors in the shard on disk."""
    if not mgr.meta_path.exists():
        return set()
    try:
        records = load_shard_metadata(mgr.meta_path).records
    except Exception:
        return set()
    return {str(r.get("document_id")) for r in records if r.get("document_id")}


def _as_index_doc(row: dict[str, Any]) -> dict[str, Any]:
    # No title: the agent never sees display names, and a document id embedded into
    # every chunk would only add noise to the vectors.
    return {
        "title": "",
        "text": row["full_text"] or "",
        "metadata": {"document_id": row["id"], "extension": row["extension"]},
    }


def _remove_shard(mgr: IndexManager) -> None:
    index_path, meta_path = _shard_paths(mgr.config, mgr.domain)
    for path in (meta_path, mgr.keyword_path, index_path):
        remove_file(path)


def _index(
    settings: Settings,
    paths: ProjectPaths,
    db: ProjectDatabase,
    result: IngestResult,
    embedder: Any | None,
) -> None:
    """Bring the shard up to date: new documents in, deleted documents out."""
    generation = db.compaction_generation()
    indexing = db.documents_with_status(STATUS_INDEXING)
    if not indexing and generation == 0:
        return

    mgr = IndexManager(
        embeddings_config(settings, paths),
        domain=SHARD_DOMAIN,
        max_images_per_chunk=0,  # project images are never served in beta.1
        doc_key_fn=doc_key,
        hybrid=settings.search.hybrid.enabled,
    )
    if embedder is not None:
        mgr.embedder = embedder

    new_ids = {row["id"] for row in indexing}
    rebuild = generation > 0 or bool(new_ids & _shard_document_ids(mgr))
    try:
        # A shard of another embedding model, or one that cannot be read, is never appended to.
        rebuild = rebuild or mgr.append_refusal() is not None
        if rebuild:
            keep = db.documents_with_status(STATUS_READY) + indexing
            if keep:
                mgr.rebuild_from([_as_index_doc(row) for row in keep])
                mgr.save()
            else:
                _remove_shard(mgr)
        else:
            mgr.add_documents_incremental([_as_index_doc(row) for row in indexing])
            mgr.save()
    except Exception as exc:
        # The text is kept; the shard on disk is unchanged (save() swaps atomically).
        logger.warning(
            "Project %s: indexing %d document(s) failed (%s)",
            paths.project_id,
            len(indexing),
            type(exc).__name__,
        )
        logger.debug("Project %s: indexing traceback", paths.project_id, exc_info=True)
        for row in indexing:
            if db.set_status(
                row["id"], STATUS_FAILED, ERROR_INDEX_FAILED, only_from=[STATUS_INDEXING]
            ):
                result.fail(ERROR_INDEX_FAILED)
        return

    for row in indexing:
        if db.set_status(row["id"], STATUS_READY, only_from=[STATUS_INDEXING]):
            result.ready += 1
    if rebuild:
        result.rebuilt = True
        db.finish_compaction(generation)
        remove_media_files(paths.media_dir, db.collect_orphan_media())


def ingest_project(
    settings: Settings, project_id: str, *, embedder: Any | None = None
) -> IngestResult:
    """Run one job for ``project_id`` (see the module docstring).

    ``embedder`` replaces the corpus embedder (tests); by default the shard uses the same
    engine as the domain shards (``rag.embedder.get_corpus_embedder``).
    """
    store = ProjectStore(settings.projects)
    paths = store.paths(project_id)
    result = IngestResult()
    if not paths.db_path.is_file():
        logger.info("Project %s: nothing to do (no project)", project_id)
        return result

    with open_project_db(paths.db_path, create=False) as db:
        interrupted = db.requeue_interrupted()
        if interrupted:
            logger.info(
                "Project %s: %d interrupted document(s) queued again", project_id, interrupted
            )

        worker = partial(
            parse_upload,
            parsers=project_parsers(settings),
            media_cfg=replace(settings.media, dir=str(paths.media_dir)),
            max_file_size_mb=PROJECT_MAX_FILE_SIZE_MB_CEILING,
        )
        # No parse process starts while nothing is queued.
        no_parser: ParseProcessError | None = None
        with ParseProcesses(worker, parse_limits(settings)) as runner:
            for doc in db.documents_with_status(STATUS_QUEUED):
                document_id = doc["id"]
                if not db.set_status(document_id, STATUS_PARSING, only_from=[STATUS_QUEUED]):
                    continue  # deleted meanwhile
                try:
                    code, text, media = _parse(settings, paths, doc, runner)
                except ParseProcessError as exc:
                    # No parse process could start, or the work was stopped: not the
                    # document's fault. It goes back to the queue, so the failed job that
                    # follows counts no attempt against it (record_failed_job counts ``parsing``).
                    db.set_status(document_id, STATUS_QUEUED, only_from=[STATUS_PARSING])
                    no_parser = exc
                    break
                if code is not None:
                    db.set_status(document_id, STATUS_FAILED, code, only_from=[STATUS_PARSING])
                    result.fail(code)
                    logger.info("Project %s: document %s failed: %s", project_id, document_id, code)
                    continue
                if db.store_parsed(document_id, text, media):
                    result.parsed += 1
                    logger.info(
                        "Project %s: document %s parsed (%d bytes, sha256 %s, %d image(s))",
                        project_id,
                        document_id,
                        doc["size_bytes"],
                        doc["sha256"],
                        len(media),
                    )

        _index(settings, paths, db, result, embedder)

    if isinstance(no_parser, ParseStopped):
        logger.info(
            "Project %s: the job stops, its parse work was stopped; the queued documents "
            "stay queued and are not counted as failed",
            project_id,
        )
        raise no_parser
    if no_parser is not None:
        logger.error(
            "Project %s: the job stops, no parse process could start (%s); the queued "
            "documents stay queued and are not counted as failed",
            project_id,
            no_parser,
        )
        raise no_parser

    logger.info(
        "Project %s: job done: %d parsed, %d ready, failed %s%s",
        project_id,
        result.parsed,
        result.ready,
        result.failed or "none",
        ", shard rebuilt" if result.rebuilt else "",
    )
    return result
