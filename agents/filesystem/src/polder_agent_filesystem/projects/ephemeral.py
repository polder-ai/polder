"""Incognito sessions: ephemeral document sets of the API gateway (ADR 0020, #252).

A session is laid out like a project (database, ``files/``, one shard, ``media/``) and goes
through the same upload checks, parse safeguards and ingest jobs, but it lives under
``projects.ephemeral_dir``, never inside ``projects.dir``. Only the API gateway calls these
routes, over loopback, with the projects bearer token (checked before a body is read; 503
``projects_unavailable`` without it)::

    PUT    /ephemeral/{sid}                        create the session's directory
    PUT    /ephemeral/{sid}/documents/{did}?ext=&max_bytes=
                                                   raw file body -> 202 queued
    GET    /ephemeral/{sid}/documents              status and error code per file
    DELETE /ephemeral/{sid}/documents/{did}        one file out
    POST   /ephemeral/{sid}/search                 {"query", "topK"} -> hits of that session
    DELETE /ephemeral/{sid}                        jobs cancelled, directory removed
    DELETE /ephemeral                              every session removed (gateway start)

Rules:

- **Wiped at every start.** Before the server answers a request, everything under the
  ephemeral directory is deleted, without the safety rules of the projects' orphan cleanup:
  nothing in it is meant to survive a restart.
- **Only Polder's own folder.** Polder writes a marker file (``.polder-ephemeral``) when it
  creates the directory, or claims an empty one. A wipe touches only a directory that holds the
  marker: a non-empty directory without it is refused like a link (nothing deleted, 503).
- **Deleted means deleted.** A delete removes entry by entry, collects what could not be
  removed, and sweeps the tombstones earlier deletes left behind. ``DELETE /ephemeral/{sid}``
  and ``DELETE /ephemeral`` answer 503 ``busy`` while any entry of the session (or a tombstone
  of it), or of any session, remains, so the gateway keeps retrying until the files are gone.
- **Never through a link.** The wipe and every route first check that the ephemeral directory
  is a real directory, not a symbolic link or a Windows junction. When it is a link nothing is
  deleted, a warning is logged and every route answers 503 ``ephemeral_unavailable`` until an
  administrator removes the link. Inside it, links are removed themselves and never followed
  (``shutil.rmtree`` treats them as files), and a session path that resolves outside the
  directory is refused like an invalid id.

  On Linux and macOS (``FD_DELETES``) every delete holds the directory open (``O_NOFOLLOW``)
  and checks, lists, renames and deletes relative to that handle (``openat``/``unlinkat``,
  ``shutil.rmtree(dir_fd=)``): swapping the directory for a link after the check moves nothing
  the delete acts on, so it can never reach the link's target (#410). Windows has no such
  calls: there the checks and the deletes are separate system calls, and someone who can
  already write next to the ephemeral directory could still swap it for a junction between
  them; the marker and the per-entry link checks narrow that window. Keep the directory's
  parent writable by the Polder account only.
- **Out of every other search.** The directory is outside ``projects.dir`` and the index
  directory (``config.py`` refuses an overlap), and the pipeline's scan skips it.
- **No stray copies.** An ingest job runs with ``TMPDIR``, ``TEMP`` and ``TMP`` pointing into
  ``<session>/tmp``, so a parser's temporary files are deleted with the session.
- **Logs** carry session and file ids, sizes and digests; the agent never sees a file name or a
  question.
"""

from __future__ import annotations

import asyncio
import logging
import os
import secrets
import shutil
import sqlite3
import stat
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager, suppress
from dataclasses import replace
from pathlib import Path
from typing import Any

from fastapi import APIRouter, FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

from polder_agent_filesystem.config import Settings
from polder_agent_filesystem.projects import STATUS_INDEXING, STATUS_PARSING, is_valid_id
from polder_agent_filesystem.projects.api import (
    MAX_BYTES_CEILING,
    ProjectsService,
    SearchBody,
    _UploadRefused,
)
from polder_agent_filesystem.projects.jobs import JobRunner
from polder_agent_filesystem.projects.search import search_project
from polder_agent_filesystem.projects.store import (
    TOMBSTONE_PREFIX,
    ProjectPaths,
    open_project_db,
)
from polder_agent_filesystem.rag import search as search_mod

logger = logging.getLogger("filesystem.ephemeral")

#: Path prefix the bearer token protects.
PATH_PREFIX = "/ephemeral"
#: Detail of every 503 while the ephemeral directory is a link (see the module docstring).
UNAVAILABLE_DETAIL = "ephemeral_unavailable"
#: The ingest command's flag for a session job.
INGEST_FLAG = "--ephemeral"
#: A session's temporary directory, inside the session directory.
TMP_DIR = "tmp"
#: The variables that name the temporary directory on Linux, macOS and Windows.
TMP_VARIABLES = ("TMPDIR", "TEMP", "TMP")
#: The file that marks the ephemeral directory as Polder's own (see the module docstring).
MARKER = ".polder-ephemeral"
#: Detail of a delete that left files behind (the gateway retries).
BUSY_DETAIL = "busy"
#: True where deletes can act relative to an open directory handle (Linux, macOS; not
#: Windows): then a swap of the ephemeral directory cannot redirect them (see the module
#: docstring).
FD_DELETES: bool = bool(
    shutil.rmtree.avoids_symlink_attacks
    and {os.open, os.stat, os.unlink, os.rename} <= os.supports_dir_fd
    and os.scandir in os.supports_fd
    and getattr(os, "O_DIRECTORY", 0)
    and getattr(os, "O_NOFOLLOW", 0)
)
#: Flags that open the ephemeral directory itself, never a link in its place.
_OPEN_DIRECTORY = (
    os.O_RDONLY
    | getattr(os, "O_DIRECTORY", 0)
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_CLOEXEC", 0)
)
_retry_os_error = retry(
    retry=retry_if_exception_type(OSError),
    stop=stop_after_attempt(5),
    wait=wait_exponential(multiplier=0.1, min=0.1, max=1.0),
    reraise=True,
)


def session_settings(settings: Settings) -> Settings:
    """``settings`` with ``projects.dir`` pointed at the ephemeral directory.

    The project code (store, ingest, search) then serves sessions unchanged, and can never
    reach a real project with a session id.
    """
    projects = replace(settings.projects, dir=settings.projects.ephemeral_dir)
    return replace(settings, projects=projects)


def is_link(path: Path) -> bool:
    """True for a symbolic link or a Windows junction (a dangling one included)."""
    try:
        return path.is_symlink() or path.is_junction()
    except OSError:
        return False


def _real_directory(path: Path) -> bool:
    """True when ``path`` is a directory itself, not a link to one."""
    try:
        return stat.S_ISDIR(os.lstat(path).st_mode) and not is_link(path)
    except OSError:
        return False


def _onexc(func: Callable[..., Any], path: str, exc: BaseException) -> None:
    """rmtree ``onexc``: retry a read-only file (Windows) once; anything else is raised.

    Raising, rather than ignoring, matters for the link check rmtree makes itself: a top-level
    link must stop the wipe, never be passed over silently.
    """
    if func in (os.unlink, os.remove, os.rmdir) and not is_link(Path(path)):
        os.chmod(path, stat.S_IWRITE)
        func(path)
        return
    raise exc


def _raise(_func: Callable[..., Any], _path: str, exc: BaseException) -> None:
    """rmtree ``onexc`` relative to a directory handle: every failure is raised (retried)."""
    raise exc


@_retry_os_error
def _rmtree(path: Path, *, dir_fd: int | None = None) -> None:
    """Remove the tree ``path``; with ``dir_fd``, ``path`` is a name relative to that handle."""
    if dir_fd is None:
        if os.path.lexists(path):
            shutil.rmtree(path, onexc=_onexc)
        return
    with suppress(FileNotFoundError):
        shutil.rmtree(path, dir_fd=dir_fd, onexc=_raise)


def has_marker(base: Path) -> bool:
    """True when ``base`` holds Polder's marker file (a plain file, not a link)."""
    try:
        return stat.S_ISREG(os.lstat(base / MARKER).st_mode)
    except OSError:
        return False


def _is_empty(base: Path) -> bool:
    with os.scandir(base) as entries:
        return next(entries, None) is None


def claim(base: Path) -> bool:
    """Create ``base`` (or take an empty one) and mark it as Polder's; False when refused.

    Refused, touching nothing, when ``base`` is a link, not a directory, or a directory that
    holds anything without the marker: that folder is not Polder's to wipe.
    """
    try:
        base.mkdir(parents=True, exist_ok=True)
    except OSError:
        return False  # a dangling link or a file in its place
    if not _real_directory(base):
        return False
    if has_marker(base):
        return True
    if not _is_empty(base):
        return False
    try:
        with open(base / MARKER, "x", encoding="utf-8") as handle:
            handle.write("Polder incognito sessions: everything in this folder is deleted.\n")
    except OSError:
        pass  # written by a parallel request, or not writable: the check below decides
    return has_marker(base)


def remaining(base: Path, prefix: str = "") -> list[str]:
    """Names of the entries under ``base`` starting with ``prefix`` (the marker left out)."""
    with _held(base) as directory:
        return [] if directory is None else directory.names(prefix)


def _remove_entry(path: Path) -> None:
    """Remove one entry of the ephemeral directory; a link itself, never its target."""
    if is_link(path):
        _remove_link(path)
    elif _real_directory(path):
        _rmtree(path)
    else:
        _remove_link(path)  # a plain file: unlink never follows anything


class _Directory:
    """The ephemeral directory as checked: an open handle where ``FD_DELETES``, else its path.

    Everything goes through the handle when there is one, so the checks and the deletes act on
    the same directory even when its path is swapped for a link in between (#410).
    """

    def __init__(self, path: Path, fd: int | None) -> None:
        self.path = path
        self.fd = fd

    def lstat(self, name: str) -> os.stat_result:
        if self.fd is None:
            return os.lstat(self.path / name)
        return os.stat(name, dir_fd=self.fd, follow_symlinks=False)

    def has_marker(self) -> bool:
        try:
            return stat.S_ISREG(self.lstat(MARKER).st_mode)
        except OSError:
            return False

    def is_empty(self) -> bool:
        with os.scandir(self.path if self.fd is None else self.fd) as entries:
            return next(entries, None) is None

    def names(self, prefix: str = "") -> list[str]:
        """Names of the entries starting with ``prefix`` (the marker left out)."""
        with os.scandir(self.path if self.fd is None else self.fd) as entries:
            return sorted(e.name for e in entries if e.name != MARKER and e.name.startswith(prefix))

    @_retry_os_error
    def rename(self, source: str, target: str) -> None:
        if self.fd is None:
            os.rename(self.path / source, self.path / target)
        else:
            os.rename(source, target, src_dir_fd=self.fd, dst_dir_fd=self.fd)

    def remove(self, name: str) -> None:
        """Remove one entry; a link itself, never its target."""
        if self.fd is None:
            _remove_entry(self.path / name)
            return
        try:
            mode = self.lstat(name).st_mode
        except FileNotFoundError:
            return
        if stat.S_ISDIR(mode):
            _rmtree(Path(name), dir_fd=self.fd)
        else:
            _remove_link(Path(name), dir_fd=self.fd)  # a file or a link: never followed


@contextmanager
def _held(base: Path) -> Iterator[_Directory | None]:
    """``base`` held for a delete; None when it is a link, a junction, or not a directory."""
    if not FD_DELETES:
        yield _Directory(base, None) if _real_directory(base) else None
        return
    try:
        fd = os.open(base, _OPEN_DIRECTORY)
    except OSError:
        fd = -1
    if fd < 0:
        yield None
        return
    try:
        yield _Directory(base, fd)
    finally:
        os.close(fd)


def remove_entries(directory: _Directory, names: list[str]) -> list[str]:
    """Remove each named entry of ``directory``; returns the names that could not be removed.

    One failure does not stop the others: everything that can go, goes.
    """
    failed: list[str] = []
    for name in names:
        try:
            directory.remove(name)
        except OSError:
            failed.append(name)
    return failed


def wipe(base: Path) -> bool:
    """Delete everything under ``base`` but the marker; the directory itself stays.

    Returns False, deleting nothing, when ``base`` is a link, a junction, not a directory, or a
    non-empty directory without the marker: a planted link or a foreign folder must never be
    wiped. Links inside ``base`` are removed themselves; their targets stay untouched. Tries
    every entry, then raises OSError when any could not be deleted after the retries (the
    caller logs it). A missing ``base`` is nothing to wipe: the first session creates it.
    """
    if not os.path.lexists(base):
        return True
    with _held(base) as directory:
        if directory is None:
            return False
        if not directory.has_marker():
            return directory.is_empty()
        failed = remove_entries(directory, directory.names())
    if failed:
        raise OSError(f"{len(failed)} entr{'y' if len(failed) == 1 else 'ies'} not deleted")
    return _real_directory(base)


@_retry_os_error
def _remove_link(path: Path, *, dir_fd: int | None = None) -> None:
    """Remove a file, a symbolic link or a junction itself, never what it points to.

    With ``dir_fd``, ``path`` is a name relative to that handle.
    """
    try:
        os.unlink(path, dir_fd=dir_fd)
    except FileNotFoundError:
        return
    except (IsADirectoryError, PermissionError):
        # A directory link or junction on Windows: rmdir removes the link, not the target.
        if dir_fd is not None or not is_link(path):
            raise
        os.rmdir(path)


class EphemeralService(ProjectsService):
    """The projects machinery bound to the ephemeral directory, wiped at start."""

    def __init__(
        self, settings: Settings, token: str | None, *, runner: JobRunner | None = None
    ) -> None:
        self.base = Path(settings.projects.ephemeral_dir)
        super().__init__(
            session_settings(settings),
            token,
            runner=runner,
            ingest_args=(INGEST_FLAG,),
            job_env=self.job_environment,
            report_state=False,
            kill_job_tree=True,
        )
        #: False after a start that found a link in place of the directory.
        self.usable = True

    def job_environment(self, session_id: str) -> dict[str, str]:
        """``TMPDIR``, ``TEMP`` and ``TMP`` inside the session (created here).

        Never recreates a deleted session: without the session directory the variables are
        left alone (the job then finds no session and ends without work).
        """
        root = self.store.paths(session_id).root
        if not _real_directory(root):
            return {}
        tmp = root / TMP_DIR
        try:
            tmp.mkdir(exist_ok=True)  # no parents: a vanished session stays vanished
        except FileNotFoundError:
            return {}
        return dict.fromkeys(TMP_VARIABLES, str(tmp))

    @asynccontextmanager
    async def lifespan(self, _app: FastAPI) -> AsyncIterator[None]:
        await self.startup()
        try:
            yield
        finally:
            await self.shutdown()

    async def startup(self) -> None:
        """Wipe the ephemeral directory, without conditions, then start the job queue."""
        await asyncio.to_thread(self.wipe_all)
        if self.available and self.usable:
            self.queue.start()

    def wipe_all(self) -> bool:
        """Delete every session; True when nothing is left.

        On a link or a foreign folder, delete nothing and refuse sessions from now on.
        """
        search_mod.evict_shards_under(self.base)
        try:
            if not wipe(self.base):
                self.usable = False
                logger.warning(
                    "Incognito: projects.ephemeral_dir is a link, not a directory, or a folder "
                    "without Polder's marker file; nothing was deleted and incognito sessions "
                    "are refused until it is a plain folder of Polder's own (or empty)"
                )
                return False
        except OSError as exc:
            logger.warning(
                "Incognito: not every session file could be deleted yet (%s)", type(exc).__name__
            )
            return False
        self.usable = True
        logger.info("Incognito: every session deleted")
        return True

    def remove_session(self, paths: ProjectPaths) -> int:
        """Remove a session and sweep every session tombstone; OSError while any is left.

        Unlike a project delete, a session delete is only done when its files are gone: the
        caller answers 503 and the gateway retries. The rename to a tombstone and every delete
        act on the ephemeral directory held open (see ``_held``), never through a link that
        took its place.
        """
        count = 0
        if _real_directory(paths.root):
            with suppress(sqlite3.Error), open_project_db(paths.db_path, create=False) as db:
                count = db.document_count()
        search_mod.evict_shards_under(paths.root)
        if not os.path.lexists(self.base):
            return count
        session_id = paths.project_id
        own_tombstone = f"{TOMBSTONE_PREFIX}{session_id}-"
        with _held(self.base) as directory:
            if directory is None:
                raise OSError("the ephemeral directory is not a plain directory")
            if session_id in directory.names(session_id):
                directory.rename(session_id, f"{own_tombstone}{secrets.token_hex(4)}")
            failed = remove_entries(directory, directory.names(TOMBSTONE_PREFIX))
            left = [*failed, *directory.names(session_id)]
        if any(name == session_id or name.startswith(own_tombstone) for name in left):
            raise OSError("session files left")
        return count

    def check_usable(self) -> None:
        """503 while the directory is (or became) a link: no route may follow it."""
        if not self.usable or (
            os.path.lexists(self.base)
            and not (_real_directory(self.base) and (has_marker(self.base) or _is_empty(self.base)))
        ):
            self.usable = False
            raise HTTPException(status_code=503, detail=UNAVAILABLE_DETAIL)

    def session_paths(self, session_id: str) -> ProjectPaths:
        self.check_usable()
        return self.paths_or_404(session_id)


def build_router(service: EphemeralService) -> APIRouter:
    """The /ephemeral routes, bound to ``service``."""
    router = APIRouter(prefix=PATH_PREFIX)
    config = service.config

    def _document_id_or_404(document_id: str) -> None:
        if not is_valid_id(document_id):
            raise HTTPException(status_code=404, detail="not_found")

    def _exists(paths: ProjectPaths) -> bool:
        return paths.db_path.is_file()

    @router.delete("")
    async def delete_all() -> dict[str, Any]:
        service.check_usable()
        ids = await asyncio.to_thread(service.store.list_ids)
        for session_id in ids:
            await service.queue.cancel(session_id)
        clean = await asyncio.to_thread(service.wipe_all)
        service.check_usable()
        left: list[str] = await asyncio.to_thread(remaining, service.base)
        if not clean or left:
            logger.warning("Incognito: not every session could be deleted yet; retried")
            raise HTTPException(status_code=503, detail=BUSY_DETAIL)
        logger.info("Incognito: %d session(s) deleted on request", len(ids))
        return {"deletedSessions": len(ids)}

    @router.put("/{session_id}")
    async def create_session(session_id: str) -> dict[str, Any]:
        paths = service.session_paths(session_id)

        def create() -> None:
            if not claim(service.base):
                service.usable = False
                logger.warning(
                    "Incognito: projects.ephemeral_dir is a link or holds files that are not "
                    "Polder's; incognito sessions are refused"
                )
            service.check_usable()
            with open_project_db(paths.db_path, create=True):
                pass
            paths.files_dir.mkdir(parents=True, exist_ok=True)

        async with service.lock(session_id):
            await asyncio.to_thread(create)
        logger.info("Incognito session %s: created", session_id)
        return {"id": session_id}

    @router.put("/{session_id}/documents/{document_id}", status_code=202)
    async def put_document(
        session_id: str,
        document_id: str,
        request: Request,
        ext: str = Query(default=""),
        max_bytes: int | None = Query(default=None, ge=1, le=MAX_BYTES_CEILING),
    ) -> JSONResponse:
        paths = service.session_paths(session_id)
        _document_id_or_404(document_id)
        if ext not in config.allowed_extensions:
            raise HTTPException(status_code=415, detail="type_not_allowed")
        length = request.headers.get("content-length", "")
        if not length.isdigit():
            raise HTTPException(status_code=411, detail="length_required")
        cap = max_bytes if max_bytes is not None else config.max_file_size_mb * 1024 * 1024
        if int(length) > cap:
            raise HTTPException(status_code=413, detail="too_large")
        async with service.lock(session_id):
            # Only into a session the gateway created: an upload never creates one.
            if not await asyncio.to_thread(_exists, paths):
                raise HTTPException(status_code=404, detail="not_found")
            try:
                body = await service.store_upload(paths, document_id, ext, request, cap)
            except _UploadRefused as refused:
                logger.info(
                    "Incognito session %s: upload of file %s refused: %s",
                    session_id,
                    document_id,
                    refused.detail,
                )
                raise HTTPException(status_code=refused.status, detail=refused.detail) from None
        return JSONResponse(status_code=202, content=body)

    @router.get("/{session_id}/documents")
    async def list_documents(session_id: str) -> dict[str, Any]:
        paths = service.session_paths(session_id)

        def read() -> list[dict[str, Any]] | None:
            try:
                with open_project_db(paths.db_path, create=False) as db:
                    return db.list_documents()
            except sqlite3.OperationalError:
                return None

        documents = await asyncio.to_thread(read)
        if documents is None:
            raise HTTPException(status_code=404, detail="not_found")
        return {"documents": documents}

    @router.delete("/{session_id}/documents/{document_id}")
    async def delete_document(session_id: str, document_id: str) -> dict[str, Any]:
        paths = service.session_paths(session_id)
        _document_id_or_404(document_id)
        async with service.lock(session_id):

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
            if status in (STATUS_PARSING, STATUS_INDEXING) and service.queue.is_running(session_id):
                await service.queue.cancel(session_id)
            deleted = await asyncio.to_thread(service.delete_document_files, paths, document_id)
            if not deleted:
                raise HTTPException(status_code=404, detail="not_found")
            service.queue.request(session_id)
        logger.info("Incognito session %s: file %s deleted", session_id, document_id)
        return {"id": document_id, "deleted": True}

    @router.delete("/{session_id}")
    async def delete_session(session_id: str) -> dict[str, Any]:
        paths = service.session_paths(session_id)
        async with service.lock(session_id):
            await service.queue.cancel(session_id)
            try:
                count = await asyncio.to_thread(service.remove_session, paths)
            except OSError:
                logger.warning("Incognito session %s: files left behind; retried", session_id)
                raise HTTPException(status_code=503, detail=BUSY_DETAIL) from None
        logger.info("Incognito session %s: deleted with %d file(s)", session_id, count)
        return {"id": session_id, "deletedDocuments": count}

    @router.post("/{session_id}/search")
    async def search(session_id: str, request: Request) -> dict[str, Any]:
        service.session_paths(session_id)
        try:
            body = SearchBody.model_validate(await request.json())
        except (ValueError, ValidationError):
            raise HTTPException(status_code=422, detail="invalid_request") from None
        try:
            hits = await asyncio.to_thread(
                search_project, service.settings, session_id, body.query, body.top_k
            )
        except Exception as exc:
            logger.warning(
                "Incognito session %s: search failed (%s)", session_id, type(exc).__name__
            )
            raise HTTPException(status_code=503, detail="search_unavailable") from None
        return {"hits": hits}

    return router
