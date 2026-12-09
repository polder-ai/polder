"""The documents-folder target of uploads: where the file goes, how it is written, what is kept.

**The target folder** is ``uploads.subfolder`` below the first enabled source root, in
configuration order (the first entry of ``IndexStatus.roots``). :func:`resolve_target` walks the
subfolder one component at a time from the root: a component that is a symbolic link or a
Windows junction is refused (the agent never writes through a link), a missing one is created
when asked to, and the resolved folder must lie inside the resolved root and outside the
projects directory (which the scan never enters). A refusal is :class:`TargetUnavailable`, whose
``reason`` names no path.

**The write** (:func:`write_exclusive`) copies an already checked staging file into the target
folder under the first free name of :func:`names.candidate_names`, each tried with an exclusive
create (``open(..., "xb")``): a file that exists, or appears in a race, is never replaced. A
failed copy removes what it wrote.

**The records** (:class:`UploadRecords`, ``<uploads.dir>/uploads.db``) keep, per upload id, the
root it went to, the path relative to that root, the SHA-256 and size of the content, the time,
and the id of the last pipeline run at that time, so the status route can tell whether a run has
picked the file up and the delete route removes only a file the agent wrote, with that content.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import shutil
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

from polder_agent_filesystem.config import Settings, SourceRootConfig
from polder_agent_filesystem.uploads.names import candidate_names

#: Name of the records database in ``uploads.dir``.
RECORDS_FILE = "uploads.db"
#: Folder in ``uploads.dir`` where an upload streams to before it is checked and written.
STAGING_DIR = "staging"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS uploads (
    id TEXT PRIMARY KEY,
    root_key TEXT NOT NULL,
    root_path TEXT NOT NULL,
    relpath TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    after_run_id INTEGER NOT NULL DEFAULT 0
);
"""


class TargetUnavailable(Exception):
    """The documents folder cannot take an upload; ``reason`` is a short code without a path."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class NoFreeName(Exception):
    """Every candidate name is taken."""


@dataclass(frozen=True)
class Target:
    """A resolved documents folder."""

    root_key: str
    root_path: Path
    folder: Path


def first_root(settings: Settings) -> tuple[str, SourceRootConfig] | None:
    """The first enabled root with a path, and its key as ``IndexStatus.roots`` shows it."""
    for position, root in enumerate(settings.sources.roots, start=1):
        if root.enabled and root.path:
            return root.key or f"root-{position}", root
    return None


def is_link(path: Path) -> bool:
    """True for a symbolic link and for a Windows junction (not a symlink to Python)."""
    return path.is_symlink() or path.is_junction()


def _inside(path: Path, ancestor: Path) -> bool:
    return path == ancestor or ancestor in path.parents


def resolve_target(settings: Settings, *, create: bool) -> Target:
    """The documents folder (see the module docstring); raises :class:`TargetUnavailable`.

    With ``create`` false nothing is created: a missing subfolder is returned as it would be,
    after the existing part of it passed the same checks, and its nearest existing ancestor must
    be writable.
    """
    found = first_root(settings)
    if found is None:
        raise TargetUnavailable("no_root")
    key, root = found
    root_path = Path(root.path)
    try:
        if not root_path.is_dir():
            raise TargetUnavailable("root_unreachable")
        real_root = root_path.resolve(strict=True)
    except OSError:
        raise TargetUnavailable("root_unreachable") from None

    folder = root_path
    missing = False
    try:
        for part in PurePosixPath(settings.uploads.subfolder).parts:
            folder = folder / part
            if missing:
                continue
            if is_link(folder):
                raise TargetUnavailable("link")
            if not folder.exists():
                if not create:
                    missing = True
                    continue
                folder.mkdir(exist_ok=True)
                if is_link(folder):  # replaced by a link in a race
                    raise TargetUnavailable("link")
            if not folder.is_dir():
                raise TargetUnavailable("not_a_folder")
        existing = folder
        while not existing.exists():
            existing = existing.parent
        real = existing.resolve(strict=True)
    except TargetUnavailable:
        raise
    except OSError:
        raise TargetUnavailable("not_writable") from None
    if not _inside(real, real_root):
        raise TargetUnavailable("outside_root")
    projects_dir = Path(settings.projects.dir).resolve()
    if _inside(real, projects_dir) or (missing and _inside(projects_dir, real)):
        raise TargetUnavailable("projects_dir")
    if not os.access(existing, os.W_OK):
        raise TargetUnavailable("not_writable")
    return Target(root_key=key, root_path=root_path, folder=folder)


def writable_folder(settings: Settings) -> str | None:
    """The documents folder's full path when an upload could be written there now, else None.

    Creates nothing: this is what ``GET /status`` reports as ``index.uploads_folder``.
    """
    try:
        return str(resolve_target(settings, create=False).folder)
    except TargetUnavailable:
        return None


def write_exclusive(source: Path, folder: Path, stem: str, extension: str) -> Path:
    """Copy ``source`` into ``folder`` under the first free candidate name; returns the path.

    Each name is created with ``"xb"``, so an existing file (or link) is never replaced. Raises
    :class:`NoFreeName` when every candidate is taken; a failed copy removes its partial file.
    """
    for name in candidate_names(stem, extension):
        target = folder / name
        try:
            handle = open(target, "xb")  # noqa: SIM115 - closed below, removed on failure
        except FileExistsError:
            continue
        try:
            with handle, open(source, "rb") as src:
                shutil.copyfileobj(src, handle, 1 << 20)
                handle.flush()
                os.fsync(handle.fileno())
        except BaseException:
            with contextlib.suppress(OSError):
                target.unlink()
            raise
        return target
    raise NoFreeName()


def file_sha256(path: Path) -> str:
    """SHA-256 of a file's bytes."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while chunk := handle.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def abspath_of(record: dict[str, Any]) -> str:
    """The file's absolute path as the scanner writes it into the ``files`` table."""
    return os.path.abspath(os.path.join(record["root_path"], record["relpath"]))


def now_iso() -> str:
    return datetime.now(UTC).isoformat()


class UploadRecords:
    """The records database (``<uploads.dir>/uploads.db``): one row per upload the agent wrote."""

    def __init__(self, directory: str | Path) -> None:
        self.directory = Path(directory)
        self.path = self.directory / RECORDS_FILE

    @property
    def staging(self) -> Path:
        return self.directory / STAGING_DIR

    @contextlib.contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        self.directory.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        try:
            conn.executescript(_SCHEMA)
            yield conn
            conn.commit()
        finally:
            conn.close()

    def get(self, upload_id: str) -> dict[str, Any] | None:
        if not self.path.exists():
            return None
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM uploads WHERE id = ?", (upload_id,)).fetchone()
        return None if row is None else dict(row)

    def exists(self, upload_id: str) -> bool:
        return self.get(upload_id) is not None

    def add(self, record: dict[str, Any]) -> None:
        """Insert one record; sqlite3.IntegrityError when the id is taken."""
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO uploads (id, root_key, root_path, relpath, sha256, size_bytes, "
                "created_at, after_run_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    record["id"],
                    record["root_key"],
                    record["root_path"],
                    record["relpath"],
                    record["sha256"],
                    record["size_bytes"],
                    record["created_at"],
                    record["after_run_id"],
                ),
            )

    def remove(self, upload_id: str) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM uploads WHERE id = ?", (upload_id,))

    def clear_staging(self) -> int:
        """Delete staging files a killed upload left behind; returns how many."""
        if not self.staging.is_dir():
            return 0
        removed = 0
        for entry in self.staging.iterdir():
            if entry.is_file() and not entry.is_symlink() and entry.suffix == ".part":
                with contextlib.suppress(OSError):
                    entry.unlink()
                    removed += 1
        return removed
