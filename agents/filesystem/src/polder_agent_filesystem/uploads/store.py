"""The documents-folder target of uploads: where the file goes, how it is written, what is kept.

**The target folder** is ``uploads.subfolder`` below the first enabled source root, in
configuration order (the first entry of ``IndexStatus.roots``). :func:`resolve_target` walks the
subfolder one component at a time from the root: a component that is a symbolic link or a
Windows junction is refused (the agent never writes through a link), a missing one is created
when asked to, and the resolved folder must lie inside the resolved root and outside the
projects directory (which the scan never enters). A refusal is :class:`TargetUnavailable`, whose
``reason`` names no path.

**No race with a swapped folder.** A folder in the subfolder can be replaced by a link between
the check and the write. Every step below the root goes through directory descriptors
(``dir_fd``): each component is created with ``mkdir`` relative to its parent's descriptor and
opened with ``O_NOFOLLOW``, and the file is created relative to the folder's descriptor, which
stays open from the check to the last byte, so a link is never followed. The folder can still be
renamed to a place outside the root during a long copy, but that needs write access to the
destination already and so gives nothing new.

**Windows** has no ``dir_fd``; there the walk, the write and the delete hold file handles from
the root to the file (:mod:`._win`): every folder below the root is opened without following a
reparse point and held without ``FILE_SHARE_DELETE``, so it cannot be renamed or replaced by a
junction while the agent works in it, and the file's final path is checked through its handle.
A root on a network share is refused (``remote_root``): the server enforces share modes there,
and an SMB server need not. A platform with neither refuses (``unsupported_platform``).

**Spelling.** A folder that exists in another case (``polder uploads`` for ``Polder uploads``,
on a file system that ignores case) is used with the spelling on disk, so the recorded path is
the one the scanner writes into the ``files`` table.

**The write** (:func:`write_exclusive`) copies an already checked staging file into the target
folder under the first free name of :func:`names.candidate_names`, each tried with an exclusive
create (``O_CREAT | O_EXCL``): a file that exists, or appears in a race, is never replaced. Just
before the copy the folder is opened again from the root: when that is no longer the folder the
file was created in (it was moved, or a link took its place), the file is removed and the write
refused. A failed copy removes what it wrote.

**The delete** (:func:`remove_unchanged`) removes only the regular file the agent wrote, with the
recorded content. It opens the file below the folder's descriptor (``O_NOFOLLOW``), hashes that
open file, checks that the name still refers to it (same device and inode) and that the folder is
still in its place, and unlinks the name relative to the folder's descriptor. On Windows it
hashes and deletes through one handle that nobody may write or delete meanwhile. Without either
it refuses (:class:`FileChanged`) and keeps the file.

**The records** (:class:`UploadRecords`, ``<uploads.dir>/uploads.db``) keep, per upload id, the
root it went to, the path relative to that root, the SHA-256 and size of the content, the time,
and the id of the last pipeline run at that time, so the status route can tell whether a run has
picked the file up and the delete route removes only a file the agent wrote, with that content.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import io
import os
import shutil
import sqlite3
import stat
import sys
import unicodedata
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePath, PurePosixPath
from typing import IO, Any, BinaryIO, Literal

from polder_agent_filesystem.config import Settings, SourceRootConfig
from polder_agent_filesystem.uploads.names import candidate_names

#: Name of the records database in ``uploads.dir``.
RECORDS_FILE = "uploads.db"
#: Folder in ``uploads.dir`` where an upload streams to before it is checked and written.
STAGING_DIR = "staging"

#: Mode of a written file before the umask: what ``open(..., "xb")`` used, so the folder's
#: usual permissions apply.
_FILE_MODE = 0o666
#: Copy buffer size.
_CHUNK = 1 << 20

if sys.platform == "win32":
    from polder_agent_filesystem.uploads import _win

    #: Walk, create and delete through held Windows handles (module docstring).
    _USE_WIN_HANDLES = True
    _USE_DIR_FD = False
    _O_ROOT = 0
    _O_DIR = 0
    _O_NEW_FILE = 0
    _O_READ_FILE = 0
    _LINK_ERRNOS: frozenset[int] = frozenset()
else:
    _USE_WIN_HANDLES = False
    #: Walk, create and delete through directory descriptors (module docstring).
    _USE_DIR_FD = {os.open, os.mkdir, os.stat, os.unlink} <= os.supports_dir_fd
    _O_ROOT = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC  # the configured root may be a link
    _O_DIR = _O_ROOT | os.O_NOFOLLOW
    _O_NEW_FILE = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
    # O_NONBLOCK: a FIFO put in the file's place must not block the open.
    _O_READ_FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    # What open(O_NOFOLLOW) answers for a link: ELOOP (Linux, macOS), EMLINK (FreeBSD).
    _LINK_ERRNOS = frozenset({errno.ELOOP, errno.EMLINK})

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


class FileChanged(Exception):
    """The file to delete is not the one the agent wrote: a link, moved, or other content."""


@dataclass(frozen=True)
class Target:
    """A resolved documents folder."""

    root_key: str
    root_path: Path
    folder: Path
    #: ``root_path`` resolved: the real path the folder must lie under.
    real_root: Path
    #: The subfolder's components below the root.
    parts: tuple[str, ...]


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


# --- directory descriptors (platforms with dir_fd) ------------------------------------------------


def _open_folder(root: Path, parts: Sequence[str], *, create: bool) -> int:
    """A descriptor of ``root/parts`` reached without following a link below ``root``.

    Each component is created relative to its parent's descriptor when ``create`` (an existing
    one is kept) and opened with ``O_NOFOLLOW``. Raises :class:`TargetUnavailable`: ``missing``
    (the root or a component does not exist), ``link``, ``not_a_folder``, ``root_unreachable``
    or ``not_writable``. Only for ``_USE_DIR_FD`` platforms.
    """
    try:
        fd = os.open(root, _O_ROOT)
    except FileNotFoundError:
        raise TargetUnavailable("missing") from None
    except OSError:
        raise TargetUnavailable("root_unreachable") from None
    try:
        for part in parts:
            if create:
                try:
                    os.mkdir(part, dir_fd=fd)
                except FileExistsError:
                    pass
                except OSError:
                    raise TargetUnavailable("not_writable") from None
            try:
                child = os.open(part, _O_DIR, dir_fd=fd)
            except OSError as exc:
                raise TargetUnavailable(_open_failure(exc)) from None
            os.close(fd)
            fd = child
    except BaseException:
        os.close(fd)
        raise
    return fd


def _open_failure(exc: OSError) -> str:
    if exc.errno in _LINK_ERRNOS:
        return "link"
    if exc.errno == errno.ENOTDIR:
        return "not_a_folder"
    if exc.errno == errno.ENOENT:
        return "missing"
    return "not_writable"


def _still_in_place(root: Path, parts: Sequence[str], folder_fd: int) -> bool:
    """True when ``root/parts``, opened again without following links, is ``folder_fd``."""
    try:
        again = _open_folder(root, parts, create=False)
    except TargetUnavailable:
        return False
    try:
        now, held = os.fstat(again), os.fstat(folder_fd)
    finally:
        os.close(again)
    return (now.st_dev, now.st_ino) == (held.st_dev, held.st_ino)


def _on_disk_name(parent: Path, name: str) -> str:
    """``name`` as ``parent`` spells it on disk, when the file system found it in another case."""
    try:
        if not os.path.lexists(parent / name):
            return name
        entries = os.listdir(parent)
    except OSError:
        return name
    if name in entries:
        return name
    folded = unicodedata.normalize("NFC", name).casefold()
    for entry in entries:
        if unicodedata.normalize("NFC", entry).casefold() == folded:
            return entry
    return name


def _fdopen(fd: int, mode: Literal["rb", "wb"]) -> BinaryIO:
    """A buffered file object that owns ``fd``; ``fd`` is closed when this fails, never leaked.

    Built in two steps so the descriptor is closed exactly once: a failed ``FileIO`` leaves it
    open (closed here), a failed buffer closes it through the ``FileIO``.
    """
    try:
        raw = io.FileIO(fd, mode, closefd=True)
    except BaseException:
        os.close(fd)
        raise
    try:
        return io.BufferedWriter(raw) if mode == "wb" else io.BufferedReader(raw)
    except BaseException:
        raw.close()
        raise


def resolve_target(settings: Settings, *, create: bool) -> Target:
    """The documents folder (see the module docstring); raises :class:`TargetUnavailable`.

    With ``create`` false nothing is created: a missing subfolder is returned as it would be,
    after the existing part of it passed the same checks, and its nearest existing ancestor must
    be writable. Without ``dir_fd`` or Windows handles the reason is always
    ``unsupported_platform``.
    """
    if not (_USE_DIR_FD or _USE_WIN_HANDLES):
        raise TargetUnavailable("unsupported_platform")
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
    if sys.platform == "win32" and _USE_WIN_HANDLES and _win.remote(str(real_root)):
        # A network share: the server keeps the share modes the walk relies on (module docstring).
        raise TargetUnavailable("remote_root")
    parts = PurePosixPath(settings.uploads.subfolder).parts

    if create:
        # Created through descriptors or handles: a component swapped for a link is never
        # followed.
        if sys.platform == "win32" and _USE_WIN_HANDLES:
            try:
                _win.Folder.open(root_path, parts, create=True).close()
            except _win.Unavailable as exc:
                raise TargetUnavailable(exc.reason) from None
        else:
            os.close(_open_folder(root_path, parts, create=True))
    folder = root_path
    missing = False
    on_disk: list[str] = []
    try:
        for part in parts:
            if not missing:
                part = _on_disk_name(folder, part)
            on_disk.append(part)
            folder = folder / part
            if missing:
                continue
            if is_link(folder):
                raise TargetUnavailable("link")
            if not folder.exists():
                missing = True
                continue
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
    return Target(
        root_key=key,
        root_path=root_path,
        folder=folder,
        real_root=real_root,
        parts=tuple(on_disk),
    )


def writable_folder(settings: Settings) -> str | None:
    """The documents folder's full path when an upload could be written there now, else None.

    Creates nothing: this is what ``GET /status`` reports as ``index.uploads_folder``.
    """
    try:
        return str(resolve_target(settings, create=False).folder)
    except TargetUnavailable:
        return None


def _copy(source: Path, handle: IO[bytes]) -> None:
    with open(source, "rb") as src:
        shutil.copyfileobj(src, handle, _CHUNK)
    handle.flush()
    os.fsync(handle.fileno())


def write_exclusive(source: Path, target: Target, stem: str, extension: str) -> Path:
    """Copy ``source`` into the target folder under the first free candidate name; returns the path.

    Each name is created exclusively, so an existing file (or link) is never replaced. Raises
    :class:`NoFreeName` when every candidate is taken, :class:`TargetUnavailable` when the folder
    is a link, was moved or swapped (module docstring), and ``OSError`` when the copy fails; a
    failed copy removes its partial file.
    """
    if sys.platform == "win32" and _USE_WIN_HANDLES:
        return _write_windows(source, target, stem, extension)
    if not _USE_DIR_FD:
        raise TargetUnavailable("unsupported_platform")
    folder_fd = _open_folder(target.root_path, target.parts, create=True)
    try:
        for name in candidate_names(stem, extension):
            try:
                fd = os.open(name, _O_NEW_FILE, _FILE_MODE, dir_fd=folder_fd)
            except FileExistsError:
                continue
            try:
                with _fdopen(fd, "wb") as handle:
                    if not _still_in_place(target.root_path, target.parts, folder_fd):
                        raise TargetUnavailable("moved")
                    _copy(source, handle)
            except BaseException:
                with contextlib.suppress(OSError):
                    os.unlink(name, dir_fd=folder_fd)
                raise
            return target.folder / name
        raise NoFreeName()
    finally:
        os.close(folder_fd)


def _sha256_of(handle: IO[bytes]) -> str:
    digest = hashlib.sha256()
    while chunk := handle.read(_CHUNK):
        digest.update(chunk)
    return digest.hexdigest()


def remove_unchanged(root_path: str | Path, relpath: str, sha256: str) -> bool:
    """Delete ``root_path/relpath`` when it is the regular file with content ``sha256``.

    Returns False when the file (or its folder, or the root) is gone. Raises
    :class:`FileChanged` when the path is now a link or has a link on the way, is not a regular
    file, lies elsewhere, or has other content, and always without ``dir_fd`` or Windows handles
    (the file stays); ``OSError`` when it cannot be read or removed.
    """
    if not (_USE_DIR_FD or _USE_WIN_HANDLES):
        # No safe delete by path (module docstring); the agent writes nothing there either.
        raise FileChanged()
    root = Path(root_path)
    parts = PurePath(relpath).parts
    if not parts or PurePath(relpath).is_absolute() or any(p in ("", ".", "..") for p in parts):
        raise FileChanged()
    *dirs, name = parts
    if sys.platform == "win32" and _USE_WIN_HANDLES:
        return _remove_windows(root, dirs, name, sha256)
    try:
        folder_fd = _open_folder(root, dirs, create=False)
    except TargetUnavailable as exc:
        if exc.reason == "missing":
            return False
        if exc.reason == "root_unreachable":
            raise OSError(errno.EACCES, "root unreachable") from None
        raise FileChanged() from None
    try:
        try:
            fd = os.open(name, _O_READ_FILE, dir_fd=folder_fd)
        except FileNotFoundError:
            return False
        except OSError as exc:
            if exc.errno in _LINK_ERRNOS:
                raise FileChanged() from None
            raise
        with _fdopen(fd, "rb") as handle:
            held = os.fstat(handle.fileno())
            if not stat.S_ISREG(held.st_mode) or _sha256_of(handle) != sha256:
                raise FileChanged()
            now = os.stat(name, dir_fd=folder_fd, follow_symlinks=False)
            if (now.st_dev, now.st_ino) != (held.st_dev, held.st_ino):
                raise FileChanged()
            if not _still_in_place(root, dirs, folder_fd):
                raise FileChanged()
            os.unlink(name, dir_fd=folder_fd)
        return True
    finally:
        os.close(folder_fd)


if sys.platform == "win32":

    def _write_windows(source: Path, target: Target, stem: str, extension: str) -> Path:
        """:func:`write_exclusive` through held Windows handles (:mod:`._win`)."""
        try:
            folder = _win.Folder.open(target.root_path, target.parts, create=True)
        except _win.Unavailable as exc:
            raise TargetUnavailable(exc.reason) from None
        with folder:
            if not _win.same_path(
                _win.plain_path(folder.path), str(target.real_root.joinpath(*target.parts))
            ):
                # The root now leads elsewhere than when the target was checked.
                raise TargetUnavailable("moved")
            for name in candidate_names(stem, extension):
                try:
                    file = folder.create_file(name)
                except FileExistsError:
                    continue
                with file:
                    try:
                        if not folder.holds(file, name):
                            raise TargetUnavailable("moved")
                        with file.writer() as handle:
                            _copy(source, handle)
                    except BaseException:
                        with contextlib.suppress(OSError):
                            file.delete()
                        raise
                return target.folder / name
            raise NoFreeName()

    def _remove_windows(root: Path, dirs: Sequence[str], name: str, sha256: str) -> bool:
        """:func:`remove_unchanged` through held Windows handles (:mod:`._win`)."""
        try:
            folder = _win.Folder.open(root, dirs, create=False)
        except _win.Unavailable as exc:
            if exc.reason == "missing":
                return False
            if exc.reason == "root_unreachable":
                raise OSError(errno.EACCES, "root unreachable") from None
            raise FileChanged() from None
        with folder:
            try:
                file = folder.open_file(name)
            except FileNotFoundError:
                return False
            with file:
                if not file.is_regular() or not folder.holds(file, name):
                    raise FileChanged()
                with file.reader() as handle:
                    if _sha256_of(handle) != sha256:
                        raise FileChanged()
                if not folder.holds(file, name):
                    raise FileChanged()
                file.delete()
        return True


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
