"""FastAPI application of the document-tools service.

Loopback only (see :mod:`polder_document_tools.config`). Every route except ``/healthz`` needs
the per-run bearer token (see :mod:`polder_document_tools.auth`). Endpoints:

* ``GET  /healthz``             liveness probe, the only route without the token
* ``GET  /tools``               the enabled tools, with texts in the configured language
* ``POST /extract`` (multipart) queue a run of an enabled tool
* ``GET  /jobs/{job_id}``       poll job status and result

Hardening:

* The file-size cap is enforced during the streaming upload (no out-of-memory on a huge upload)
  and again after the bytes are persisted.
* Magic bytes are sniffed in addition to the declared MIME type.
* Raw filenames never reach the logs; see :func:`safe_log_filename`.
* The in-memory job dict has a janitor, so its growth is bounded.
* The upload is deleted after every run, whether it succeeded or not.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import shutil
import tempfile
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile

from polder_document_tools import __version__
from polder_document_tools import auth as auth_mod
from polder_document_tools import queue as queue_mod
from polder_document_tools import tools as tools_mod
from polder_document_tools.config import DocumentToolsSettings, get_settings
from polder_document_tools.schema import (
    DocumentEvidence,
    DocumentExtractResponse,
    DocumentJobStatus,
    DocumentToolResult,
    DocumentToolsRegistryResponse,
    HealthResponse,
)
from polder_document_tools.util.log_redact import safe_log_filename, sha256_hex
from polder_document_tools.util.mime import magic_bytes_check, magic_head_size
from polder_sdk.locale import Catalog, load_catalog

logger = logging.getLogger(__name__)

SERVICE_NAME = "polder-document-tools"
CATALOG_PACKAGE = "polder_document_tools"


def _remove_stale_uploads(directory: Path) -> None:
    """Delete leftover ``*.bin`` uploads, e.g. from a run that crashed."""
    try:
        for leftover in directory.glob("*.bin"):
            leftover.unlink(missing_ok=True)
    except OSError:
        logger.exception("upload_dir_cleanup_failed", extra={"dir": str(directory)})


def _prepare_upload_dir(configured: str) -> tuple[Path, bool]:
    """Return the upload directory and whether this process created (and so owns) it."""
    if configured:
        directory = Path(configured).expanduser()
        directory.mkdir(parents=True, exist_ok=True)
        _remove_stale_uploads(directory)
        return directory, False
    return Path(tempfile.mkdtemp(prefix="polder-document-tools-")), True


class _AppState:
    settings: DocumentToolsSettings | None = None
    catalog: Catalog | None = None
    # Ids of the offered tools (the enabledTools setting), checked against the registry.
    enabled_tools: tuple[str, ...] = ()
    store: queue_mod.JobStore | None = None
    upload_dir: Path | None = None
    owns_upload_dir: bool = False
    worker_task: asyncio.Task[None] | None = None
    janitor_task: asyncio.Task[None] | None = None
    # The per-run bearer token (auth.ENV_TOKEN), read at startup. None = refuse every
    # protected route.
    token: str | None = None


state = _AppState()


async def _run_tool(job: queue_mod.Job) -> dict[str, Any]:
    """Worker callback: dispatch to the registered tool by id."""
    tool = tools_mod.get_tool(job.tool_id)
    if tool is None:
        raise RuntimeError(f"tool_not_registered:{job.tool_id}")

    started = time.monotonic()
    payload = await asyncio.to_thread(tool.run, job.saved_path, job.options)
    duration_ms = int((time.monotonic() - started) * 1000)
    logger.info(
        "tool_run_done",
        extra={
            "job_id": job.id,
            "tool_id": job.tool_id,
            "duration_ms": duration_ms,
            "file_sha256": job.file_sha256,
            "file_size_bytes": job.file_size_bytes,
        },
    )
    return payload


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    state.settings = settings
    # Fail at startup, not on the first request, if a tool lacks texts in the catalog or the
    # configuration names a tool that does not exist.
    state.catalog = load_catalog(CATALOG_PACKAGE, settings.language)
    tools_mod.list_tools(state.catalog)
    state.enabled_tools = tuple(tools_mod.resolve_enabled(settings.enabled_tools))
    state.store = queue_mod.JobStore()
    state.upload_dir, state.owns_upload_dir = _prepare_upload_dir(settings.upload_dir)
    loop = asyncio.get_running_loop()
    state.worker_task = loop.create_task(queue_mod.worker_loop(state.store, _run_tool, logger))
    state.janitor_task = loop.create_task(
        queue_mod.janitor_loop(
            state.store,
            settings.job_retention_minutes,
            settings.janitor_interval_seconds,
            logger,
        )
    )
    state.token = auth_mod.read_token()
    # A child process such as Tesseract must not inherit the token.
    os.environ.pop(auth_mod.ENV_TOKEN, None)
    if state.token is None:
        logger.warning(
            "%s is unset or not a valid token: every route except /healthz is refused until "
            "it is set",
            auth_mod.ENV_TOKEN,
        )
    logger.info(
        "service_ready",
        extra={
            "service": SERVICE_NAME,
            "version": __version__,
            "language": settings.language,
            "tools": list(state.enabled_tools),
        },
    )
    try:
        yield
    finally:
        state.token = None
        state.enabled_tools = ()
        tasks = [task for task in (state.worker_task, state.janitor_task) if task is not None]
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        if state.upload_dir is not None:
            if state.owns_upload_dir:
                shutil.rmtree(state.upload_dir, ignore_errors=True)
            else:
                _remove_stale_uploads(state.upload_dir)


app = FastAPI(title="Polder document-tools service", version=__version__, lifespan=lifespan)
# Deny by default: every route but /healthz (the API docs and the OpenAPI schema included) needs
# the bearer token, checked before a request body is read.
app.add_middleware(auth_mod.BearerTokenMiddleware, token=lambda: state.token)


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@app.get("/healthz", response_model=HealthResponse)
def healthz() -> HealthResponse:
    return HealthResponse(status="ok", service=SERVICE_NAME, version=__version__)


# exclude_none: a result field carries ``columns`` only when it is a table.
@app.get(
    "/tools",
    response_model=DocumentToolsRegistryResponse,
    response_model_by_alias=True,
    response_model_exclude_none=True,
)
def get_tools() -> DocumentToolsRegistryResponse:
    catalog = state.catalog
    if catalog is None:
        raise HTTPException(status_code=503, detail="service starting")
    return DocumentToolsRegistryResponse(tools=tools_mod.list_tools(catalog, state.enabled_tools))


def _parse_options(options: str | None) -> dict[str, Any]:
    if not options:
        return {}
    try:
        parsed = json.loads(options)
    except json.JSONDecodeError as exc:
        raise HTTPException(
            status_code=422, detail=f"options is not valid JSON: {exc.msg}"
        ) from exc
    if not isinstance(parsed, dict):
        raise HTTPException(status_code=422, detail="options must be a JSON object")
    return parsed


@app.post("/extract", response_model=DocumentExtractResponse, response_model_by_alias=True)
async def post_extract(
    http_request: Request,
    file: Annotated[UploadFile, File()],
    tool_id: Annotated[str, Form()],
    options: Annotated[str | None, Form()] = None,
) -> DocumentExtractResponse:
    request_id = http_request.headers.get("X-Request-ID") or str(uuid.uuid4())
    settings = state.settings or get_settings()
    store = state.store
    upload_dir = state.upload_dir
    if store is None or upload_dir is None:
        raise HTTPException(status_code=503, detail="service starting")

    if not file or not file.filename:
        raise HTTPException(status_code=422, detail="file is required")

    # The tool must exist and be enabled before anything touches the disk.
    tool = tools_mod.get_tool(tool_id, state.enabled_tools)
    if tool is None:
        raise HTTPException(status_code=404, detail=f"unknown tool_id: {tool_id}")

    # The declared MIME type must be allowed.
    declared_mime = (file.content_type or "").lower().strip()
    if declared_mime not in {m.lower() for m in settings.allowed_mime_types}:
        raise HTTPException(
            status_code=415,
            detail=f"declared MIME '{declared_mime}' is not allowed",
        )

    options_dict = _parse_options(options)

    # Stream the upload to disk under a UUID name and fail fast on the size cap, so a huge
    # upload cannot exhaust memory.
    job_id = queue_mod.new_job_id()
    saved_path = upload_dir / f"{job_id}.bin"
    upload_dir.mkdir(parents=True, exist_ok=True)

    max_bytes = settings.max_file_size_bytes
    head_bytes = b""
    head_target = magic_head_size()
    written = 0
    chunk_size = 64 * 1024

    try:
        with saved_path.open("wb") as out:
            while True:
                chunk = await file.read(chunk_size)
                if not chunk:
                    break
                written += len(chunk)
                if written > max_bytes:
                    raise HTTPException(status_code=413, detail="file exceeds maxFileSizeMb")
                if len(head_bytes) < head_target:
                    head_bytes += chunk[: head_target - len(head_bytes)]
                out.write(chunk)
    except HTTPException:
        saved_path.unlink(missing_ok=True)
        raise
    finally:
        await file.close()

    # Final size check (defense in depth).
    actual_size = saved_path.stat().st_size
    if actual_size > max_bytes:
        saved_path.unlink(missing_ok=True)
        raise HTTPException(status_code=413, detail="file exceeds maxFileSizeMb")

    # Sniff the magic bytes: the declared MIME type alone is not trustworthy.
    if not magic_bytes_check(head_bytes, declared_mime):
        saved_path.unlink(missing_ok=True)
        raise HTTPException(status_code=415, detail="file content does not match declared MIME")

    # SHA-256 of the persisted bytes (the source of truth), for audit.
    digest = sha256_hex(saved_path.read_bytes())

    job = queue_mod.Job(
        id=job_id,
        tool_id=tool_id,
        saved_path=saved_path,
        file_sha256=digest,
        file_size_bytes=actual_size,
        options=options_dict,
    )
    position = await store.submit(job)

    logger.info(
        "extract_queued",
        extra={
            "request_id": request_id,
            "job_id": job_id,
            "tool_id": tool_id,
            "file_size_bytes": actual_size,
            "file_sha256": digest,
            "filename_redacted": safe_log_filename(file.filename),
            "queue_size": store.queue_size(),
            "position": position,
        },
    )

    return DocumentExtractResponse(
        job_id=job_id,
        tool_id=tool_id,
        status=job.status,
        position=position,
        queue_size=store.queue_size(),
        message=f"Queued. Use GET /jobs/{job_id} to poll status.",
    )


def _result_for(job: queue_mod.Job) -> DocumentToolResult | None:
    """Map the tool's raw result onto the wire model."""
    raw = job.result
    if not raw:
        return None
    return DocumentToolResult(
        tool_id=job.tool_id,
        best_confidence=float(raw.get("best_confidence", 0.0)),
        evidence=[
            DocumentEvidence(
                page=int(e.get("page", 1)),
                confidence=float(e.get("confidence", 0.0)),
                snippet=str(e.get("snippet", "")),
            )
            for e in (raw.get("evidence") or [])
        ],
        extraction_version=int(raw.get("extraction_version", 1)),
        payload=dict(raw.get("payload") or {}),
    )


@app.get("/jobs/{job_id}", response_model=DocumentJobStatus, response_model_by_alias=True)
async def get_job(job_id: str) -> DocumentJobStatus:
    store = state.store
    if store is None:
        raise HTTPException(status_code=503, detail="service starting")

    job = store.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="job not found")

    return DocumentJobStatus(
        job_id=job.id,
        tool_id=job.tool_id,
        status=job.status,
        file_sha256=job.file_sha256,
        file_size_bytes=job.file_size_bytes,
        created_at=int(job.created_at * 1000),
        started_at=int(job.started_at * 1000) if job.started_at else None,
        finished_at=int(job.finished_at * 1000) if job.finished_at else None,
        queue_seconds=job.queue_seconds,
        run_seconds=job.run_seconds,
        total_seconds=job.total_seconds,
        position=store.position(job.id) if job.status == "queued" else 0,
        queue_size=store.queue_size(),
        is_busy=store.current_job_id is not None,
        result=_result_for(job),
        error=job.error,
    )
