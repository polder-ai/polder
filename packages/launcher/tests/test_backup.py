"""Tests for `polder backup` (#536, ADR 0032): what is in a backup and what never is, a backup made
while the databases are being written, the folders it refuses, no half backup after an error, and
the way back: the documented steps give the chats, settings, configuration, and projects back, and
the filesystem agent finds the text of a restored project again.

    uv run pytest packages/launcher/tests/test_backup.py -q
"""

from __future__ import annotations

import errno
import json
import os
import shutil
import sqlite3
import stat
import sys
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from polder_launcher import backup, cli
from polder_launcher.backup import MANIFEST_NAME, BackupError, make_backup
from polder_launcher.layout import Installation

PROJECT = "11111111-1111-4111-8111-111111111111"
CHAT_FILES = "22222222-2222-4222-9222-222222222222"
DOCUMENT = "33333333-3333-4333-a333-333333333333"
posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX modes and symlinks")


def _write(path: Path, text: str = "x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _threads(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE threads (id TEXT, title TEXT)")
    conn.execute("CREATE TABLE app_settings (key TEXT, value TEXT)")
    conn.execute("INSERT INTO threads VALUES ('t-1', 'A chat')")
    conn.execute("INSERT INTO app_settings VALUES ('assistant.name', 'Polder')")
    conn.commit()
    return conn


def _project(folder: Path) -> sqlite3.Connection:
    """A project as the agent keeps it, its last write still in the write-ahead log."""
    _write(folder / "files" / f"{DOCUMENT}.txt", "kiwi")
    _write(folder / "files" / "44444444-4444-4444-8444-444444444444.pdf.part")
    _write(folder / "index" / "project_documents.faiss")
    _write(folder / "media" / "ab" / "picture.png")
    conn = sqlite3.connect(folder / "project.db")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA wal_autocheckpoint=0")
    conn.execute("CREATE TABLE project_documents (id TEXT, full_text TEXT)")
    conn.execute("INSERT INTO project_documents VALUES (?, 'kiwi')", (DOCUMENT,))
    conn.commit()
    return conn


@pytest.fixture
def installation(tmp_path: Path) -> Installation:
    root = tmp_path / "program"
    _write(root / "tools" / "run-all.py", "# stub\n")
    return Installation(root=root, env={"POLDER_DATA_DIR": str(tmp_path / "data")})


@pytest.fixture
def running(installation: Installation) -> Iterator[list[sqlite3.Connection]]:
    """A running Polder with a filled data folder: its open databases (closed: it stopped)."""
    folder = Path(installation.env["POLDER_DATA_DIR"])
    opened = [_threads(folder / "db" / "threads.db")]
    _write(folder / "db" / "before-update" / "threads-000016.db", "an older copy")
    _write(folder / "config" / "polder.yaml", "language: nl\n")
    _write(folder / "config" / "agents" / "filesystem" / "config.yaml", "projects: {}\n")
    _write(folder / "branding" / "logo-1" / "logo.png")
    index = folder / "index" / "filesystem"
    opened += [_project(index / "projects" / name) for name in (PROJECT, CHAT_FILES)]
    opened.append(_project(index / "projects" / f".deleting-{PROJECT}-0011"))
    _write(index / "filesystem.db")
    _write(index / "fsdocs_HR.faiss")
    _write(index / "ephemeral" / PROJECT / "files" / "secret.txt", "incognito")
    _write(index / "uploads" / "staging" / "half.part")
    (index / "uploads" / "uploads.db").touch()
    opened.append(sqlite3.connect(index / "uploads" / "uploads.db"))
    opened[-1].execute("CREATE TABLE uploads (id TEXT)")
    _write(folder / "index" / "confluence" / "confluence.db")
    _write(folder / "models" / "model.gguf")
    _write(folder / "logs" / "api" / "api.log")
    _write(folder / "admin-token", "token")
    _write(folder / "state.json", "{}")
    yield opened
    for conn in opened:
        conn.close()


@pytest.fixture
def data(installation: Installation, running: list[sqlite3.Connection]) -> Path:
    """The data folder of the running Polder."""
    return Path(installation.env["POLDER_DATA_DIR"])


def _listing(folder: Path) -> list[str]:
    return sorted(p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file())


def _rows(database: Path, sql: str) -> list[Any]:
    with closing(sqlite3.connect(database)) as conn:
        return conn.execute(sql).fetchall()


def test_what_is_in_a_backup_and_nothing_else(
    installation: Installation, data: Path, tmp_path: Path
) -> None:
    result = make_backup(installation, str(tmp_path / "stick" / "backup"))
    target = result.target
    assert target.parent == tmp_path / "stick" / "backup"
    projects = "index/filesystem/projects"
    assert _listing(target) == sorted(
        [
            "db/threads.db",
            "config/polder.yaml",
            "config/agents/filesystem/config.yaml",
            "branding/logo-1/logo.png",
            "index/filesystem/uploads/uploads.db",
            MANIFEST_NAME,
            *(
                f"{projects}/{name}/{file}"
                for name in (PROJECT, CHAT_FILES)
                for file in ("project.db", f"files/{DOCUMENT}.txt", "media/ab/picture.png")
            ),
        ]
    )
    assert result.problems == []
    assert result.projects == 2


def test_the_manifest_lists_the_files_and_says_it_is_not_encrypted(
    installation: Installation, data: Path, tmp_path: Path
) -> None:
    target = make_backup(installation, str(tmp_path / "backup")).target
    manifest = json.loads((target / MANIFEST_NAME).read_text(encoding="utf-8"))
    assert (manifest["format"], manifest["encrypted"], manifest["complete"]) == (1, False, True)
    assert manifest["polder"] not in ("", "unknown")
    assert sorted(f["path"] for f in manifest["files"]) == [
        name for name in _listing(target) if name != MANIFEST_NAME
    ]
    assert all((target / f["path"]).stat().st_size == f["bytes"] for f in manifest["files"])
    assert manifest["parts"][0]["source"] == str(data / "db" / "threads.db")


@pytest.mark.parametrize("journal", ["DELETE", "WAL"])
def test_a_database_in_use_is_copied_as_of_its_last_commit(
    installation: Installation, data: Path, tmp_path: Path, journal: str
) -> None:
    with closing(sqlite3.connect(data / "db" / "threads.db")) as writer:
        writer.execute(f"PRAGMA journal_mode={journal}")
        writer.execute("INSERT INTO threads VALUES ('t-2', 'Committed')")
        writer.commit()
        writer.execute("INSERT INTO threads VALUES ('t-3', 'Not committed')")
        target = make_backup(installation, str(tmp_path / "backup")).target
        writer.rollback()
    copy = target / "db" / "threads.db"
    assert _rows(copy, "SELECT id FROM threads ORDER BY id") == [("t-1",), ("t-2",)]
    # One file each, also for the projects, whose rows were only in the write-ahead log.
    project = target / "index" / "filesystem" / "projects" / PROJECT / "project.db"
    assert _rows(project, "SELECT full_text FROM project_documents") == [("kiwi",)]
    left = ("-wal", "-shm", "-journal", ".raw")
    assert not [name for name in _listing(target) if name.endswith(left)]


def test_a_database_that_keeps_changing_is_copied_in_one_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "busy.db"
    with closing(sqlite3.connect(source)) as writer:
        writer.execute("CREATE TABLE t (a)")
        writer.executemany("INSERT INTO t VALUES (?)", [("x" * 3000,)] * 40)
        writer.commit()
        monkeypatch.setattr(backup, "_STEP_PAGES", 1)
        monkeypatch.setattr(backup, "_MAX_RESTARTS", 3)
        real = sqlite3.connect

        class Restless(sqlite3.Connection):
            """Somebody writes to the source after every step."""

            def backup(self, target: Any, *, pages: int = -1, progress: Any, **kw: Any) -> None:
                def write_then(*args: int) -> None:
                    if pages > 0:
                        writer.execute("UPDATE t SET a = a || 'y' WHERE rowid = 1")
                        writer.commit()
                    progress(*args)

                super().backup(target, pages=pages, progress=write_then, **kw)

        monkeypatch.setattr(
            backup.sqlite3, "connect", lambda *a, **k: real(*a, factory=Restless, **k)
        )
        backup.copy_database(source, tmp_path / "copy.db", lambda _copy: None)
    monkeypatch.undo()
    assert _rows(tmp_path / "copy.db", "SELECT count(*) FROM t") == [(40,)]
    assert _rows(tmp_path / "copy.db", "PRAGMA integrity_check") == [("ok",)]


def test_a_database_that_stays_locked_ends_with_an_error(
    installation: Installation, data: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(backup, "_BUSY_S", 0.01)
    with closing(sqlite3.connect(data / "db" / "threads.db")) as other:
        other.execute("BEGIN EXCLUSIVE")
        with pytest.raises(BackupError, match="stays locked"):
            make_backup(installation, str(tmp_path / "backup"))
    assert not (tmp_path / "backup").exists()


@posix_only
def test_the_backup_is_for_the_user_alone_also_in_a_shared_folder(
    installation: Installation, data: Path, tmp_path: Path
) -> None:
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(0o777)
    heard: list[str] = []
    before = os.umask(0)
    try:
        target = make_backup(installation, str(shared), heard.append).target
    finally:
        os.umask(before)
    assert target.parent == shared
    modes = {p: stat.S_IMODE(p.stat().st_mode) for p in (target, *target.rglob("*"))}
    assert {mode for p, mode in modes.items() if p.is_dir()} == {0o700}
    assert {mode for p, mode in modes.items() if p.is_file()} == {0o600}
    assert heard == []


@posix_only
def test_a_disk_without_permissions_is_named_before_anything_is_written(
    installation: Installation, data: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = Path.mkdir

    def no_modes(self: Path, mode: int = 0o777, **kwargs: Any) -> None:
        real(self, mode, **kwargs)
        self.chmod(0o777)

    monkeypatch.setattr(Path, "mkdir", no_modes)
    seen: list[tuple[str, list[str]]] = []

    def warn(text: str) -> None:
        seen.append((text, _listing(tmp_path / "stick")))

    make_backup(installation, str(tmp_path / "stick"), warn)
    assert any("can read" in text for text, _files in seen)
    assert all(files == [] for _text, files in seen)


def test_a_checkout_gives_the_same_layout(tmp_path: Path) -> None:
    root = tmp_path / "polder"
    _write(root / "polder.yaml", "threads:\n  databasePath: data/my.db\n")
    _write(root / ".env", "SECRET=1\n")
    agent = root / "agents" / "filesystem"
    _write(agent / "config.yaml", "projects:\n  dir: ${PROJECTS:-data/mine}\n")
    _write(agent / "config.example.yaml")
    _write(agent / "ocr.json", "{}")
    _threads(root / "data" / "my.db").close()
    _project(agent / "data" / "mine" / PROJECT).close()
    _write(root / "data" / "branding" / "logo-1" / "logo.png")
    names = _listing(make_backup(Installation(root=root, env={}), str(tmp_path / "backup")).target)
    assert {
        "db/my.db",
        "config/polder.yaml",
        "config/.env",
        "config/agents/filesystem/config.yaml",
        "config/agents/filesystem/ocr.json",
        "branding/logo-1/logo.png",
        f"index/filesystem/projects/{PROJECT}/project.db",
    } <= set(names)
    assert not [name for name in names if "example" in name]


def test_paths_elsewhere_are_found(installation: Installation, data: Path, tmp_path: Path) -> None:
    _threads(tmp_path / "elsewhere" / "chats.db").close()
    named = _write(tmp_path / "elsewhere" / "jira.yaml", "a: 1\n")
    installation.env["POLDER_THREADS_DATABASE_PATH"] = str(tmp_path / "elsewhere" / "chats.db")
    installation.env["POLDER_JIRA_CONFIG"] = str(named)
    names = _listing(make_backup(installation, str(tmp_path / "backup")).target)
    assert "db/chats.db" in names
    assert "config/from-environment/POLDER_JIRA_CONFIG/jira.yaml" in names


def test_configuration_named_only_in_the_env_file(
    installation: Installation, data: Path, tmp_path: Path
) -> None:
    elsewhere = tmp_path / "elsewhere"
    _write(elsewhere / "platform.yaml", "language: nl\n")
    _write(elsewhere / "files.yaml", "projects: {}\n")
    _write(elsewhere / "domains.yaml", "known: []\n")
    _write(
        installation.root / ".env",
        f"POLDER_CONFIG={elsewhere / 'platform.yaml'}\n"
        f'export POLDER_FILESYSTEM_CONFIG="{elsewhere / "files.yaml"}"\n'
        f"POLDER_JIRA_CONFIG={elsewhere / 'gone.yaml'}\n",
    )
    result = make_backup(installation, str(tmp_path / "backup"))
    names = _listing(result.target)
    place = "config/from-environment"
    assert f"{place}/POLDER_CONFIG/platform.yaml" in names
    assert f"{place}/POLDER_FILESYSTEM_CONFIG/files.yaml" in names
    assert f"{place}/POLDER_FILESYSTEM_CONFIG/domains.yaml" in names
    # What cannot be copied is said, and the backup does not count as complete.
    assert [p for p in result.problems if "POLDER_JIRA_CONFIG" in p and "gone.yaml" in p]


def test_the_target_must_be_outside_what_polder_indexes(
    installation: Installation, data: Path, tmp_path: Path
) -> None:
    documents = tmp_path / "documents"
    (documents / "team").mkdir(parents=True)
    _write(
        data / "config" / "agents" / "filesystem" / "config.yaml",
        "sources:\n  roots:\n"
        "    - {key: a, path: '${DOCUMENTS}', enabled: true}\n"
        f"    - {{key: b, path: '{(tmp_path / 'unplugged').as_posix()}', enabled: false}}\n",
    )
    _write(installation.root / ".env", f"DOCUMENTS={documents}\n")
    (installation.root / "agents" / "jira").mkdir(parents=True)
    exports = tmp_path / "jira-exports"
    exports.mkdir()
    _write(
        data / "config" / "agents" / "jira" / "config.yaml",
        f"pipeline:\n  exports_dir: '{exports.as_posix()}'\n",
    )
    before = _listing(tmp_path)
    for target in (documents, documents / "team" / "new", exports, tmp_path / "unplugged" / "x"):
        with pytest.raises(BackupError, match="that Polder indexes"):
            make_backup(installation, str(target))
    assert _listing(tmp_path) == before
    make_backup(installation, str(tmp_path / "documents-backup"))


def test_deleted_text_is_not_in_the_backup(
    installation: Installation, running: list[sqlite3.Connection], tmp_path: Path
) -> None:
    text = "deleted words " * 1000
    for connection in running:  # some builds of SQLite wipe deleted text by default
        connection.execute("PRAGMA secure_delete = OFF")
    running[0].execute("INSERT INTO threads VALUES ('t-9', ?)", (text,))
    running[0].commit()
    running[0].execute("DELETE FROM threads WHERE id = 't-9'")
    running[0].commit()
    running[1].execute("INSERT INTO project_documents VALUES ('gone', ?)", (text,))
    running[1].commit()
    running[1].execute("DELETE FROM project_documents WHERE id = 'gone'")
    running[1].commit()
    live = Path(installation.env["POLDER_DATA_DIR"]) / "db" / "threads.db"
    assert b"deleted words" in live.read_bytes()
    target = make_backup(installation, str(tmp_path / "backup")).target
    for name in _listing(target):
        assert b"deleted words" not in (target / name).read_bytes(), name


def test_a_damaged_chat_database_is_copied_as_it_is_and_named(
    installation: Installation, running: list[sqlite3.Connection], tmp_path: Path
) -> None:
    live = Path(installation.env["POLDER_DATA_DIR"]) / "db" / "threads.db"
    running[0].execute("CREATE TABLE other (a TEXT)")
    running[0].execute("INSERT INTO other VALUES ('x')")
    page = running[0].execute("SELECT rootpage FROM sqlite_master WHERE name = 'other'").fetchone()
    size = running[0].execute("PRAGMA page_size").fetchone()
    running[0].commit()
    running[0].close()
    with live.open("r+b") as file:
        file.seek((page[0] - 1) * size[0])
        file.write(b"\xff" * size[0])
    result = make_backup(installation, str(tmp_path / "backup"))
    assert [p for p in result.problems if "threads.db is damaged" in p]
    copy = result.target / "db" / "threads.db"
    assert _rows(copy, "SELECT id FROM threads") == [("t-1",)]
    assert not list(result.target.rglob("*.raw"))


def test_two_backups_in_one_folder_do_not_touch_each_other(
    installation: Installation, data: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(tmp_path / "stick" / "holiday.jpg")
    first = make_backup(installation, str(tmp_path / "stick")).target
    before = _listing(tmp_path / "stick")
    with monkeypatch.context() as patch:
        patch.setattr(backup.shutil, "copyfileobj", _full)
        with pytest.raises(BackupError, match="No space left"):
            make_backup(installation, str(tmp_path / "stick"))
    assert _listing(tmp_path / "stick") == before
    assert make_backup(installation, str(tmp_path / "stick")).target != first
    assert (first / MANIFEST_NAME).is_file()


def _full(*_args: object) -> None:
    raise OSError(errno.ENOSPC, "No space left on device")


def test_the_target_must_be_outside_polder(
    installation: Installation, data: Path, tmp_path: Path
) -> None:
    _write(tmp_path / "full" / "holiday.jpg")
    before = _listing(tmp_path)
    for target, why in [
        (tmp_path / "full" / "holiday.jpg", "is a file"),
        (data / "backup", "Polder's own data"),
        (data, "Polder's own data"),
        (tmp_path / "full" / ".." / "data" / "new" / "backup", "Polder's own data"),
        (installation.root / "backup", "installed in"),
    ]:
        with pytest.raises(BackupError, match=why):
            make_backup(installation, str(target))
    assert _listing(tmp_path) == before


@posix_only
def test_links_are_not_followed(installation: Installation, data: Path, tmp_path: Path) -> None:
    (tmp_path / "link").symlink_to(data / "logs")
    with pytest.raises(BackupError, match="Polder's own data"):
        make_backup(installation, str(tmp_path / "link" / "backup"))
    outside = _write(tmp_path / "outside" / "private.txt")
    files = data / "index" / "filesystem" / "projects" / PROJECT / "files"
    (files / "link.txt").symlink_to(outside)
    (data / "config" / "folder").symlink_to(outside.parent)
    (data / "config" / "extra.yaml").symlink_to(outside)
    result = make_backup(installation, str(tmp_path / "backup"))
    names = _listing(result.target)
    assert not [name for name in names if "link" in name or "private" in name]
    # Configuration kept elsewhere is copied; a linked folder is only named.
    assert "config/extra.yaml" in names
    assert len(result.warnings) == 2


@pytest.mark.parametrize("existed", [True, False])
def test_an_error_leaves_nothing_behind(
    installation: Installation,
    data: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    existed: bool,
) -> None:
    target = tmp_path / "backup"
    if existed:
        target.mkdir()

    monkeypatch.setattr(backup.shutil, "copyfileobj", _full)
    with pytest.raises(BackupError, match=r"no backup was made: .*No space left"):
        make_backup(installation, str(target))
    assert target.exists() is existed
    assert not existed or list(target.iterdir()) == []


def test_a_damaged_project_does_not_stop_the_rest(
    installation: Installation, data: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    damaged = "55555555-5555-4555-8555-555555555555"
    folder = data / "index" / "filesystem" / "projects" / damaged
    _write(folder / "project.db", "this is no database" * 100)
    _write(folder / "files" / f"{DOCUMENT}.txt")
    ctx = cli.Context(load=lambda: installation)
    assert cli.main(["backup", str(tmp_path / "backup")], ctx) == cli.EXIT_FAILED
    assert f"not complete: the database of project {damaged} is damaged" in capsys.readouterr().out
    (target,) = (tmp_path / "backup").iterdir()
    manifest = json.loads((target / MANIFEST_NAME).read_text(encoding="utf-8"))
    assert manifest["complete"] is False
    names = _listing(target)
    assert f"index/filesystem/projects/{damaged}/files/{DOCUMENT}.txt" in names
    assert f"index/filesystem/projects/{damaged}/project.db" not in names
    assert f"index/filesystem/projects/{PROJECT}/project.db" in names


def test_the_command_says_what_is_in_it_and_what_is_not(
    installation: Installation, data: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ctx = cli.Context(load=lambda: installation)
    assert cli.main(["backup", str(tmp_path / "backup")], ctx) == cli.EXIT_OK
    out = capsys.readouterr().out
    for text in ("chats, settings", "not encrypted", "passwords", "the models", "incognito"):
        assert text in out
    assert str(tmp_path / "backup") in out


def test_without_any_data_there_is_no_backup(installation: Installation, tmp_path: Path) -> None:
    with pytest.raises(BackupError, match="nothing to back up"):
        make_backup(installation, str(tmp_path / "backup"))
    assert not (tmp_path / "backup").exists()


def test_the_way_back(
    installation: Installation, running: list[sqlite3.Connection], data: Path, tmp_path: Path
) -> None:
    """The steps of "Put a backup back" in docs/install.md, on a data folder that went on."""
    target = make_backup(installation, str(tmp_path / "backup")).target
    running[0].execute("DELETE FROM threads")
    running[0].commit()
    _write(data / "config" / "polder.yaml", "broken")
    for conn in running:  # step 1: Polder stops
        conn.close()

    index = "index/filesystem"
    (tmp_path / "old").mkdir()
    for number, place in enumerate(
        ("db", "config", "branding", f"{index}/projects", f"{index}/uploads")
    ):
        (data / place).rename(tmp_path / "old" / str(number))
        shutil.copytree(target / place, data / place)

    assert _rows(data / "db" / "threads.db", "SELECT id FROM threads") == [("t-1",)]
    assert _rows(data / "db" / "threads.db", "SELECT value FROM app_settings") == [("Polder",)]
    assert (data / "config" / "polder.yaml").read_text(encoding="utf-8") == "language: nl\n"
    project = data / "index" / "filesystem" / "projects" / PROJECT
    assert (project / "files" / f"{DOCUMENT}.txt").read_text(encoding="utf-8") == "kiwi"
    assert _rows(project / "project.db", "SELECT full_text FROM project_documents") == [("kiwi",)]


def test_the_agent_finds_a_restored_project_again(
    installation: Installation, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the filesystem agent's own code: the counter this package writes is the one the agent
    reads, and a project whose index stayed out of the backup is found again."""
    np = pytest.importorskip("numpy")
    config = pytest.importorskip("polder_agent_filesystem.config")
    from polder_agent_filesystem.projects import search as search_mod
    from polder_agent_filesystem.projects.ingest import ingest_project
    from polder_agent_filesystem.projects.store import ProjectStore, open_project_db

    class Embedder:
        dimension = 4

        def embed(self, texts: list[str], show_progress_bar: object = None) -> Any:
            return np.ones((len(texts), 4), dtype="float32") / 2

    monkeypatch.setattr(search_mod, "get_query_embedder", lambda _config: Embedder())

    def settings(base: Path) -> Any:
        made = config.Settings()
        made.projects.dir = str(base / "index" / "filesystem" / "projects")
        made.media.dir = str(base / "media")
        made.logging.file = str(base / "logs" / "filesystem.log")
        return made

    live = settings(Path(installation.env["POLDER_DATA_DIR"]))
    paths = ProjectStore(live.projects).paths(PROJECT)
    with open_project_db(paths.db_path, create=True) as db:
        db.add_document(DOCUMENT, "txt", 4, "0" * 64)
        db.store_parsed(DOCUMENT, "The kiwi is green.", [])
        db.set_status(DOCUMENT, "indexing")
    # `indexing` when a job starts is a job that died: it is queued and parsed again.
    _write(paths.files_dir / f"{DOCUMENT}.txt", "The kiwi is green. " * 20)
    assert ingest_project(live, PROJECT, embedder=Embedder()).ready == 1
    assert search_mod.search_project(live, PROJECT, "kiwi", 3)

    restored = settings(make_backup(installation, str(tmp_path / "backup")).target)
    assert search_mod.search_project(restored, PROJECT, "kiwi", 3) == []
    with open_project_db(
        ProjectStore(restored.projects).paths(PROJECT).db_path, create=False
    ) as db:
        assert db.has_pending_work()  # so the agent queues a job at its start
    ingest_project(restored, PROJECT, embedder=Embedder())
    hits = search_mod.search_project(restored, PROJECT, "kiwi", 3)
    assert hits[0]["documentId"] == DOCUMENT
