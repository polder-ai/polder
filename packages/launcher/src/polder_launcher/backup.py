"""``polder backup <folder>``: a copy of what Polder cannot make again (#536, ADR 0032).

What goes in, always in the layout of a data directory, also from a checkout:

* ``db/threads.db``: chats, settings, roles, and the names of projects;
* ``config/``: ``polder.yaml``, ``.env``, and the agents' configuration;
* ``branding/``: the uploaded logo;
* ``index/filesystem/projects/<id>/``: the files of projects, chats, and inboxes;
* ``index/filesystem/uploads/uploads.db``: which files Polder itself put in the documents folder.

What stays out: the models, the logs, and the agents' databases and search indexes, which Polder
can download or build again; incognito sessions (only the projects folder is read, and in it only
folders named by a project id); and the tokens and state that a start makes again.
:data:`LEFT_OUT` says so in the output and in the manifest.

It works while Polder runs. Databases go through SQLite's online backup, so a change that is still
in the write-ahead log is in the copy and one that is not committed is not. ``threads.db`` goes
first: every document it names was stored before, so its file is still to come. A project's search
index could be torn by a job that writes it, so it is left out, and the copy of ``project.db`` asks
the filesystem agent to build it again from the stored text (``project_state.compaction``).

The backup is plain files, not encrypted. The folder must be new or empty, and may not lie in the
data folder or the installation. ``polder-backup.json`` is written last: a folder without it is not
a finished backup. When something fails, everything written is removed. Nothing here uses the
network or talks to the running Polder.
"""

from __future__ import annotations

import contextlib
import importlib.metadata
import json
import os
import re
import shutil
import sqlite3
import stat
import sys
from collections.abc import Callable, Iterator, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

import yaml

from polder_launcher.layout import ENV_FILE, Installation, LauncherError, env_file_value
from polder_sdk import paths
from polder_sdk.env import UnresolvedEnvVarError, resolve_env_refs

MANIFEST_NAME = "polder-backup.json"
MANIFEST_FORMAT = 1
FILESYSTEM = "filesystem"
#: What a file manager puts in a folder somebody only looked at: such a folder is still empty.
_FILE_MANAGER_FILES = frozenset({".DS_Store", "desktop.ini", "Thumbs.db"})
#: The configuration files an administrator writes in a checkout (all ignored by Git), by agent.
_AGENT_FILES = ("config.yaml", "domains.yaml", "libreoffice.json", "ocr.json")
#: A variable that names a configuration file elsewhere: POLDER_CONFIG, POLDER_JIRA_CONFIG.
_CONFIG_VARIABLE = re.compile(r"POLDER_(?:[A-Z0-9_]+_)?CONFIG")
#: A project id, as ``polder_agent_filesystem.projects.is_valid_id`` takes it: anything else in the
#: projects folder (a folder being deleted, somebody's own file) is not a project.
_PROJECT_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
_PROJECT_DB = "project.db"
#: The parts of a project that are copied as files. ``index/`` is built again.
_PROJECT_DIRS = ("files", "media")
#: Database pages per step (16 MB at SQLite's page size). Between two steps a writer gets its turn.
_STEP_PAGES = 4096
_STEP_PAUSE_S = 0.01
#: How often a write by Polder may restart the copy of a database before it is made in one step.
_MAX_RESTARTS = 20
#: How long to wait for a database that is locked, and how often.
_BUSY_S = 15.0
_MAX_WAITS = 2
#: SQLite's codes for a damaged database: one such project does not stop the backup of the rest.
_DAMAGED = frozenset({sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB})

LEFT_OUT = (
    "the models, the logs, and the search index of your documents, Confluence, and Jira: Polder "
    "can download or build them again",
    "incognito chats: they are never kept",
    "your own documents folder and the Confluence and Jira exports: copy those yourself",
)


class BackupError(LauncherError):
    """The backup was not made; the message says why."""


@dataclass
class Part:
    """One kind of data in the backup: where it is in it, and where it came from."""

    name: str
    path: str
    source: str
    files: int = 0
    bytes: int = 0


@dataclass(frozen=True)
class Sources:
    """Where this installation keeps what a backup holds (whether or not it exists)."""

    database: Path
    #: ``<data>/config``, or None in a checkout.
    config_dir: Path | None
    #: Single configuration files and their place under ``config/``.
    config_files: tuple[tuple[Path, str], ...]
    branding: Path
    projects: Path
    uploads_db: Path


@dataclass
class Result:
    target: Path
    parts: list[Part]
    #: How many projects have their files in the backup.
    projects: int = 0
    #: What is missing from the backup, or needs the user's eye.
    problems: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Where things are
# ---------------------------------------------------------------------------


def _variable(installation: Installation, name: str) -> str:
    """An environment variable as run-all sees it: the shell's, else the one in ``.env``."""
    value = installation.env.get(name, "").strip()
    return value or env_file_value(installation.root / ENV_FILE, name).strip()


def _yaml_section(file: Path, name: str) -> dict[str, Any]:
    """The mapping ``name`` of a configuration file; ``{}`` without the file or the section."""
    try:
        raw = yaml.safe_load(file.read_text(encoding="utf-8")) if file.is_file() else None
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise BackupError(f"cannot read {file}, which says where the data is: {exc}") from exc
    section = raw.get(name) if isinstance(raw, dict) else None
    return section if isinstance(section, dict) else {}


def _state_path(
    installation: Installation, value: object, *, base: Path, target: Path | None, what: str
) -> Path:
    """A configured path of something Polder writes, resolved as the services do it."""
    try:
        text = str(resolve_env_refs(str(value), installation.env))
        return Path(paths.relocate(text, checkout_base=base, target=target, folder="data"))
    except (UnresolvedEnvVarError, paths.DataDirError) as exc:
        raise BackupError(f"cannot tell where {what} is: {exc}") from exc


def find_sources(installation: Installation) -> Sources:
    """Where the data of ``installation`` is, from its configuration files."""
    root, env = installation.root, installation.env
    config_dir = paths.config_dir(env)

    def in_config(name: str) -> list[Path]:
        return [config_dir / name] if config_dir is not None else []

    def first(candidates: Sequence[Path]) -> Path:
        return next((c for c in candidates if c.is_file()), candidates[-1])

    named = _variable(installation, "POLDER_CONFIG")
    platform = first(
        [Path(named).expanduser()]
        if named
        else [
            *in_config(paths.PLATFORM_CONFIG_NAME),
            root / paths.PLATFORM_CONFIG_NAME,
            root / "polder.example.yaml",
        ]
    )
    database = _variable(installation, "POLDER_THREADS_DATABASE_PATH") or _yaml_section(
        platform, "threads"
    ).get("databasePath", "data/threads.db")

    agent_dir = root / "agents" / FILESYSTEM
    named = _variable(installation, "POLDER_FILESYSTEM_CONFIG")
    agent = first(
        [Path(named).expanduser()]
        if named
        else [
            *in_config(f"agents/{FILESYSTEM}/{paths.AGENT_CONFIG_NAME}"),
            agent_dir / paths.AGENT_CONFIG_NAME,
            agent_dir / "config.example.yaml",
        ]
    )
    index = paths.agent_index_dir(FILESYSTEM, env)

    def agent_path(section: str, default: str) -> Path:
        value = _yaml_section(agent, section).get("dir") or default
        what = f"{section}.dir in {agent}"
        return _state_path(installation, value, base=agent.parent, target=index, what=what)

    branding = paths.branding_dir(env)
    return Sources(
        database=_state_path(
            installation,
            database,
            base=root,
            target=paths.db_dir(env),
            what=f"threads.databasePath in {platform}",
        ),
        config_dir=config_dir,
        config_files=tuple(_config_files(installation, config_dir)),
        branding=branding if branding is not None else root / "data" / "branding",
        projects=agent_path("projects", "data/projects"),
        uploads_db=agent_path("uploads", "data/uploads") / "uploads.db",
    )


def _config_files(
    installation: Installation, config_dir: Path | None
) -> Iterator[tuple[Path, str]]:
    """Configuration outside ``<data>/config``: in the checkout, and named by a variable."""
    root = installation.root
    local = [(root / paths.PLATFORM_CONFIG_NAME, paths.PLATFORM_CONFIG_NAME)]
    local.append((root / ENV_FILE, ENV_FILE))
    for agent in sorted((root / "agents").glob("*/")):
        local += [(agent / name, f"agents/{agent.name}/{name}") for name in _AGENT_FILES]
    for source, place in local:
        # The data directory's own file wins, as it does for the services.
        if source.is_file() and not (config_dir is not None and (config_dir / place).exists()):
            yield source, place
    for name in sorted(installation.env):
        if _CONFIG_VARIABLE.fullmatch(name) and installation.env[name].strip():
            source = Path(installation.env[name].strip()).expanduser()
            if source.is_file():
                yield source, f"from-environment/{name}/{source.name}"


# ---------------------------------------------------------------------------
# The target
# ---------------------------------------------------------------------------


def _inside(path: Path, folder: Path) -> bool:
    """Whether the resolved ``path`` is ``folder`` or lies in it (by file identity, so another
    spelling of the same folder counts too)."""
    if not folder.exists():
        return False
    for candidate in (path, *path.parents):
        with contextlib.suppress(OSError):
            if candidate.exists() and candidate.samefile(folder):
                return True
    return False


def check_target(raw: str, installation: Installation, sources: Sources) -> Path:
    """The absolute folder for the backup; raises :class:`BackupError` when it cannot be used."""
    if not raw.strip():
        raise BackupError("name a folder for the backup")
    try:
        target = Path(raw).expanduser().resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise BackupError(f"cannot use {raw} for the backup: {exc}") from exc
    data = installation.data_dir or installation.root / "data"
    for folder in (data, sources.projects, sources.branding):
        if _inside(target, folder):
            raise BackupError(
                f"{target} lies in Polder's own data ({folder}). Choose a folder outside it, best "
                "on another disk"
            )
    if _inside(target, installation.root):
        raise BackupError(
            f"{target} lies in the folder Polder is installed in ({installation.root}), which an "
            "update replaces. Choose another folder, with its full path"
        )
    try:
        if target.exists() and not target.is_dir():
            raise BackupError(f"{target} is a file, not a folder")
        if target.is_dir():
            held = [entry for entry in os.listdir(target) if entry not in _FILE_MANAGER_FILES]
            if held:
                raise BackupError(f"{target} is not empty. Name a new or an empty folder")
    except OSError as exc:
        raise BackupError(f"cannot look at {target}: {exc.strerror or exc}") from exc
    return target


# ---------------------------------------------------------------------------
# Copying
# ---------------------------------------------------------------------------


def _private_file(path: Path) -> int:
    """Create ``path``, which must not exist, for the user alone; its descriptor."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    return os.open(path, flags, 0o600)


def _database_uri(path: Path) -> str:
    """``path`` for SQLite, opened only when it exists. ``Path.as_uri`` puts the server of a network
    path where SQLite accepts none."""
    text = path.as_posix()
    return f"file://{'' if text.startswith('/') else '/'}{quote(text, safe='/:')}?mode=rw"


class _KeepsChanging(Exception):
    """Polder writes to the database faster than it can be copied in steps."""


def copy_database(source: Path, target: Path, after: Callable[[sqlite3.Connection], None]) -> None:
    """Copy a database that may be in use to the new file ``target``, as one file without a
    write-ahead log. ``after`` may change the copy."""
    last = sys.maxsize
    restarts = waits = 0
    in_steps = True

    def progress(status: int, remaining: int, _total: int) -> None:
        nonlocal last, restarts, waits
        if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            waits += 1  # each took _BUSY_S already; sqlite3 itself would go on forever
            if waits >= _MAX_WAITS:
                raise TimeoutError(f"{source} stays locked by another program")
        elif in_steps and remaining >= last:
            restarts += 1
            if restarts > _MAX_RESTARTS:
                raise _KeepsChanging
        last = remaining

    with contextlib.closing(
        sqlite3.connect(_database_uri(source), uri=True, timeout=_BUSY_S)
    ) as live:
        os.close(_private_file(target))
        with contextlib.closing(sqlite3.connect(target)) as copy:
            try:
                live.backup(copy, pages=_STEP_PAGES, progress=progress, sleep=_STEP_PAUSE_S)
            except _KeepsChanging:
                in_steps = False
                live.backup(copy, progress=progress)
            copy.execute("PRAGMA journal_mode=DELETE")
            after(copy)
            copy.commit()


def _build_index_again(copy: sqlite3.Connection) -> None:
    """Ask the filesystem agent to build the search index of a restored project: it does so at its
    start for a project whose ``compaction`` counter is above 0 (its ``projects/store.py``)."""
    copy.execute(
        "CREATE TABLE IF NOT EXISTS project_state (key TEXT PRIMARY KEY, value INTEGER NOT NULL)"
    )
    copy.execute(
        "INSERT INTO project_state (key, value) VALUES ('compaction', 1) "
        "ON CONFLICT (key) DO UPDATE SET value = value + 1"
    )


def _unchanged(_copy: sqlite3.Connection) -> None:
    pass


class _Backup:
    """The backup being written: counts its files, and knows what to remove when it fails."""

    def __init__(self, target: Path) -> None:
        self.target = target
        self.files: list[dict[str, Any]] = []
        self.result = Result(target=target, parts=[])
        #: What is being copied, for the message of an error that does not say it.
        self.current: Path | None = None

    def part(self, name: str, path: str, source: Path) -> Part:
        part = Part(name, path, str(source))
        self.result.parts.append(part)
        return part

    def _count(self, part: Part, place: str) -> None:
        size = (self.target / place).stat().st_size
        self.files.append({"path": place, "bytes": size})
        part.files += 1
        part.bytes += size

    def file(self, part: Part, source: Path, place: str) -> None:
        """Copy one file; one that went away meanwhile (a document was deleted) is no error."""
        target = self.target / place
        self.current = source
        try:
            reader = source.open("rb")
        except FileNotFoundError:
            return
        with reader:
            target.parent.mkdir(parents=True, exist_ok=True)
            with os.fdopen(_private_file(target), "wb") as writer:
                shutil.copyfileobj(reader, writer, 1024 * 1024)
        self._count(part, place)

    def database(
        self,
        part: Part,
        source: Path,
        place: str,
        after: Callable[[sqlite3.Connection], None] = _unchanged,
    ) -> None:
        target = self.target / place
        self.current = source
        target.parent.mkdir(parents=True, exist_ok=True)
        copy_database(source, target, after)
        self._count(part, place)

    def tree(self, part: Part, source: Path, place: str, *, follow_files: bool = False) -> None:
        """Copy the files in ``source``, never through a linked folder. ``follow_files``: a linked
        file is copied as the file it leads to (a configuration kept elsewhere)."""
        try:
            entries = sorted(os.scandir(source), key=lambda entry: entry.name)
        except FileNotFoundError:
            return
        for entry in entries:
            below = f"{place}/{entry.name}"
            linked = entry.is_symlink() or entry.is_junction()
            if entry.is_dir(follow_symlinks=False) and not linked:
                self.tree(part, Path(entry.path), below, follow_files=follow_files)
            elif entry.is_file(follow_symlinks=follow_files) and not entry.name.endswith(".part"):
                self.file(part, Path(entry.path), below)
            elif linked:
                self.result.warnings.append(f"{entry.path} is a link and is not in the backup")

    def projects(self, source: Path) -> None:
        place = f"index/{FILESYSTEM}/projects"
        part = self.part("files of projects, chats, and inboxes", place, source)
        try:
            entries = sorted(os.scandir(source), key=lambda entry: entry.name)
        except FileNotFoundError:
            return
        for entry in entries:
            if _PROJECT_ID.fullmatch(entry.name) is None:
                continue
            if entry.is_symlink() or entry.is_junction() or not entry.is_dir():
                continue
            self._project(part, Path(entry.path), f"{place}/{entry.name}")

    def _project(self, part: Part, source: Path, place: str) -> None:
        database = source / _PROJECT_DB
        try:
            self.database(part, database, f"{place}/{_PROJECT_DB}", _build_index_again)
        except sqlite3.Error as exc:
            if not database.exists():  # deleted while the backup ran, or never finished
                shutil.rmtree(self.target / place, ignore_errors=True)
                return
            if (getattr(exc, "sqlite_errorcode", 0) & 0xFF) not in _DAMAGED:
                raise
            (self.target / place / _PROJECT_DB).unlink(missing_ok=True)
            self.result.problems.append(
                f"the database of project {source.name} is damaged ({exc}): only its files are in "
                "the backup"
            )
        for name in _PROJECT_DIRS:
            self.tree(part, source / name, f"{place}/{name}")
        self.result.projects += 1

    def manifest(self, installation: Installation) -> None:
        bundle = installation.bundle.bundle
        content = {
            "format": MANIFEST_FORMAT,
            "polder": (bundle.release if bundle is not None else "") or _version(),
            "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "encrypted": False,
            "complete": not self.result.problems,
            "problems": self.result.problems,
            "parts": [asdict(part) for part in self.result.parts],
            "left_out": list(LEFT_OUT),
            "files": self.files,
        }
        with os.fdopen(_private_file(self.target / MANIFEST_NAME), "w", encoding="utf-8") as out:
            json.dump(content, out, indent=2, ensure_ascii=False)
            out.write("\n")

    def remove(self, *, folder: bool) -> None:
        """Remove what was written, and the target itself when this backup made it."""
        for name in ("db", "config", "branding", "index"):
            shutil.rmtree(self.target / name, ignore_errors=True)
        with contextlib.suppress(OSError):
            (self.target / MANIFEST_NAME).unlink(missing_ok=True)
            if folder:
                self.target.rmdir()


def _version() -> str:
    try:
        return importlib.metadata.version("polder-launcher")
    except importlib.metadata.PackageNotFoundError:
        return "unknown"


def make_backup(installation: Installation, folder: str) -> Result:
    """Write the backup of ``installation`` into ``folder``.

    Raises:
        BackupError: nothing was backed up (and nothing is left behind); the message says why.
    """
    sources = find_sources(installation)
    target = check_target(folder, installation, sources)
    existed = target.is_dir()
    backup = _Backup(target)
    try:
        paths.ensure_private_dir(target)
        if sources.database.is_file():
            part = backup.part(
                "chats, settings, roles, and project names",
                f"db/{sources.database.name}",
                sources.database,
            )
            backup.database(part, sources.database, part.path)
        else:
            backup.result.problems.append(f"there is no database with chats at {sources.database}")
        config = backup.part("configuration", "config", sources.config_dir or installation.root)
        if sources.config_dir is not None:
            backup.tree(config, sources.config_dir, "config", follow_files=True)
        for source, place in sources.config_files:
            backup.file(config, source, f"config/{place}")
        branding = backup.part("the uploaded logo", "branding", sources.branding)
        backup.tree(branding, sources.branding, "branding")
        backup.projects(sources.projects)
        if sources.uploads_db.is_file():
            records = backup.part(
                "the list of files Polder added to your documents folder",
                f"index/{FILESYSTEM}/uploads/uploads.db",
                sources.uploads_db,
            )
            backup.database(records, sources.uploads_db, records.path)
        if not backup.files:
            data = installation.data_dir or installation.root / "data"
            raise BackupError(f"there is nothing to back up: no Polder data in {data}")
        backup.manifest(installation)
        backup.result.warnings += _privacy_warnings(target)
    except (OSError, sqlite3.Error) as exc:
        backup.remove(folder=not existed)
        copying = f" while copying {backup.current}" if backup.current is not None else ""
        raise BackupError(
            f"no backup was made: {exc}{copying}. What was already written to {target} is removed"
        ) from exc
    except BaseException:  # also Ctrl+C: half a copy of the chats must not stay behind
        backup.remove(folder=not existed)
        raise
    return backup.result


def _privacy_warnings(target: Path) -> list[str]:
    """Whether others on this computer can read the backup: an existing folder keeps its
    permissions, and a USB stick often has none."""
    problems = paths.private_dir_problems(target)
    if sys.platform != "win32" and stat.S_IMODE((target / MANIFEST_NAME).stat().st_mode) & 0o077:
        problems.append(f"other users of this computer can read {target}")
    return problems
