"""The /projects routes of the filesystem agent: the agent side of the projects contract.

Only the API gateway calls these routes, over loopback, with the per-run bearer token in
``POLDER_FILESYSTEM_PROJECTS_TOKEN`` (checked by :class:`polder_sdk.bearer.BearerTokenMiddleware`
before a body is read; without a configured token, or with ``projects.enabled: false``, every
route answers ``503 {"detail": "projects_unavailable"}``).

    GET    /projects/status                        available, limits, calculate
    GET    /projects                               project ids with a directory
    PUT    /projects/{pid}/documents/{did}?ext=&max_bytes=
                                                   raw file body -> 202 queued
    GET    /projects/{pid}/documents               status and error code per document
    DELETE /projects/{pid}/documents/{did}         out of search at once, compaction queued
    DELETE /projects/{pid}                         jobs cancelled, directory removed
    POST   /projects/{pid}/search                  {"query", "topK"} -> hits of that project
    POST   /projects/{pid}/calculate               {"question", "language", "documentIds",
                                                    "ordered", "periods"} -> NDJSON events

Every id must be a lowercase UUIDv4; anything else is a 404 before the disk is touched. An
upload streams to ``files/<did>.<ext>.part`` under the size cap, must pass the parsers' own
content sniff for its extension, and only then becomes ``files/<did>.<ext>``. The size cap is
``max_bytes`` when the gateway sends it (its ``projects.maxFileSizeMb`` setting, at most
PROJECT_MAX_FILE_SIZE_MB_CEILING; above that, 422), else ``projects.max_file_size_mb``: one
setting in Administration drives both, whatever config.yaml still holds from first setup.
Mutations of one project (upload, document deletion, project deletion) run one at a time; reads
open short-lived connections that never create a project.

After every ingest job the service counts a failed one against the documents it was working on
(``projects.max_attempts``, then ``failed``), runs the project again when documents are left,
and deletes images a killed job left behind; the start-up recovery does the same clean-up.

Calculations (#319, :mod:`polder_agent_filesystem.projects.calculation`) answer
``application/x-ndjson``, one JSON object per line: ``{"type": "request", "request": {...}}``
once the question is understood, ``{"type": "progress", "done", "total"}`` after each document,
then one ``{"type": "result", ...}`` or ``{"type": "error", "code"}``. Before the stream starts:
404 for an invalid project or document id or a project without a database, 409
``calculation_unavailable`` while calculations are off (``projects.calculation.enabled: false``,
or no loopback model URL), 422 ``invalid_request`` for a malformed body, 429
``calculation_busy`` (with ``Retry-After``) while ``max_concurrent`` calculations run. More than
``max_documents`` ids is a 200 stream with only a result refusing ``too_many_documents``.

Logs carry ids, sizes and sha256 digests; never text, and the agent never knows a display name.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import sqlite3
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any, Literal

from fastapi import APIRouter, FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.requests import ClientDisconnect
from starlette.types import Receive, Scope, Send

from polder_agent_filesystem.config import PROJECT_MAX_FILE_SIZE_MB_CEILING, Settings
from polder_agent_filesystem.processor.parser_registry import sniff_matches_extension
from polder_agent_filesystem.projects import (
    ENV_TOKEN,
    STATUS_INDEXING,
    STATUS_PARSING,
    STATUS_QUEUED,
    is_valid_id,
)
from polder_agent_filesystem.projects.calculation.periods import PeriodKey
from polder_agent_filesystem.projects.calculation.service import (
    BUSY_DETAIL,
    CalculationService,
    Event,
)
from polder_agent_filesystem.projects.calculation.service import (
    UNAVAILABLE_DETAIL as CALCULATION_UNAVAILABLE_DETAIL,
)
from polder_agent_filesystem.projects.jobs import JobEnv, JobRunner, ProjectJobQueue
from polder_agent_filesystem.projects.search import search_project
from polder_agent_filesystem.projects.store import (
    InvalidIdError,
    ProjectPaths,
    ProjectStore,
    open_project_db,
    remove_file,
    remove_media_files,
)
from polder_agent_filesystem.rag import search as search_mod

logger = logging.getLogger("filesystem.projects.api")

#: Detail of every 503 while projects cannot be served (see the module docstring).
UNAVAILABLE_DETAIL = "projects_unavailable"
#: Path prefix the bearer token protects.
PATH_PREFIX = "/projects"
#: The highest ``max_bytes`` an upload may name.
MAX_BYTES_CEILING = PROJECT_MAX_FILE_SIZE_MB_CEILING * 1024 * 1024
#: ``Retry-After`` of a 429 ``calculation_busy``, in seconds. How long the running calculation
#: still takes is not known; most are done well within ``projects.calculation.time_limit_s``.
CALCULATION_RETRY_AFTER_S = 10


class _UploadRefused(Exception):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


class _ProjectLock:
    """One project's mutation lock and how many requests hold or wait for it."""

    __slots__ = ("lock", "users")

    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.users = 0


class SearchBody(BaseModel):
    """Body of POST /projects/{pid}/search."""

    model_config = ConfigDict(populate_by_name=True)

    query: str = Field(min_length=1)
    top_k: int = Field(default=5, ge=1, le=50, alias="topK")


class PeriodKeyBody(BaseModel):
    """One document's period key: ``date`` (year, month, day or 0) or a period word's."""

    model_config = ConfigDict(extra="forbid")

    kind: str = Field(pattern=r"^(?:date|(?:period|week|quarter|month):(?:year|none))$")
    parts: list[int] = Field(min_length=2, max_length=3)


class CalculateBody(BaseModel):
    """Body of POST /projects/{pid}/calculate (ids are checked with is_valid_id afterwards)."""

    model_config = ConfigDict(populate_by_name=True)

    question: str = Field(min_length=1, max_length=4000)
    language: Literal["en", "nl"] = "en"
    # A sanity bound on the body only: max_documents refuses far fewer in the stream.
    document_ids: list[str] = Field(min_length=1, max_length=10_000, alias="documentIds")
    # The gateway sorted the documents by the period or date in their names: "change" may go
    # from the first to the last. False (the default) leaves "change" out.
    ordered: bool = False
    # Per document, in the order of documentIds, the period or date the gateway read from its
    # name (calculation-order.ts periodKey), or null: what a selection of periods compares
    # (#353). Absent: no document's period can be told. Never a name (ADR 0017).
    periods: list[PeriodKeyBody | None] | None = Field(default=None, max_length=10_000)


#: Media type of the calculation stream.
NDJSON = "application/x-ndjson"


async def _ndjson(events: AsyncIterator[Event]) -> AsyncIterator[bytes]:
    async for event in events:
        yield (json.dumps(event, ensure_ascii=False) + "\n").encode("utf-8")


class _ReleasingStream(StreamingResponse):
    """A streaming response that calls ``release`` once it ends, however it ends.

    The generator's own ``finally`` does not run when the response fails before the first
    chunk is asked for; this does.
    """

    def __init__(self, content: AsyncIterator[bytes], release: Callable[[], None]) -> None:
        super().__init__(content, media_type=NDJSON)
        self._release = release

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._release()


class ProjectsService:
    """State behind the /projects routes: the store, the job queue, per-project locks."""

    def __init__(
        self,
        settings: Settings,
        token: str | None,
        *,
        runner: JobRunner | None = None,
        ingest_args: tuple[str, ...] = (),
        job_env: JobEnv | None = None,
        report_state: bool = True,
        kill_job_tree: bool = False,
    ) -> None:
        """``report_state`` False leaves the log lines about the token to the main service.

        ``kill_job_tree`` ends a killed ingest job's child processes on Windows too; on Linux
        and macOS every job queue does (``projects/jobs.py``).
        """
        self.settings = settings
        self.config = settings.projects
        self.store = ProjectStore(self.config)
        self.token = token if self.config.enabled else None
        self.queue = ProjectJobQueue(
            self.config.max_concurrent_jobs,
            config_path=settings.source_path or None,
            drop_env=(ENV_TOKEN,),
            runner=runner,
            timeout_s=self.config.job_timeout_s,
            job_size=self.pending_documents,
            after_job=self.after_job,
            extra_args=ingest_args,
            job_env=job_env,
            kill_tree=kill_job_tree,
        )
        self._locks: dict[str, _ProjectLock] = {}
        self.calculation = CalculationService(settings)
        if not report_state:
            pass
        elif not self.config.enabled:
            logger.info("Projects are switched off (projects.enabled: false)")
        elif token is None:
            logger.warning(
                "%s is unset or not a valid token: the /projects routes answer 503 until it is set",
                ENV_TOKEN,
            )

    @property
    def available(self) -> bool:
        return self.token is not None

    def active_token(self) -> str | None:
        """The bearer token the middleware expects; None while projects are unavailable."""
        return self.token

    @asynccontextmanager
    async def lock(self, project_id: str) -> AsyncIterator[None]:
        """Hold the project's mutation lock; the entry goes once nobody holds or awaits it."""
        entry = self._locks.get(project_id)
        if entry is None:
            entry = self._locks[project_id] = _ProjectLock()
        entry.users += 1
        try:
            async with entry.lock:
                yield
        finally:
            entry.users -= 1
            if entry.users == 0 and self._locks.get(project_id) is entry:
                del self._locks[project_id]

    # --- lifecycle ---

    @asynccontextmanager
    async def lifespan(self, _app: FastAPI) -> AsyncIterator[None]:
        await self.startup()
        try:
            yield
        finally:
            await self.shutdown()

    async def startup(self) -> None:
        """Recover from a crash and start the job queue (only while projects are available).

        Without a token nothing project-related touches the disk: not even the directory scan.
        """
        if not self.available:
            return
        pending = await asyncio.to_thread(self._recover)
        self.queue.start()
        for project_id in pending:
            self.queue.request(project_id)
        if pending:
            logger.info("Projects: %d project(s) with pending documents queued", len(pending))

    async def shutdown(self) -> None:
        # Together: each ends parse processes, and both wait for them. One that fails does not
        # cut the other's wait short.
        outcomes = await asyncio.gather(
            self.queue.stop(), self.calculation.stop(), return_exceptions=True
        )
        for name, outcome in zip(("job queue", "calculations"), outcomes, strict=True):
            if isinstance(outcome, BaseException):
                logger.error(
                    "Projects: stopping the %s failed (%s)",
                    name,
                    type(outcome).__name__,
                    exc_info=outcome,
                )

    def pending_documents(self, project_id: str) -> int:
        """The queue's ``job_size``: documents a job will work on (1 when it cannot tell)."""
        try:
            with open_project_db(self.store.paths(project_id).db_path, create=False) as db:
                return db.pending_document_count()
        except (sqlite3.Error, InvalidIdError):
            return 1

    async def after_job(self, project_id: str, failed: bool) -> None:
        """The queue's ``after_job`` hook: settle the job, and run it again if that is useful."""
        if await asyncio.to_thread(self._settle_job, project_id, failed):
            self.queue.request(project_id)

    def _settle_job(self, project_id: str, failed: bool) -> bool:
        """Count a failed job, delete stray images; True when the project should run again.

        Runs while the job still counts as running, so no other job writes images meanwhile.
        Another run follows a failure only when it counted against at least one document: each
        such run brings a document closer to ``projects.max_attempts``, so the retries end.
        """
        paths = self.store.paths(project_id)
        counted = gave_up = 0
        try:
            with open_project_db(paths.db_path, create=False) as db:
                if failed:
                    counted, gave_up = db.record_failed_job(self.config.max_attempts)
                media = db.media_ids()
                has_work = db.has_pending_work()
        except sqlite3.Error:
            return False  # the project is gone (or being removed)
        strays = self.store.remove_stray_media(paths, media)
        if failed or strays:
            logger.info(
                "Project %s: job settled: %d document(s) counted, %d failed for good, "
                "%d stray image file(s) removed",
                project_id,
                counted,
                gave_up,
                strays,
            )
        return failed and counted > 0 and has_work

    def _recover(self) -> list[str]:
        """Sweep leftovers, queue interrupted documents again; returns projects with work."""
        self.store.sweep_tombstones()
        pending: list[str] = []
        for project_id in self.store.list_ids():
            paths = self.store.paths(project_id)
            try:
                with open_project_db(paths.db_path, create=False) as db:
                    requeued = db.requeue_interrupted()
                    known = db.document_ids()
                    media = db.media_ids()
                    has_work = db.has_pending_work()
            except sqlite3.Error:
                logger.warning("Project %s: database unreadable, skipped at start", project_id)
                continue
            strays = self.store.remove_strays(paths, known)
            stray_media = self.store.remove_stray_media(paths, media)
            if requeued or strays or stray_media:
                logger.info(
                    "Project %s: %d interrupted document(s) queued again, %d stray file(s) and "
                    "%d stray image file(s) removed",
                    project_id,
                    requeued,
                    strays,
                    stray_media,
                )
            if has_work:
                pending.append(project_id)
        return pending

    # --- helpers for the routes ---

    def paths_or_404(self, project_id: str) -> ProjectPaths:
        try:
            return self.store.paths(project_id)
        except InvalidIdError:
            raise HTTPException(status_code=404, detail="not_found") from None

    async def store_upload(
        self, paths: ProjectPaths, document_id: str, extension: str, request: Request, cap: int
    ) -> dict[str, Any]:
        """Stream, check and register one upload (the caller holds the project's lock)."""
        final = paths.file_path(document_id, extension)
        part = paths.part_path(document_id, extension)

        def prepare() -> bool:
            # The first upload creates the project: its directory and database.
            with open_project_db(paths.db_path, create=True) as db:
                if db.get_document(document_id) is not None:
                    return False
            paths.files_dir.mkdir(parents=True, exist_ok=True)
            return not any(paths.files_dir.glob(f"{document_id}.*"))

        if not await asyncio.to_thread(prepare):
            raise _UploadRefused(409, "exists")

        digest = hashlib.sha256()
        size = 0
        handle = await asyncio.to_thread(open, part, "xb")
        try:
            try:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > cap:
                        raise _UploadRefused(413, "too_large")
                    digest.update(chunk)
                    await asyncio.to_thread(handle.write, chunk)
            finally:
                await asyncio.to_thread(handle.close)
            declared = int(request.headers.get("content-length", "-1"))
            if size != declared:
                raise _UploadRefused(400, "length_mismatch")
            if not await asyncio.to_thread(sniff_matches_extension, part, extension):
                raise _UploadRefused(415, "content_mismatch")
            await asyncio.to_thread(os.replace, part, final)
        except ClientDisconnect:
            await asyncio.to_thread(remove_file, part)
            raise _UploadRefused(400, "incomplete") from None
        except BaseException:
            await asyncio.to_thread(remove_file, part)
            raise

        sha256 = digest.hexdigest()

        def register() -> bool:
            try:
                with open_project_db(paths.db_path, create=False) as db:
                    db.add_document(document_id, extension, size, sha256, cap)
                return True
            except sqlite3.IntegrityError:
                return False

        try:
            registered = await asyncio.to_thread(register)
        except BaseException:
            await asyncio.to_thread(remove_file, final)
            raise
        if not registered:
            await asyncio.to_thread(remove_file, final)
            raise _UploadRefused(409, "exists")

        logger.info(
            "Project %s: document %s stored (%d bytes, sha256 %s)",
            paths.project_id,
            document_id,
            size,
            sha256,
        )
        self.queue.request(paths.project_id)
        return {"id": document_id, "status": STATUS_QUEUED, "sha256": sha256, "sizeBytes": size}

    def delete_document_files(self, paths: ProjectPaths, document_id: str) -> bool:
        """Delete one document: rows first (out of search at once), then file and images."""
        try:
            with open_project_db(paths.db_path, create=False) as db:
                doc = db.get_document(document_id)
                if doc is None:
                    return False
                deleted, orphans = db.delete_document(document_id)
        except sqlite3.OperationalError:
            return False
        if not deleted:
            return False
        try:
            remove_file(paths.file_path(document_id, doc["extension"]))
            remove_file(paths.part_path(document_id, doc["extension"]))
        except (OSError, InvalidIdError):
            logger.warning(
                "Project %s: file of document %s not removed yet; removed at the next start",
                paths.project_id,
                document_id,
            )
        remove_media_files(paths.media_dir, orphans)
        return True

    def remove_project(self, paths: ProjectPaths) -> int:
        """Remove a project directory; returns how many documents it held (0 when none)."""
        if not paths.root.exists():
            return 0
        count = 0
        with (
            contextlib.suppress(sqlite3.Error),
            open_project_db(paths.db_path, create=False) as db,
        ):
            count = db.document_count()
        search_mod.evict_shards_under(paths.root)
        self.store.remove(paths.project_id)
        return count


def build_router(service: ProjectsService) -> APIRouter:
    """The /projects routes, bound to ``service``."""
    router = APIRouter(prefix=PATH_PREFIX)
    config = service.config

    def _document_id_or_404(document_id: str) -> None:
        if not is_valid_id(document_id):
            raise HTTPException(status_code=404, detail="not_found")

    @router.get("/status")
    def projects_status() -> dict[str, Any]:
        return {
            "available": True,
            "maxFileSizeMb": config.max_file_size_mb,
            "allowedExtensions": list(config.allowed_extensions),
            "calculate": service.calculation.available,
        }

    @router.get("")
    def list_projects() -> dict[str, Any]:
        return {"projects": service.store.list_ids()}

    @router.put("/{project_id}/documents/{document_id}", status_code=202)
    async def put_document(
        project_id: str,
        document_id: str,
        request: Request,
        ext: str = Query(default=""),
        max_bytes: int | None = Query(default=None, ge=1, le=MAX_BYTES_CEILING),
    ) -> JSONResponse:
        paths = service.paths_or_404(project_id)
        _document_id_or_404(document_id)
        if ext not in config.allowed_extensions:
            raise HTTPException(status_code=415, detail="type_not_allowed")
        length = request.headers.get("content-length", "")
        if not length.isdigit():
            raise HTTPException(status_code=411, detail="length_required")
        cap = max_bytes if max_bytes is not None else config.max_file_size_mb * 1024 * 1024
        if int(length) > cap:
            raise HTTPException(status_code=413, detail="too_large")
        async with service.lock(project_id):
            try:
                body = await service.store_upload(paths, document_id, ext, request, cap)
            except _UploadRefused as refused:
                logger.info(
                    "Project %s: upload of document %s refused: %s",
                    project_id,
                    document_id,
                    refused.detail,
                )
                raise HTTPException(status_code=refused.status, detail=refused.detail) from None
        return JSONResponse(status_code=202, content=body)

    @router.get("/{project_id}/documents")
    async def list_documents(project_id: str) -> dict[str, Any]:
        paths = service.paths_or_404(project_id)

        def read() -> list[dict[str, Any]]:
            try:
                with open_project_db(paths.db_path, create=False) as db:
                    return db.list_documents()
            except sqlite3.OperationalError:
                return []

        return {"documents": await asyncio.to_thread(read)}

    @router.delete("/{project_id}/documents/{document_id}")
    async def delete_document(project_id: str, document_id: str) -> dict[str, Any]:
        paths = service.paths_or_404(project_id)
        _document_id_or_404(document_id)
        async with service.lock(project_id):

            def status_of() -> str | None:
                try:
                    with open_project_db(paths.db_path, create=False) as db:
                        doc = db.get_document(document_id)
                except sqlite3.OperationalError:
                    return None
                return None if doc is None else str(doc["status"])

            status = await asyncio.to_thread(status_of)
            if status is None:
                raise HTTPException(status_code=404, detail="not_found")
            if status in (STATUS_PARSING, STATUS_INDEXING) and service.queue.is_running(project_id):
                # The job may hold this very file open (Windows cannot delete it then).
                await service.queue.cancel(project_id)
            deleted = await asyncio.to_thread(service.delete_document_files, paths, document_id)
            if not deleted:
                raise HTTPException(status_code=404, detail="not_found")
            service.queue.request(project_id)  # compaction, and whatever the cancel interrupted
        logger.info("Project %s: document %s deleted", project_id, document_id)
        return {"id": document_id, "deleted": True}

    @router.delete("/{project_id}")
    async def delete_project(project_id: str) -> dict[str, Any]:
        paths = service.paths_or_404(project_id)
        async with service.lock(project_id):
            await service.queue.cancel(project_id)
            try:
                count = await asyncio.to_thread(service.remove_project, paths)
            except OSError:
                logger.warning("Project %s: directory still in use, nothing removed", project_id)
                raise HTTPException(status_code=503, detail="busy") from None
        logger.info("Project %s: deleted with %d document(s)", project_id, count)
        return {"id": project_id, "deletedDocuments": count}

    @router.post("/{project_id}/search")
    async def search(project_id: str, request: Request) -> dict[str, Any]:
        # The id is checked before the body is even parsed (the contract's order).
        service.paths_or_404(project_id)
        try:
            body = SearchBody.model_validate(await request.json())
        except (ValueError, ValidationError):
            raise HTTPException(status_code=422, detail="invalid_request") from None
        try:
            hits = await asyncio.to_thread(
                search_project, service.settings, project_id, body.query, body.top_k
            )
        except Exception as exc:
            logger.warning("Project %s: search failed (%s)", project_id, type(exc).__name__)
            raise HTTPException(status_code=503, detail="search_unavailable") from None
        return {"hits": hits}

    @router.post("/{project_id}/calculate")
    async def calculate(project_id: str, request: Request) -> StreamingResponse:
        paths = service.paths_or_404(project_id)
        calculation = service.calculation
        if not calculation.available:
            raise HTTPException(status_code=409, detail=CALCULATION_UNAVAILABLE_DETAIL)
        try:
            body = CalculateBody.model_validate(await request.json())
        except (ValueError, ValidationError):
            raise HTTPException(status_code=422, detail="invalid_request") from None
        if not body.question.strip():
            raise HTTPException(status_code=422, detail="invalid_request")
        for document_id in body.document_ids:
            _document_id_or_404(document_id)
        if len(set(body.document_ids)) != len(body.document_ids):
            raise HTTPException(status_code=422, detail="invalid_request")
        if body.periods is not None and len(body.periods) != len(body.document_ids):
            raise HTTPException(status_code=422, detail="invalid_request")
        periods = (
            [
                PeriodKey(key.kind, tuple(key.parts)) if key is not None else None
                for key in body.periods
            ]
            if body.periods is not None
            else None
        )
        if not await asyncio.to_thread(paths.db_path.is_file):
            raise HTTPException(status_code=404, detail="not_found")
        refusal = calculation.too_many(body.document_ids)
        if refusal is not None:
            logger.info(
                "Project %s: calculation over %d document(s) refused: too many",
                project_id,
                len(body.document_ids),
            )

            refused: Event = refusal

            async def once() -> AsyncIterator[Event]:
                yield refused

            return StreamingResponse(_ndjson(once()), media_type=NDJSON)
        slot = calculation.reserve()
        if slot is None:
            raise HTTPException(
                status_code=429,
                detail=BUSY_DETAIL,
                headers={"Retry-After": str(CALCULATION_RETRY_AFTER_S)},
            )
        events = calculation.run(
            paths,
            body.question,
            body.language,
            body.document_ids,
            request.is_disconnected,
            ordered=body.ordered,
            periods=periods,
        )
        return _ReleasingStream(_ndjson(events), slot.release)

    return router
