"""The /uploads routes of the filesystem agent: uploads into the shared documents folder.

Only the API gateway calls these routes, over loopback, with the per-run projects bearer token
(``POLDER_FILESYSTEM_PROJECTS_TOKEN``, checked by :class:`polder_sdk.bearer.BearerTokenMiddleware`
before a body is read). They depend on projects: without a token, or with ``projects.enabled:
false``, every route answers ``503 {"detail": "projects_unavailable"}`` (ADR 0020).

    PUT    /uploads/{id}?ext=&max_bytes=   raw file body; header X-Polder-Upload-Name: the
                                           client's file name, percent-encoded UTF-8
                                           -> 202 {id, status: waiting, storedName, sha256,
                                                   sizeBytes}
    GET    /uploads/{id}                   -> {id, status, errorCode, storedName, sizeBytes,
                                               index: {phase, filesDone, filesTotal}}
    DELETE /uploads/{id}                   -> {id, deleted: true, fileRemoved}; 409 ``changed``
                                              when the file no longer has the uploaded content

A body shorter than ``parsers.min_file_size_bytes`` is refused before it is read
(``422 too_small``): the scanner skips such a file, so it would never be indexed.

A documents folder that cannot take the file answers ``409 target_unavailable``, before the body
is read and again at the write; a root on a network share (refused by design on Windows, see
:mod:`.store`) answers ``409 remote_root`` instead, so the gateway can say that the refusal is
permanent.

A write that fails on the disk (no space, no permission, a path too long) answers
``write_failed``: 507 when the disk or the quota is full (ENOSPC, EDQUOT), else 409. This holds
for the staging file too. Only the errno name is logged, never the path.

The id is a lowercase UUIDv4 the gateway generated; anything else is a 404 before the disk is
touched. The name travels in a header, not in the query, so the server's access log never shows
it. An upload streams to ``<uploads.dir>/staging/<id>.part`` under the size cap (``max_bytes``,
else ``projects.max_file_size_mb``), must pass the parsers' content sniff for its extension, and
only then is copied into the documents folder (:mod:`.store`) under a generated name
(:mod:`.names`). The extension must be allowed for projects (``projects.allowed_extensions``)
and enabled for the pipeline (``parsers.extensions``), or the file would never be indexed.

After the write the agent asks the scheduler for a pipeline run (a follow-up run when one is
going). Status, by the file's row in the pipeline database (``files``, matched by absolute path)
and the run rows:

- ``ready``: the row has the uploaded content, is active, and its text is in the index;
- ``failed``: the row says oversized (``too_large``), unsupported (``unsupported_type``) or
  failed (``parse_failed``); the file is gone (``file_missing``); or a run that started after
  the upload ended without recording the file (``index_failed``: excluded by a pattern, below
  ``parsers.min_file_size_bytes``, or the run failed);
- ``indexing``: a run that started after the upload is going, or the row waits for the index
  rebuild of a run that is going;
- ``waiting``: anything else (no run since the upload yet, or a parsed file whose index rebuild
  has not run: ``research.auto_rebuild_index_after_pipeline: false``).

Logs carry upload ids, sizes and sha256 digests; the stored name only at DEBUG level.
"""

from __future__ import annotations

import asyncio
import errno
import hashlib
import logging
import os
import sqlite3
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import unquote

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from starlette.requests import ClientDisconnect

from polder_agent_filesystem.config import PROJECT_MAX_FILE_SIZE_MB_CEILING, Settings
from polder_agent_filesystem.pipeline.progress import index_status
from polder_agent_filesystem.processor.parser_registry import sniff_matches_extension
from polder_agent_filesystem.projects import (
    ERROR_FILE_MISSING,
    ERROR_INDEX_FAILED,
    ERROR_PARSE_FAILED,
    ERROR_TOO_LARGE,
    ERROR_UNSUPPORTED_TYPE,
    STATUS_FAILED,
    STATUS_INDEXING,
    STATUS_READY,
    is_valid_id,
)
from polder_agent_filesystem.storage.database import Database
from polder_agent_filesystem.uploads.names import stored_stem
from polder_agent_filesystem.uploads.store import (
    FileChanged,
    NoFreeName,
    TargetUnavailable,
    UploadRecords,
    abspath_of,
    now_iso,
    remove_unchanged,
    resolve_target,
    writable_folder,
    write_exclusive,
)
from polder_sdk.runfile import pid_alive

logger = logging.getLogger("filesystem.uploads.api")

#: Path prefix the bearer token protects.
PATH_PREFIX = "/uploads"
#: Header with the client's file name, percent-encoded UTF-8 (a suggestion only).
NAME_HEADER = "x-polder-upload-name"
#: The highest ``max_bytes`` an upload may name.
MAX_BYTES_CEILING = PROJECT_MAX_FILE_SIZE_MB_CEILING * 1024 * 1024
#: Status of an upload no run has picked up yet (shared-types UPLOAD_STATUSES).
STATUS_WAITING = "waiting"

#: errno values of a full disk or quota: ``write_failed`` answers 507 Insufficient Storage.
_DISK_FULL_ERRNOS = frozenset({errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC)})

#: ``files.status`` of a failed row -> the upload's error code.
_FAILED_ROW_CODES = {
    "oversized": ERROR_TOO_LARGE,
    "unsupported": ERROR_UNSUPPORTED_TYPE,
    "error": ERROR_PARSE_FAILED,
}


#: ``TargetUnavailable`` reasons answered as their own 409 detail: refused by design, not for now.
_PERMANENT_REFUSALS = frozenset({"remote_root"})


def _target_refusal(reason: str) -> str:
    """The 409 detail of a folder refusal: a permanent reason as is, else ``target_unavailable``."""
    return reason if reason in _PERMANENT_REFUSALS else "target_unavailable"


class RunRequester(Protocol):
    """What the upload route needs of the scheduler."""

    def request_run(self) -> str: ...


class _Refused(Exception):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


def _write_failed(upload_id: str, exc: OSError, where: str) -> _Refused:
    """The ``write_failed`` refusal of a disk error: 507 when the disk or quota is full, else 409.

    No traceback and no exception text: both would name the path. The errno name says enough.
    """
    code = errno.errorcode.get(exc.errno or 0, "unknown")
    logger.warning("Upload %s: the write to the %s failed (%s)", upload_id, where, code)
    return _Refused(507 if exc.errno in _DISK_FULL_ERRNOS else 409, "write_failed")


def _unlink_quietly(path: Path) -> None:
    """Remove a staging file; a failure is not worth a second error (the next start clears it)."""
    try:
        path.unlink(missing_ok=True)
    except OSError:
        logger.debug("A staging file could not be removed")


class UploadsService:
    """State behind the /uploads routes: the records, the write lock, the run trigger."""

    def __init__(
        self,
        settings: Settings,
        db: Database,
        *,
        available: bool,
        scheduler: RunRequester | None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.available = available
        self.scheduler = scheduler
        self.records = UploadRecords(settings.uploads.dir)
        # One write at a time: the name choice, the copy and the record go together.
        self.lock = asyncio.Lock()
        if available:
            removed = self.records.clear_staging()
            if removed:
                logger.info("Uploads: %d unfinished staging file(s) removed", removed)

    def uploads_folder(self) -> str | None:
        """``index.uploads_folder`` of GET /status: the folder's path while uploads can go there."""
        if not self.available:
            return None
        return writable_folder(self.settings)

    def folder_refusal(self) -> str | None:
        """The 409 detail that refuses an upload before its body is read; None while it could go.

        Creates nothing, like :meth:`uploads_folder`.
        """
        if not self.available:
            return "target_unavailable"
        try:
            resolve_target(self.settings, create=False)
        except TargetUnavailable as exc:
            return _target_refusal(exc.reason)
        return None

    def queue_run(self, upload_id: str) -> None:
        if self.scheduler is None:
            logger.warning("Upload %s: no scheduler, so no pipeline run was queued", upload_id)
            return
        how = self.scheduler.request_run()
        logger.info("Upload %s: pipeline run %s", upload_id, how)

    # --- write ---

    async def stage(
        self, upload_id: str, extension: str, request: Request, cap: int
    ) -> tuple[Path, str, int]:
        """Stream the body to the staging file and check it; returns (path, sha256, size)."""
        staging = self.records.staging
        part = staging / f"{upload_id}.part"
        try:
            await asyncio.to_thread(staging.mkdir, parents=True, exist_ok=True)
        except OSError as exc:  # also a file or a dangling link at the staging path
            raise _write_failed(upload_id, exc, "staging folder") from None
        try:
            handle = await asyncio.to_thread(open, part, "xb")
        except FileExistsError:
            raise _Refused(409, "exists") from None
        except OSError as exc:
            raise _write_failed(upload_id, exc, "staging folder") from None
        digest = hashlib.sha256()
        size = 0
        try:
            try:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > cap:
                        raise _Refused(413, "too_large")
                    digest.update(chunk)
                    await asyncio.to_thread(handle.write, chunk)
            finally:
                await asyncio.to_thread(handle.close)
            if size != int(request.headers.get("content-length", "-1")):
                raise _Refused(400, "length_mismatch")
            if not await asyncio.to_thread(sniff_matches_extension, part, extension):
                raise _Refused(415, "content_mismatch")
        except ClientDisconnect:
            await asyncio.to_thread(part.unlink, missing_ok=True)
            raise _Refused(400, "incomplete") from None
        except OSError as exc:
            await asyncio.to_thread(_unlink_quietly, part)
            raise _write_failed(upload_id, exc, "staging folder") from None
        except BaseException:
            await asyncio.to_thread(part.unlink, missing_ok=True)
            raise
        return part, digest.hexdigest(), size

    def write(
        self, upload_id: str, part: Path, name: str, extension: str, sha256: str, size: int
    ) -> str:
        """Copy the checked staging file into the documents folder and record it (in a thread).

        Returns the stored file name. The caller holds ``lock``.
        """
        if self.records.exists(upload_id):
            raise _Refused(409, "exists")
        try:
            target = resolve_target(self.settings, create=True)
        except TargetUnavailable as exc:
            logger.warning("Upload %s refused: documents folder unavailable (%s)", upload_id, exc)
            raise _Refused(409, _target_refusal(exc.reason)) from None
        stem = stored_stem(name, extension)
        try:
            path = write_exclusive(part, target, stem, extension)
        except NoFreeName:
            raise _Refused(409, "name_taken") from None
        except TargetUnavailable as exc:
            logger.warning("Upload %s refused: documents folder unavailable (%s)", upload_id, exc)
            raise _Refused(409, _target_refusal(exc.reason)) from None
        except OSError as exc:
            raise _write_failed(upload_id, exc, "folder") from None
        relpath = str(path.relative_to(target.root_path))
        try:
            last = self.db.get_last_run()
            self.records.add(
                {
                    "id": upload_id,
                    "root_key": target.root_key,
                    "root_path": str(target.root_path),
                    "relpath": relpath,
                    "sha256": sha256,
                    "size_bytes": size,
                    "created_at": now_iso(),
                    # Read after the write: a run with a higher id started with the file there.
                    "after_run_id": int(last["id"]) if last else 0,
                }
            )
        except BaseException:
            # Without a record nobody could delete it: take the file out again, the safe way.
            try:
                remove_unchanged(target.root_path, relpath, sha256)
            except Exception:
                # No exception text: it could name the path.
                logger.warning("Upload %s: the unrecorded file could not be removed", upload_id)
            raise
        logger.debug("Upload %s stored as %r", upload_id, path.name)
        return path.name

    # --- status ---

    def status_of(self, record: dict[str, Any]) -> dict[str, Any]:
        """The upload's status and error code, and the index run's progress (module docstring)."""
        index = index_status(self.db, self.settings, pid_alive)
        run = index["run"]
        running = run is not None and run["state"] == "running"
        later_run = run is not None and int(run["id"]) > int(record["after_run_id"])
        progress = {
            "phase": run["phase"] if running else None,
            "filesDone": run["files_done"] if running else None,
            "filesTotal": run["files_total"] if running else None,
        }
        abspath = abspath_of(record)
        row = self.db.get_file_status(abspath)
        status, code = STATUS_WAITING, None
        if (
            row is not None
            and row["status"] != "missing"
            and (row["content_hash"] == record["sha256"] or (later_run and not running))
        ):
            if row["status"] in _FAILED_ROW_CODES:
                status, code = STATUS_FAILED, _FAILED_ROW_CODES[row["status"]]
            elif (
                row["embedding_version"] is not None
                and row["text_hash"]
                and row["embedded_text_hash"] == row["text_hash"]
            ):
                status = STATUS_READY
            elif running:
                status = STATUS_INDEXING
        elif not os.path.lexists(abspath):
            status, code = STATUS_FAILED, ERROR_FILE_MISSING
        elif later_run and running:
            status = STATUS_INDEXING
        elif later_run:
            status, code = STATUS_FAILED, ERROR_INDEX_FAILED
        return {
            "id": record["id"],
            "status": status,
            "errorCode": code,
            "storedName": Path(record["relpath"]).name,
            "sizeBytes": int(record["size_bytes"]),
            "index": progress,
        }

    # --- delete ---

    def delete(self, record: dict[str, Any]) -> bool:
        """Delete the file the agent wrote while it still has the uploaded content.

        Returns whether a file was removed (False when it was gone already). Raises _Refused 409
        ``changed`` when the path is now a link, not a regular file, outside its root, or has
        other content; the file then stays. The caller holds ``lock``.
        """
        try:
            removed = remove_unchanged(record["root_path"], record["relpath"], record["sha256"])
        except FileChanged:
            raise _Refused(409, "changed") from None
        except OSError:
            logger.warning("Upload %s: file not removed (in use or not accessible)", record["id"])
            raise _Refused(409, "busy") from None
        self.records.remove(record["id"])
        return removed


def build_router(service: UploadsService) -> APIRouter:
    """The /uploads routes, bound to ``service``."""
    router = APIRouter(prefix=PATH_PREFIX)
    settings = service.settings
    config = settings.projects

    def _record_or_404(upload_id: str) -> dict[str, Any]:
        record = service.records.get(upload_id) if is_valid_id(upload_id) else None
        if record is None:
            raise HTTPException(status_code=404, detail="not_found")
        return record

    @router.put("/{upload_id}", status_code=202)
    async def put_upload(
        upload_id: str,
        request: Request,
        ext: str = Query(default=""),
        max_bytes: int | None = Query(default=None, ge=1, le=MAX_BYTES_CEILING),
    ) -> JSONResponse:
        if not is_valid_id(upload_id):
            raise HTTPException(status_code=404, detail="not_found")
        if ext not in config.allowed_extensions or ext not in settings.parsers.enabled_extensions():
            raise HTTPException(status_code=415, detail="type_not_allowed")
        length = request.headers.get("content-length", "")
        if not length.isdigit():
            raise HTTPException(status_code=411, detail="length_required")
        cap = max_bytes if max_bytes is not None else config.max_file_size_mb * 1024 * 1024
        if int(length) > cap:
            raise HTTPException(status_code=413, detail="too_large")
        if int(length) < settings.parsers.min_file_size_bytes:
            # The scanner skips it (parsers.min_file_size_bytes): it would never be indexed.
            raise HTTPException(status_code=422, detail="too_small")
        name = unquote(request.headers.get(NAME_HEADER, ""), encoding="utf-8", errors="replace")
        if await asyncio.to_thread(service.records.exists, upload_id):
            raise HTTPException(status_code=409, detail="exists")
        refusal = await asyncio.to_thread(service.folder_refusal)
        if refusal is not None:
            # Before the body is read: nothing reaches the disk for a folder that cannot take it.
            raise HTTPException(status_code=409, detail=refusal)
        part: Path | None = None
        try:
            part, sha256, size = await service.stage(upload_id, ext, request, cap)
            async with service.lock:
                stored = await asyncio.to_thread(
                    service.write, upload_id, part, name, ext, sha256, size
                )
        except _Refused as refused:
            logger.info("Upload %s refused: %s", upload_id, refused.detail)
            raise HTTPException(status_code=refused.status, detail=refused.detail) from None
        except sqlite3.IntegrityError:
            raise HTTPException(status_code=409, detail="exists") from None
        finally:
            if part is not None:
                await asyncio.to_thread(part.unlink, missing_ok=True)
        logger.info(
            "Upload %s written into the documents folder (%d bytes, sha256 %s)",
            upload_id,
            size,
            sha256,
        )
        service.queue_run(upload_id)
        return JSONResponse(
            status_code=202,
            content={
                "id": upload_id,
                "status": STATUS_WAITING,
                "storedName": stored,
                "sha256": sha256,
                "sizeBytes": size,
            },
        )

    @router.get("/{upload_id}")
    async def get_upload(upload_id: str) -> dict[str, Any]:
        record = await asyncio.to_thread(_record_or_404, upload_id)
        return await asyncio.to_thread(service.status_of, record)

    @router.delete("/{upload_id}")
    async def delete_upload(upload_id: str) -> dict[str, Any]:
        async with service.lock:
            record = await asyncio.to_thread(_record_or_404, upload_id)
            try:
                removed = await asyncio.to_thread(service.delete, record)
            except _Refused as refused:
                logger.info("Upload %s: delete refused: %s", upload_id, refused.detail)
                raise HTTPException(status_code=refused.status, detail=refused.detail) from None
        logger.info("Upload %s deleted (file removed: %s)", upload_id, removed)
        return {"id": upload_id, "deleted": True, "fileRemoved": removed}

    return router
