"""Project storage: paths, id checks, the per-project database, and removal.

Nothing here accepts a path from a client. A path is always built from a validated id (a
lowercase UUIDv4, :func:`polder_agent_filesystem.projects.is_valid_id`) and an extension from
:data:`~polder_agent_filesystem.config.PROJECT_EXTENSIONS`, and the result must still resolve to
a place inside the projects directory; anything else raises :class:`InvalidIdError` before the
disk is touched.

The project database reuses :class:`~polder_agent_filesystem.storage.database.Database` (its
connection handling and media bookkeeping) with a schema of its own: the pipeline's ``files``
tables have no place in it. Connections are short-lived: the server opens one per request and
closes it, so removing a project never waits for an idle handle (Windows refuses to delete an
open file).

Removing a project first renames its directory to a tombstone (``.deleting-<id>-<random>``),
which takes it out of every listing at once, and then deletes the tombstone. Both steps retry
briefly on ``OSError``, the Windows race with a reader that still holds a file (the pattern of
``polder_sdk.shard_files.replace_files``). A tombstone that still cannot be deleted is swept at
the next start.
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import secrets
import shutil
import sqlite3
import stat
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

from polder_agent_filesystem.config import (
    PROJECT_EXTENSIONS,
    PROJECT_MAX_FILE_SIZE_MB_CEILING,
    EmbeddingsConfig,
    ProjectsConfig,
    Settings,
)
from polder_agent_filesystem.projects import (
    ERROR_INDEX_FAILED,
    ERROR_PARSE_FAILED,
    PENDING_STATUSES,
    STATUS_FAILED,
    STATUS_INDEXING,
    STATUS_PARSING,
    STATUS_QUEUED,
    STATUS_READY,
    is_valid_id,
)
from polder_agent_filesystem.storage.database import MEDIA_SCHEMA, Database
from polder_sdk.mediastore import KNOWN_EXTENSIONS, OCR_SIDECAR_SUFFIX, VARIANT_INFIX

logger = logging.getLogger("filesystem.projects.store")

PROJECT_DB_NAME = "project.db"
FILES_DIR = "files"
INDEX_DIR = "index"
MEDIA_DIR = "media"
#: Shard file names inside ``index/``: ``project_documents.faiss`` and its metadata. The
#: prefix differs from any domain prefix, and the shard never lives in the domain index dir.
SHARD_PREFIX = "project"
SHARD_DOMAIN = "documents"
#: Name prefix of a project directory that is being removed.
TOMBSTONE_PREFIX = ".deleting-"
#: Suffix of an upload that is still streaming in.
PART_SUFFIX = ".part"

_MEDIA_ID = re.compile(r"[a-f0-9]{64}")
_STATE_COMPACTION = "compaction"

PROJECT_SCHEMA = (
    """
CREATE TABLE IF NOT EXISTS project_documents (
    id TEXT PRIMARY KEY,           -- document id (UUIDv4, from the gateway)
    extension TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    status TEXT NOT NULL,          -- queued | parsing | indexing | ready | failed
    error_code TEXT,               -- shared-types PROJECT_DOCUMENT_ERROR_CODES, when failed
    full_text TEXT,                -- extracted, redacted text: the source of every chunk
    attempts INTEGER NOT NULL DEFAULT 0,  -- failed jobs it took part in (see record_failed_job)
    max_bytes INTEGER,             -- size cap that applied to the upload; NULL: before 0.1.1
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- Small counters. 'compaction' > 0: a document was deleted and the shard still holds
-- its vectors (search filters them out until the next job rebuilds the shard).
CREATE TABLE IF NOT EXISTS project_state (
    key TEXT PRIMARY KEY,
    value INTEGER NOT NULL
);
"""
    + MEDIA_SCHEMA
)


class InvalidIdError(ValueError):
    """An id or extension that may not become part of a path."""


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


# --- Paths -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class ProjectPaths:
    """Where one project's files live; built only by :meth:`ProjectStore.paths`."""

    base: Path
    project_id: str

    @property
    def root(self) -> Path:
        return self.base / self.project_id

    @property
    def db_path(self) -> Path:
        return self.root / PROJECT_DB_NAME

    @property
    def files_dir(self) -> Path:
        return self.root / FILES_DIR

    @property
    def index_dir(self) -> Path:
        return self.root / INDEX_DIR

    @property
    def media_dir(self) -> Path:
        return self.root / MEDIA_DIR

    def file_path(self, document_id: str, extension: str) -> Path:
        """``files/<document id>.<extension>``, checked to stay inside the project."""
        if not is_valid_id(document_id):
            raise InvalidIdError("invalid document id")
        if extension not in PROJECT_EXTENSIONS:
            raise InvalidIdError("extension not allowed")
        path = self.files_dir / f"{document_id}.{extension}"
        _require_inside(path, self.root)
        return path

    def part_path(self, document_id: str, extension: str) -> Path:
        """Where an upload streams to before it is checked and renamed into place."""
        final = self.file_path(document_id, extension)
        return final.with_name(final.name + PART_SUFFIX)


def _require_inside(path: Path, ancestor: Path) -> None:
    """Raise InvalidIdError unless ``path`` resolves to a place below ``ancestor``."""
    if ancestor.resolve() not in path.resolve().parents:
        raise InvalidIdError("path leaves the project directory")


def embeddings_config(settings: Settings, paths: ProjectPaths) -> EmbeddingsConfig:
    """The agent's embedding settings, pointed at the project's own shard directory."""
    return replace(settings.embeddings, index_dir=str(paths.index_dir), index_prefix=SHARD_PREFIX)


def exceeds_upload_cap(path: Path, document: Mapping[str, Any]) -> bool:
    """Whether the stored file is larger than the cap its upload was held to (#403).

    A document stored before 0.1.1 has no recorded cap; the ceiling then applies, as it did.
    Raises ``OSError`` when the file is gone.
    """
    cap = document["max_bytes"] or PROJECT_MAX_FILE_SIZE_MB_CEILING * 1024 * 1024
    return path.stat().st_size > cap


# --- Database --------------------------------------------------------------------------------


class ProjectDatabase(Database):
    """The database of one project (``project.db``); see the module docstring."""

    def initialize(self, read_only: bool = False, *, create: bool = True) -> None:
        """Open the database and create the project schema.

        With ``create=False`` a missing file raises ``sqlite3.OperationalError`` instead of
        being created, together with its directory: a search or a status read must never
        resurrect a project that is being removed.
        """
        if read_only:
            raise ValueError("a project database is never opened read-only")
        path = Path(self.db_path)
        if create:
            path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        else:
            uri = path.resolve().as_uri() + "?mode=rw"
            self._conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.executescript(PROJECT_SCHEMA)
            self._migrate_project_schema(self._conn)
            self._conn.commit()

    @staticmethod
    def _migrate_project_schema(conn: sqlite3.Connection) -> None:
        """Bring a database created by an earlier version up to date (idempotent)."""
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(project_documents)")}
        if "attempts" not in cols:
            conn.execute(
                "ALTER TABLE project_documents ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0"
            )
            logger.info("Migration: added project_documents.attempts")
        if "max_bytes" not in cols:
            conn.execute("ALTER TABLE project_documents ADD COLUMN max_bytes INTEGER")
            logger.info("Migration: added project_documents.max_bytes")

    # --- documents ---

    def add_document(
        self,
        document_id: str,
        extension: str,
        size_bytes: int,
        sha256: str,
        max_bytes: int | None = None,
    ) -> None:
        """Register a stored upload as ``queued``. Raises sqlite3.IntegrityError if it exists.

        ``max_bytes`` is the size cap the upload was held to (see :func:`exceeds_upload_cap`).
        """
        now = _now_iso()
        self._execute(
            "INSERT INTO project_documents (id, extension, size_bytes, sha256, max_bytes, "
            "status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (document_id, extension, size_bytes, sha256, max_bytes, STATUS_QUEUED, now, now),
        )

    def get_document(self, document_id: str) -> dict[str, Any] | None:
        rows = self._query(
            "SELECT id, extension, size_bytes, sha256, max_bytes, status, error_code "
            "FROM project_documents WHERE id = ?",
            (document_id,),
        )
        return dict(rows[0]) if rows else None

    def full_text(self, document_id: str, max_chars: int) -> str:
        """The first ``max_chars`` characters of a document's extracted text ("" for none)."""
        rows = self._query(
            "SELECT substr(full_text, 1, ?) AS text FROM project_documents WHERE id = ?",
            (max_chars, document_id),
        )
        return str(rows[0]["text"] or "") if rows else ""

    def list_documents(self) -> list[dict[str, Any]]:
        """Every document as ``{"id", "status", "errorCode"}``, oldest upload first."""
        rows = self._query(
            "SELECT id, status, error_code FROM project_documents ORDER BY created_at, id"
        )
        return [
            {
                "id": r["id"],
                "status": r["status"],
                "errorCode": r["error_code"] if r["status"] == STATUS_FAILED else None,
            }
            for r in rows
        ]

    def document_count(self) -> int:
        return int(self._query("SELECT COUNT(*) AS n FROM project_documents")[0]["n"])

    def documents_with_status(self, *statuses: str) -> list[dict[str, Any]]:
        """Documents in any of ``statuses`` (with their text), oldest first."""
        placeholders = ",".join("?" * len(statuses))
        rows = self._query(
            "SELECT id, extension, size_bytes, sha256, max_bytes, status, full_text "
            "FROM project_documents "
            f"WHERE status IN ({placeholders}) ORDER BY created_at, id",
            tuple(statuses),
        )
        return [dict(r) for r in rows]

    def document_ids(self) -> set[str]:
        return {r["id"] for r in self._query("SELECT id FROM project_documents")}

    def ready_ids(self) -> set[str]:
        rows = self._query("SELECT id FROM project_documents WHERE status = ?", (STATUS_READY,))
        return {r["id"] for r in rows}

    def pending_document_count(self) -> int:
        """Documents a job still has to work on."""
        placeholders = ",".join("?" * len(PENDING_STATUSES))
        rows = self._query(
            f"SELECT COUNT(*) AS n FROM project_documents WHERE status IN ({placeholders})",
            PENDING_STATUSES,
        )
        return int(rows[0]["n"])

    def has_pending_work(self) -> bool:
        placeholders = ",".join("?" * len(PENDING_STATUSES))
        rows = self._query(
            f"SELECT 1 FROM project_documents WHERE status IN ({placeholders}) LIMIT 1",
            PENDING_STATUSES,
        )
        return bool(rows) or self.compaction_generation() > 0

    def set_status(
        self,
        document_id: str,
        status: str,
        error_code: str | None = None,
        *,
        only_from: Iterable[str] | None = None,
    ) -> bool:
        """Move a document to ``status``; False when it is gone (or not in ``only_from``)."""
        sql = "UPDATE project_documents SET status = ?, error_code = ?, updated_at = ? WHERE id = ?"
        params: tuple[Any, ...] = (status, error_code, _now_iso(), document_id)
        if only_from is not None:
            allowed = tuple(only_from)
            sql += f" AND status IN ({','.join('?' * len(allowed))})"
            params += allowed
        return self._execute(sql, params).rowcount > 0

    def store_parsed(self, document_id: str, text: str, media: list[dict]) -> bool:
        """Keep the extracted text, move ``parsing`` to ``indexing``, and record its images.

        False when the document was deleted while it was being parsed: nothing is stored.
        """
        updated = self._execute(
            "UPDATE project_documents SET full_text = ?, status = ?, error_code = NULL, "
            "updated_at = ? WHERE id = ? AND status = ?",
            (text, STATUS_INDEXING, _now_iso(), document_id, STATUS_PARSING),
        )
        if updated.rowcount == 0:
            return False
        # ref_id is the document id: a project document has no meaningful path.
        self.upsert_media_for_file(document_id, media)
        return True

    def record_failed_job(self, max_attempts: int) -> tuple[int, int]:
        """Count a job that crashed or timed out against the documents it was working on.

        A job parses one document at a time and only then indexes the parsed ones, so the
        statuses it left show where it died: in ``parsing`` (that one document is to blame),
        else in ``indexing`` (the whole batch is). Those documents get one more attempt; once
        they reach ``max_attempts`` they end ``failed`` (``parse_failed`` or ``index_failed``)
        and no job takes them again. Called only for jobs that failed on their own, never for
        one the server killed on purpose. Returns (documents counted, documents failed).
        """
        with self._lock:
            conn = self._connection
            parsing = conn.execute(
                "SELECT 1 FROM project_documents WHERE status = ? LIMIT 1", (STATUS_PARSING,)
            ).fetchone()
            stage, code = (
                (STATUS_PARSING, ERROR_PARSE_FAILED)
                if parsing
                else (STATUS_INDEXING, ERROR_INDEX_FAILED)
            )
            counted = conn.execute(
                "UPDATE project_documents SET attempts = attempts + 1 WHERE status = ?",
                (stage,),
            ).rowcount
            failed = conn.execute(
                "UPDATE project_documents SET status = ?, error_code = ?, updated_at = ? "
                "WHERE status = ? AND attempts >= ?",
                (STATUS_FAILED, code, _now_iso(), stage, max_attempts),
            ).rowcount
            conn.commit()
            return counted, failed

    def media_ids(self) -> set[str]:
        """Ids of the images the database knows (the rest of ``media/`` is a leftover)."""
        return {r["media_id"] for r in self._query("SELECT media_id FROM media")}

    def requeue_interrupted(self) -> int:
        """Queue documents a crash left in ``parsing`` or ``indexing`` again.

        No attempt is counted here: :meth:`record_failed_job` did that when the job failed,
        and a document a server stop or a deletion interrupted is not to blame.
        """
        cur = self._execute(
            "UPDATE project_documents SET status = ?, updated_at = ? WHERE status IN (?, ?)",
            (STATUS_QUEUED, _now_iso(), STATUS_PARSING, STATUS_INDEXING),
        )
        return cur.rowcount

    def delete_document(self, document_id: str) -> tuple[bool, list[str]]:
        """Remove a document, its image references, and the images nothing else references.

        One transaction: from the moment it commits, search no longer returns the document
        (it only returns ``ready`` documents), even though the shard still holds its vectors
        until the compaction this requests. Returns (deleted, orphaned media ids).
        """
        with self._lock:
            conn = self._connection
            cur = conn.execute("DELETE FROM project_documents WHERE id = ?", (document_id,))
            if cur.rowcount == 0:
                conn.rollback()
                return False, []
            conn.execute(
                "DELETE FROM media_refs WHERE ref_kind = 'file' AND ref_id = ?", (document_id,)
            )
            orphans = self._delete_unreferenced_media(conn)
            conn.execute(
                "INSERT INTO project_state (key, value) VALUES (?, 1) "
                "ON CONFLICT(key) DO UPDATE SET value = value + 1",
                (_STATE_COMPACTION,),
            )
            conn.commit()
            return True, orphans

    def collect_orphan_media(self) -> list[str]:
        """Drop references of documents that no longer exist, then unreferenced media rows."""
        with self._lock:
            conn = self._connection
            conn.execute(
                "DELETE FROM media_refs WHERE ref_kind = 'file' "
                "AND ref_id NOT IN (SELECT id FROM project_documents)"
            )
            orphans = self._delete_unreferenced_media(conn)
            conn.commit()
            return orphans

    @staticmethod
    def _delete_unreferenced_media(conn: sqlite3.Connection) -> list[str]:
        rows = conn.execute(
            "SELECT media_id FROM media WHERE media_id NOT IN (SELECT media_id FROM media_refs)"
        ).fetchall()
        orphans = [r["media_id"] for r in rows]
        conn.execute("DELETE FROM media WHERE media_id NOT IN (SELECT media_id FROM media_refs)")
        return orphans

    # --- compaction ---

    def compaction_generation(self) -> int:
        """Above 0 while the shard may still hold vectors of deleted documents."""
        rows = self._query("SELECT value FROM project_state WHERE key = ?", (_STATE_COMPACTION,))
        return int(rows[0]["value"]) if rows else 0

    def finish_compaction(self, generation: int) -> bool:
        """Clear the request, unless a deletion requested another one since ``generation``."""
        cur = self._execute(
            "UPDATE project_state SET value = 0 WHERE key = ? AND value = ?",
            (_STATE_COMPACTION, generation),
        )
        return cur.rowcount > 0


@contextlib.contextmanager
def open_project_db(path: Path, *, create: bool) -> Iterator[ProjectDatabase]:
    """A short-lived connection to one project database, always closed afterwards."""
    db = ProjectDatabase(path)
    db.initialize(create=create)
    try:
        yield db
    finally:
        db.close()


# --- Removal ---------------------------------------------------------------------------------


def _writable_then_retry(func: Callable[..., Any], path: str, _exc: BaseException) -> None:
    """rmtree ``onexc``: a read-only file (Windows) is made writable and removed again."""
    os.chmod(path, stat.S_IWRITE)
    func(path)


_retry_os_error = retry(
    retry=retry_if_exception_type(OSError),
    stop=stop_after_attempt(5),
    wait=wait_exponential(multiplier=0.1, min=0.1, max=1.0),
    reraise=True,
)


@_retry_os_error
def _rename(source: Path, target: Path) -> None:
    source.rename(target)


@_retry_os_error
def _rmtree(path: Path) -> None:
    if path.exists():
        shutil.rmtree(path, onexc=_writable_then_retry)


@_retry_os_error
def remove_file(path: Path) -> None:
    """Delete one file, retrying the Windows race with a reader; a missing file is fine."""
    path.unlink(missing_ok=True)


def remove_media_files(media_dir: Path, media_ids: Iterable[str]) -> int:
    """Delete stored images (bytes, OCR sidecar, thumbnails) by media id; returns files removed."""
    removed = 0
    for media_id in media_ids:
        if not _MEDIA_ID.fullmatch(media_id):
            continue
        folder = media_dir / media_id[:2]
        candidates = [folder / f"{media_id}.{ext}" for ext in KNOWN_EXTENSIONS]
        candidates.append(folder / f"{media_id}{OCR_SIDECAR_SUFFIX}")
        if folder.is_dir():
            candidates.extend(folder.glob(f"{media_id}{VARIANT_INFIX}*"))
        for path in candidates:
            if path.exists():
                with contextlib.suppress(OSError):
                    remove_file(path)
                    removed += 1
    return removed


# --- The projects directory --------------------------------------------------------------------


class ProjectStore:
    """The projects directory (``projects.dir``) and the projects in it."""

    def __init__(self, config: ProjectsConfig) -> None:
        self.config = config
        self.base = Path(config.dir)

    def paths(self, project_id: str) -> ProjectPaths:
        """The paths of one project; raises InvalidIdError for anything but a valid id."""
        if not is_valid_id(project_id):
            raise InvalidIdError("invalid project id")
        paths = ProjectPaths(self.base, project_id)
        _require_inside(paths.root, self.base)
        return paths

    def exists(self, project_id: str) -> bool:
        return self.paths(project_id).db_path.is_file()

    def list_ids(self) -> list[str]:
        """Ids of the projects that have a directory (tombstones and strays excluded)."""
        if not self.base.is_dir():
            return []
        return sorted(
            entry.name
            for entry in self.base.iterdir()
            if is_valid_id(entry.name) and entry.is_dir()
        )

    def remove(self, project_id: str) -> bool:
        """Remove a project directory (see the module docstring). False when there is none.

        Raises OSError when the directory cannot even be renamed after the retries: then
        nothing was removed and the caller reports the failure.
        """
        root = self.paths(project_id).root
        if not root.exists():
            return False
        tombstone = self.base / f"{TOMBSTONE_PREFIX}{project_id}-{secrets.token_hex(4)}"
        _rename(root, tombstone)
        try:
            _rmtree(tombstone)
        except OSError as exc:
            logger.warning(
                "Project %s: removed from use, its files are deleted at the next start (%s)",
                project_id,
                type(exc).__name__,
            )
        return True

    def sweep_tombstones(self) -> int:
        """Delete what earlier removals left behind; returns how many were deleted."""
        if not self.base.is_dir():
            return 0
        swept = 0
        for entry in self.base.iterdir():
            if entry.name.startswith(TOMBSTONE_PREFIX) and entry.is_dir():
                try:
                    _rmtree(entry)
                    swept += 1
                except OSError:
                    logger.warning("Could not delete a removed project's leftovers yet")
        return swept

    def remove_stray_media(self, paths: ProjectPaths, known_media_ids: set[str]) -> int:
        """Delete images a killed job left behind: files whose media id has no database row.

        Covers the bytes, OCR sidecars, thumbnails and the media store's unfinished temporary
        files (``*.part``). Call it only while no job runs for the project: a running job
        writes an image before it records the row.
        """
        if not paths.media_dir.is_dir():
            return 0
        removed = 0
        for folder in paths.media_dir.iterdir():
            if not folder.is_dir():
                continue
            for entry in folder.iterdir():
                media_id = entry.name[:64]
                if not entry.is_file():
                    continue
                if entry.name.endswith(PART_SUFFIX) or (
                    _MEDIA_ID.fullmatch(media_id) and media_id not in known_media_ids
                ):
                    with contextlib.suppress(OSError):
                        remove_file(entry)
                        removed += 1
        return removed

    def remove_strays(self, paths: ProjectPaths, known_ids: set[str]) -> int:
        """Delete uploads that never finished (``.part``) and files without a database row."""
        if not paths.files_dir.is_dir():
            return 0
        removed = 0
        for entry in paths.files_dir.iterdir():
            document_id = entry.name.split(".", 1)[0]
            if entry.name.endswith(PART_SUFFIX) or document_id not in known_ids:
                with contextlib.suppress(OSError):
                    remove_file(entry)
                    removed += 1
        return removed
