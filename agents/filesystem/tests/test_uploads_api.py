"""The /uploads routes end to end: write into the documents folder, status, delete, token.

Everything runs offline in tmp_path with synthetic text files. The scheduler is a stub that
counts run requests; pipeline progress and file rows are written into the agent's database the
way a run would.
"""

from __future__ import annotations

import errno
import hashlib
import io
import logging
import os
import string
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from polder_agent_filesystem.config import ParserExtensionConfig, SourceRootConfig
from polder_agent_filesystem.server.app import create_app
from polder_agent_filesystem.storage.database import Database
from polder_agent_filesystem.storage.models import ScannedFile
from polder_agent_filesystem.uploads import api as uploads_api
from polder_agent_filesystem.uploads import store as uploads_store
from polder_agent_filesystem.uploads.api import NAME_HEADER
from polder_agent_filesystem.uploads.store import RECORDS_FILE, STAGING_DIR

if sys.platform == "win32":
    import _winapi

    from polder_agent_filesystem.uploads import _win

UID = "4fad7e92-5061-4283-bedf-4a5b6c7d8e9f"
UID2 = "50be8fa3-6172-4394-8fe0-5b6c7d8e9fa0"
#: The bearer token these tests configure (a test value, not a secret).
TOKEN = "test-only-projects-token-0123456789"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
TEXT = b"Kiwi growers in the valley harvest in May. The kiwi crop was large this year.\n" * 3

#: Tests that need a successful write: directory descriptors (Linux, macOS) or Windows handles.
dir_fd_only = pytest.mark.skipif(
    not (uploads_store._USE_DIR_FD or uploads_store._USE_WIN_HANDLES),
    reason="no dir_fd or Windows handles here: uploads to the folder are refused",
)


class _Scheduler:
    """Counts run requests instead of starting pipeline runs."""

    is_running = False

    def __init__(self) -> None:
        self.requests = 0

    def request_run(self) -> str:
        self.requests += 1
        return "started"


async def _no_job(project_id: str) -> int:
    return 0


@pytest.fixture
def settings(projects_settings, tmp_path):
    first = tmp_path / "shared" / "first"
    second = tmp_path / "shared" / "second"
    first.mkdir(parents=True)
    second.mkdir(parents=True)
    projects_settings.sources.roots = [
        SourceRootConfig(key="off", path=str(tmp_path / "shared" / "disabled"), enabled=False),
        SourceRootConfig(key="first", path=str(first)),
        SourceRootConfig(key="second", path=str(second)),
    ]
    projects_settings.uploads.dir = str(tmp_path / "data" / "uploads")
    projects_settings.parsers.extensions = {
        "txt": ParserExtensionConfig(),
        "pdf": ParserExtensionConfig(),
        "md": ParserExtensionConfig(enabled=False),
    }
    return projects_settings


def _folder(settings: Any) -> Path:
    return Path(settings.sources.roots[1].path) / "Polder uploads"


def _staging(settings: Any) -> Path:
    return Path(settings.uploads.dir) / STAGING_DIR


@pytest.fixture
def db():
    database = Database(":memory:")
    database.initialize()
    yield database
    database.close()


@pytest.fixture
def scheduler() -> _Scheduler:
    return _Scheduler()


def _client(settings: Any, db: Database, scheduler: Any, token: str | None = TOKEN) -> TestClient:
    app = create_app(settings, db, scheduler, projects_token=token, projects_runner=_no_job)
    return TestClient(app, raise_server_exceptions=False)


@pytest.fixture
def client(settings, db, scheduler):
    with _client(settings, db, scheduler) as test_client:
        yield test_client


def _put(
    client: TestClient,
    body: bytes = TEXT,
    name: str = "Kiwi report.txt",
    ext: str = "txt",
    uid: str = UID,
    headers: dict[str, str] | None = None,
) -> Any:
    return client.put(
        f"/uploads/{uid}",
        params={"ext": ext},
        content=body,
        headers={
            **AUTH,
            "Content-Type": "application/octet-stream",
            NAME_HEADER: quote(name, safe=""),
            **(headers or {}),
        },
    )


# --- token ---------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "headers",
    [{}, {"Authorization": "Bearer wrong-token-0123456789"}, {"Authorization": f"Basic {TOKEN}"}],
)
def test_without_the_token_the_routes_refuse_and_the_body_never_lands(
    client, settings, headers, scheduler
):
    response = client.put(f"/uploads/{UID}", params={"ext": "txt"}, content=TEXT, headers=headers)
    assert response.status_code == 401
    assert response.json() == {"detail": "unauthorized"}
    assert client.get(f"/uploads/{UID}", headers=headers).status_code == 401
    assert client.delete(f"/uploads/{UID}", headers=headers).status_code == 401
    # Prefix tricks are refused too, never routed around the middleware.
    assert client.get(f"//uploads/{UID}", headers=headers).status_code in (401, 404)
    assert client.get(f"/Uploads/{UID}", headers=headers).status_code in (401, 404)
    assert not _folder(settings).exists()
    assert not _staging(settings).exists()
    assert scheduler.requests == 0


def test_without_a_configured_token_the_routes_answer_503(settings, db, scheduler):
    with _client(settings, db, scheduler, token=None) as client:
        for method in ("PUT", "GET", "DELETE"):
            response = client.request(method, f"/uploads/{UID}?ext=txt", headers=AUTH, content=b"x")
            assert response.status_code == 503, method
            assert response.json() == {"detail": "projects_unavailable"}
        assert client.get("/v1/status").json()["index"]["uploads_folder"] is None
    assert not _folder(settings).exists()


def test_with_projects_switched_off_the_routes_answer_503(settings, db, scheduler):
    settings.projects.enabled = False
    with _client(settings, db, scheduler) as client:
        assert _put(client).status_code == 503
    assert not _folder(settings).exists()


# --- the write -----------------------------------------------------------------------------------


@dir_fd_only
def test_an_upload_lands_in_the_subfolder_of_the_first_enabled_root(client, settings, scheduler):
    response = _put(client)
    assert response.status_code == 202, response.text
    body = response.json()
    assert body == {
        "id": UID,
        "status": "waiting",
        "storedName": "Kiwi report.txt",
        "sha256": hashlib.sha256(TEXT).hexdigest(),
        "sizeBytes": len(TEXT),
    }
    stored = _folder(settings) / "Kiwi report.txt"
    assert stored.read_bytes() == TEXT
    assert not any(Path(settings.sources.roots[2].path).iterdir())  # the second root: untouched
    assert scheduler.requests == 1
    assert not any(_staging(settings).iterdir())  # the staging file is gone
    assert (Path(settings.uploads.dir) / RECORDS_FILE).is_file()


@dir_fd_only
def test_the_client_name_never_leaves_the_folder(client, settings):
    response = _put(client, name="../../../outside/CON.txt")
    assert response.status_code == 202, response.text
    assert response.json()["storedName"] == "CON_.txt"
    assert [p.name for p in _folder(settings).iterdir()] == ["CON_.txt"]
    assert not (Path(settings.sources.roots[1].path).parent / "outside").exists()


@dir_fd_only
def test_a_taken_name_gets_a_number_and_nothing_is_overwritten(client, settings):
    folder = _folder(settings)
    folder.mkdir()
    (folder / "Kiwi report.txt").write_bytes(b"a colleague's file\n" * 10)
    first = _put(client)
    second = _put(client, uid=UID2)
    assert first.json()["storedName"] == "Kiwi report (2).txt"
    assert second.json()["storedName"] == "Kiwi report (3).txt"
    assert (folder / "Kiwi report.txt").read_bytes() == b"a colleague's file\n" * 10
    assert (folder / "Kiwi report (2).txt").read_bytes() == TEXT


@dir_fd_only
def test_the_same_id_twice_is_a_conflict(client, settings):
    assert _put(client).status_code == 202
    response = _put(client, name="other.txt")
    assert response.status_code == 409
    assert response.json() == {"detail": "exists"}
    assert [p.name for p in _folder(settings).iterdir()] == ["Kiwi report.txt"]


@dir_fd_only
@pytest.mark.parametrize("target", ["inside", "outside"])
def test_a_linked_subfolder_is_refused(client, settings, tmp_path, target):
    root = Path(settings.sources.roots[1].path)
    elsewhere = root / "real" if target == "inside" else tmp_path / "elsewhere"
    elsewhere.mkdir()
    try:
        os.symlink(elsewhere, _folder(settings), target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symbolic links are not available here")
    assert client.get("/v1/status").json()["index"]["uploads_folder"] is None
    response = _put(client)
    assert response.status_code == 409
    assert response.json() == {"detail": "target_unavailable"}
    assert not any(elsewhere.iterdir())


def _refuse_as_network_share(monkeypatch: pytest.MonkeyPatch, *, only_create: bool) -> None:
    """``resolve_target`` refuses like a root on a network share (on any platform)."""
    real = uploads_store.resolve_target

    def refuse(settings: Any, *, create: bool) -> Any:
        if create or not only_create:
            raise uploads_store.TargetUnavailable("remote_root")
        return real(settings, create=create)

    monkeypatch.setattr(uploads_api, "resolve_target", refuse)


def test_a_network_share_is_refused_with_its_own_detail_before_the_body(
    client, settings, scheduler, monkeypatch
):
    _refuse_as_network_share(monkeypatch, only_create=False)
    response = _put(client)
    assert response.status_code == 409
    # Refused by design (#251), not for now: the gateway tells the user so (#424).
    assert response.json() == {"detail": "remote_root"}
    assert not _folder(settings).exists()
    assert not _staging(settings).exists()
    assert scheduler.requests == 0


@dir_fd_only
def test_a_network_share_at_the_write_is_refused_with_its_own_detail(
    client, settings, scheduler, monkeypatch
):
    _refuse_as_network_share(monkeypatch, only_create=True)
    response = _put(client)
    assert response.status_code == 409
    assert response.json() == {"detail": "remote_root"}
    assert not _folder(settings).exists()
    assert not any(_staging(settings).iterdir())
    assert scheduler.requests == 0


# --- a folder swapped for a link during the write or the delete -----------------------------------


@pytest.fixture
def write_mode() -> str:
    """The store's only way to write: directory descriptors (Linux, macOS)."""
    if not uploads_store._USE_DIR_FD:
        pytest.skip("no dir_fd on this platform")
    return "dir_fd"


def _symlinks_or_skip(tmp_path: Path) -> None:
    probe = tmp_path / "probe-link"
    try:
        os.symlink(tmp_path, probe, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symbolic links are not available here")
    probe.unlink()


def _swap_for_link(folder: Path, outside: Path) -> Path:
    """Move ``folder`` aside and put a link to ``outside`` in its place; returns the moved one."""
    moved = folder.with_name(f"{folder.name} (moved)")
    folder.rename(moved)
    os.symlink(outside, folder, target_is_directory=True)
    return moved


def test_a_folder_swapped_for_a_link_after_the_check_is_refused(
    client, settings, tmp_path, monkeypatch, write_mode
):
    _symlinks_or_skip(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    _folder(settings).mkdir()
    real_stem = uploads_api.stored_stem

    def swap_then_name(name: str, extension: str) -> str:
        # Runs after resolve_target checked the folder and before the file is created.
        _swap_for_link(_folder(settings), outside)
        return real_stem(name, extension)

    monkeypatch.setattr(uploads_api, "stored_stem", swap_then_name)
    response = _put(client)
    assert response.status_code == 409
    assert response.json() == {"detail": "target_unavailable"}
    assert not any(outside.iterdir())


def test_a_folder_swapped_for_a_link_while_the_file_is_created_is_refused(
    client, settings, tmp_path, monkeypatch, write_mode
):
    _symlinks_or_skip(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    real_names = uploads_store.candidate_names
    moved: list[Path] = []

    def swap_then_names(stem: str, extension: str):
        # Runs once the folder is open (dir_fd) or just before the file is created by path.
        moved.append(_swap_for_link(_folder(settings), outside))
        return real_names(stem, extension)

    monkeypatch.setattr(uploads_store, "candidate_names", swap_then_names)
    response = _put(client)
    assert response.status_code == 409
    assert response.json() == {"detail": "target_unavailable"}
    assert not any(outside.iterdir())
    assert not any(moved[0].iterdir())  # the file created before the check is gone again


def test_delete_through_a_folder_swapped_for_a_link_is_refused(
    client, settings, tmp_path, monkeypatch, write_mode
):
    _symlinks_or_skip(tmp_path)
    assert _put(client).status_code == 202
    outside = tmp_path / "outside"
    outside.mkdir()
    victim = outside / "Kiwi report.txt"
    victim.write_bytes(TEXT)  # same name and content, but not the file the agent wrote
    real_hash = uploads_store._sha256_of
    moved: list[Path] = []

    def hash_then_swap(handle):
        digest = real_hash(handle)
        # After the content check, before the unlink.
        moved.append(_swap_for_link(_folder(settings), outside))
        return digest

    monkeypatch.setattr(uploads_store, "_sha256_of", hash_then_swap)
    response = client.delete(f"/uploads/{UID}", headers=AUTH)
    assert response.status_code == 409
    assert response.json() == {"detail": "changed"}
    assert victim.read_bytes() == TEXT
    assert (moved[0] / "Kiwi report.txt").read_bytes() == TEXT
    assert _status(client)["storedName"] == "Kiwi report.txt"  # the record stays


@pytest.mark.parametrize(
    ("code", "status"), [(errno.ENOSPC, 507), (errno.EACCES, 409), (errno.ENAMETOOLONG, 409)]
)
@dir_fd_only
def test_a_failed_write_is_refused_without_the_path_in_the_log(
    client, settings, monkeypatch, caplog, code, status
):
    secret = "/srv/secret-share/Polder uploads/Kiwi report.txt"

    def fail(source, handle):
        handle.write(b"partial")
        raise OSError(code, os.strerror(code), secret)

    monkeypatch.setattr(uploads_store, "_copy", fail)
    caplog.set_level(logging.DEBUG)
    response = _put(client)
    assert response.status_code == status
    assert response.json() == {"detail": "write_failed"}
    assert not any(_folder(settings).iterdir())  # the partial file is removed
    assert not any(_staging(settings).iterdir())
    messages = [record.getMessage() for record in caplog.records]
    assert any(errno.errorcode[code] in message for message in messages)
    assert not any("secret-share" in message for message in messages)
    assert not any(record.exc_info for record in caplog.records)


@dir_fd_only
def test_a_file_at_the_staging_path_is_a_write_failure_not_an_existing_upload(
    client, settings, caplog
):
    staging = _staging(settings)
    staging.parent.mkdir(parents=True, exist_ok=True)
    staging.write_bytes(b"not a folder")
    caplog.set_level(logging.DEBUG)
    response = _put(client)
    assert response.status_code == 409
    assert response.json() == {"detail": "write_failed"}
    assert any("the write to the staging folder failed" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize(
    ("code", "status"), [(errno.ENOSPC, 507), (errno.EIO, 409), (errno.EACCES, 409)]
)
@pytest.mark.parametrize("step", ["mkdir", "open", "sniff"])
@dir_fd_only
def test_a_failed_staging_write_is_refused_without_the_path_in_the_log(
    client, settings, monkeypatch, caplog, code, status, step
):
    secret = "/srv/secret-share/staging/4fad7e92.part"

    def fail(*args, **kwargs):
        raise OSError(code, os.strerror(code), secret)

    if step == "mkdir":
        real_mkdir = Path.mkdir
        staging_path = _staging(settings)

        def failing_mkdir(self, *args, **kwargs):
            if self == staging_path:
                fail()
            return real_mkdir(self, *args, **kwargs)

        monkeypatch.setattr(Path, "mkdir", failing_mkdir)
    elif step == "open":
        real_open = open

        def failing_open(path, mode="r", *args, **kwargs):
            if str(path).endswith(".part"):
                fail()
            return real_open(path, mode, *args, **kwargs)

        monkeypatch.setattr(uploads_api, "open", failing_open, raising=False)
    else:
        monkeypatch.setattr(uploads_api, "sniff_matches_extension", fail)
    caplog.set_level(logging.DEBUG)
    response = _put(client)
    assert response.status_code == status
    assert response.json() == {"detail": "write_failed"}
    assert not _folder(settings).exists()  # nothing reached the documents folder
    staging = _staging(settings)
    assert not staging.exists() or not any(staging.iterdir())  # no staging file stays
    messages = [record.getMessage() for record in caplog.records]
    assert any(errno.errorcode[code] in message for message in messages)
    assert not any("secret-share" in message for message in messages)
    assert not any(record.exc_info for record in caplog.records)


@dir_fd_only
def test_a_failed_record_removes_the_file_and_a_failed_removal_logs_only_the_id(
    client, settings, monkeypatch, caplog
):
    secret = "/srv/secret-share/Polder uploads/Kiwi report.txt"

    def no_record(self, record):
        raise RuntimeError("records database unavailable")

    def no_removal(root_path, relpath, sha256):
        raise OSError(errno.EACCES, os.strerror(errno.EACCES), secret)

    monkeypatch.setattr(uploads_store.UploadRecords, "add", no_record)
    monkeypatch.setattr(uploads_api, "remove_unchanged", no_removal)
    caplog.set_level(logging.DEBUG, logger="filesystem.uploads.api")
    assert _put(client).status_code == 500
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert [r.getMessage() for r in warnings] == [
        f"Upload {UID}: the unrecorded file could not be removed"
    ]
    assert not any(r.exc_info for r in warnings)
    assert not any("secret-share" in r.getMessage() for r in caplog.records)


class _Boom(Exception):
    pass


def _raise_boom(*args: Any, **kwargs: Any) -> Any:
    raise _Boom()


@pytest.mark.parametrize("failing", ["FileIO", "BufferedWriter"])
def test_wrapping_a_descriptor_that_fails_closes_it_once(tmp_path, monkeypatch, failing):
    path = tmp_path / "file.txt"
    path.write_bytes(b"x")
    fake_io = SimpleNamespace(
        FileIO=_raise_boom if failing == "FileIO" else io.FileIO,
        BufferedWriter=_raise_boom,
        BufferedReader=_raise_boom,
    )
    monkeypatch.setattr(uploads_store, "io", fake_io)
    fd = os.open(path, os.O_WRONLY)
    # The original error comes through, not a second close's EBADF.
    with pytest.raises(_Boom):
        uploads_store._fdopen(fd, "wb")
    with pytest.raises(OSError, match=r"Errno 9|WinError 6") as closed:
        os.fstat(fd)
    # EBADF on POSIX; Windows says "WinError 6" (invalid handle), which maps to EBADF too.
    assert closed.value.errno == errno.EBADF


# --- without dir_fd or Windows handles: the documents folder is refused ---------------------------


def test_without_dir_fd_the_folder_is_not_offered_and_a_put_is_refused(
    client, settings, scheduler, monkeypatch
):
    monkeypatch.setattr(uploads_store, "_USE_DIR_FD", False)
    monkeypatch.setattr(uploads_store, "_USE_WIN_HANDLES", False)
    assert client.get("/v1/status").json()["index"]["uploads_folder"] is None
    response = _put(client)
    assert response.status_code == 409
    assert response.json() == {"detail": "target_unavailable"}
    with pytest.raises(uploads_store.TargetUnavailable) as refused:
        uploads_store.resolve_target(settings, create=True)
    assert refused.value.reason == "unsupported_platform"
    assert not _folder(settings).exists()
    assert not _staging(settings).exists() or not any(_staging(settings).iterdir())
    assert scheduler.requests == 0


def test_without_dir_fd_remove_unchanged_refuses_and_keeps_the_file(settings, monkeypatch):
    root = Path(settings.sources.roots[1].path)
    stored = _folder(settings) / "Kiwi report.txt"
    stored.parent.mkdir()
    stored.write_bytes(TEXT)
    monkeypatch.setattr(uploads_store, "_USE_DIR_FD", False)
    monkeypatch.setattr(uploads_store, "_USE_WIN_HANDLES", False)
    with pytest.raises(uploads_store.FileChanged):
        uploads_store.remove_unchanged(
            root, "Polder uploads/Kiwi report.txt", hashlib.sha256(TEXT).hexdigest()
        )
    assert stored.read_bytes() == TEXT


@dir_fd_only
def test_without_dir_fd_a_delete_is_refused_and_the_file_stays(client, settings, monkeypatch):
    assert _put(client).status_code == 202
    monkeypatch.setattr(uploads_store, "_USE_DIR_FD", False)
    monkeypatch.setattr(uploads_store, "_USE_WIN_HANDLES", False)
    response = client.delete(f"/uploads/{UID}", headers=AUTH)
    assert response.status_code == 409
    assert response.json() == {"detail": "changed"}
    assert (_folder(settings) / "Kiwi report.txt").read_bytes() == TEXT
    assert _status(client)["storedName"] == "Kiwi report.txt"  # the record stays


def test_a_body_below_the_parser_minimum_is_refused_before_it_is_read(client, settings, scheduler):
    settings.parsers.min_file_size_bytes = 128
    response = _put(client, body=b"Kiwi.\n" * 10)  # 60 bytes: the scanner would skip it
    assert response.status_code == 422
    assert response.json() == {"detail": "too_small"}
    assert not _folder(settings).exists()
    assert not _staging(settings).exists()
    assert scheduler.requests == 0


@dir_fd_only
def test_a_subfolder_in_another_case_is_recorded_as_spelled_on_disk(client, settings, db):
    root = Path(settings.sources.roots[1].path)
    on_disk = root / "polder uploads"
    on_disk.mkdir()
    if not (root / "Polder uploads").exists():
        pytest.skip("this file system tells names apart by case")
    assert _put(client).status_code == 202
    assert [p.name for p in root.iterdir()] == ["polder uploads"]
    assert client.get("/v1/status").json()["index"]["uploads_folder"] == str(on_disk)
    # The scanner's row carries the spelling on disk; the status must find it.
    stored = on_disk / "Kiwi report.txt"
    scanned = ScannedFile(
        root_key="first",
        abspath=os.path.abspath(stored),
        relpath=os.path.relpath(stored, root),
        extension="txt",
        size_bytes=len(TEXT),
        mtime=0.0,
    )
    db.insert_file(scanned, hashlib.sha256(TEXT).hexdigest(), status="unsupported")
    assert (_status(client)["status"], _status(client)["errorCode"]) == (
        "failed",
        "unsupported_type",
    )
    assert client.delete(f"/uploads/{UID}", headers=AUTH).status_code == 200
    assert not stored.exists()


def test_a_missing_first_root_is_refused(client, settings):
    Path(settings.sources.roots[1].path).rmdir()
    response = _put(client)
    assert response.status_code == 409
    assert response.json() == {"detail": "target_unavailable"}
    assert client.get("/v1/status").json()["index"]["uploads_folder"] is None


@dir_fd_only
def test_a_nested_subfolder_is_created(client, settings):
    settings.uploads.subfolder = "Shared/From chat"
    assert _put(client).status_code == 202
    root = Path(settings.sources.roots[1].path)
    assert (root / "Shared" / "From chat" / "Kiwi report.txt").read_bytes() == TEXT


@dir_fd_only
@pytest.mark.parametrize(
    ("body", "ext", "status", "detail"),
    [
        (b"\x00\x01binary" * 40, "txt", 415, "content_mismatch"),
        (b"plain text, not a pdf " * 20, "pdf", 415, "content_mismatch"),
        (TEXT, "md", 415, "type_not_allowed"),  # allowed for projects, not enabled for the pipeline
        (TEXT, "exe", 415, "type_not_allowed"),
    ],
)
def test_refused_content_never_reaches_the_folder(
    client, settings, scheduler, body, ext, status, detail
):
    response = _put(client, body=body, ext=ext, name=f"file.{ext}")
    assert response.status_code == status
    assert response.json() == {"detail": detail}
    assert not _folder(settings).exists() or not any(_folder(settings).iterdir())
    assert not _staging(settings).exists() or not any(_staging(settings).iterdir())
    assert scheduler.requests == 0


def test_an_upload_above_the_cap_is_refused(client, settings):
    response = client.put(
        f"/uploads/{UID}",
        params={"ext": "txt", "max_bytes": 10},
        content=TEXT,
        headers={**AUTH, NAME_HEADER: "a.txt"},
    )
    assert response.status_code == 413
    assert not _folder(settings).exists()


@pytest.mark.parametrize("uid", ["not-a-uuid", UID.upper(), "4fad7e92-5061-1283-bedf-4a5b6c7d8e9f"])
def test_a_malformed_id_is_404(client, uid):
    assert _put(client, uid=uid).status_code == 404
    assert client.get(f"/uploads/{uid}", headers=AUTH).status_code == 404
    assert client.delete(f"/uploads/{uid}", headers=AUTH).status_code == 404


@dir_fd_only
def test_no_file_name_in_the_logs_at_info(client, caplog):
    caplog.set_level(logging.INFO)
    assert _put(client, name="Secret merger plan.txt").status_code == 202
    assert client.get(f"/uploads/{UID}", headers=AUTH).status_code == 200
    assert client.delete(f"/uploads/{UID}", headers=AUTH).status_code == 200
    for record in caplog.records:
        if record.levelno >= logging.INFO:
            assert "merger" not in record.getMessage()


# --- status --------------------------------------------------------------------------------------


def _start_run(db: Database, alive: bool = True) -> int:
    return db.start_run(os.getpid() if alive else None, pid_alive=lambda pid: True)


def _finish_run(db: Database, run_id: int) -> None:
    db._execute(
        "UPDATE pipeline_runs SET status = 'done', finished_at = started_at, phase = NULL "
        "WHERE id = ?",
        (run_id,),
    )


def _row(db: Database, settings: Any, name: str, content: bytes, status: str = "active") -> int:
    path = _folder(settings) / name
    root = Path(settings.sources.roots[1].path)
    scanned = ScannedFile(
        root_key="first",
        abspath=os.path.abspath(path),
        relpath=os.path.relpath(path, root),
        extension="txt",
        size_bytes=len(content),
        mtime=0.0,
    )
    return db.insert_file(scanned, hashlib.sha256(content).hexdigest(), status=status)


def _status(client: TestClient, uid: str = UID) -> dict[str, Any]:
    response = client.get(f"/uploads/{uid}", headers=AUTH)
    assert response.status_code == 200, response.text
    return response.json()


@dir_fd_only
def test_the_status_follows_the_index_run(client, settings, db):
    earlier = _start_run(db)
    _finish_run(db, earlier)
    assert _put(client).status_code == 202
    body = _status(client)
    assert body["status"] == "waiting"
    assert body["errorCode"] is None
    assert body["storedName"] == "Kiwi report.txt"
    assert body["index"] == {"phase": None, "filesDone": None, "filesTotal": None}

    run = _start_run(db)
    db.update_progress(run, "parse", 3, 10, 0)
    body = _status(client)
    assert body["status"] == "indexing"
    assert body["index"] == {"phase": "parse", "filesDone": 3, "filesTotal": 10}

    file_id = _row(db, settings, "Kiwi report.txt", TEXT)
    db._execute("UPDATE files SET text_hash = 'h' WHERE id = ?", (file_id,))
    assert _status(client)["status"] == "indexing"  # parsed, the index rebuild still to come
    db.mark_embedded(file_id, 1, "h")
    _finish_run(db, run)
    assert _status(client)["status"] == "ready"


@dir_fd_only
def test_a_run_that_was_going_during_the_upload_does_not_count(client, settings, db):
    run = _start_run(db)
    assert _put(client).status_code == 202
    assert _status(client)["status"] == "waiting"  # the follow-up run picks it up
    _finish_run(db, run)
    assert _status(client)["status"] == "waiting"


@dir_fd_only
@pytest.mark.parametrize(
    ("row_status", "code"),
    [("oversized", "too_large"), ("unsupported", "unsupported_type"), ("error", "parse_failed")],
)
def test_a_failed_file_row_fails_the_upload(client, settings, db, row_status, code):
    assert _put(client).status_code == 202
    _row(db, settings, "Kiwi report.txt", TEXT, status=row_status)
    body = _status(client)
    assert (body["status"], body["errorCode"]) == ("failed", code)


@dir_fd_only
def test_a_run_that_skipped_the_file_fails_the_upload(client, db):
    assert _put(client).status_code == 202
    run = _start_run(db)
    assert _status(client)["status"] == "indexing"
    _finish_run(db, run)
    body = _status(client)
    assert (body["status"], body["errorCode"]) == ("failed", "index_failed")


@dir_fd_only
def test_a_removed_file_fails_the_upload(client, settings):
    assert _put(client).status_code == 202
    (_folder(settings) / "Kiwi report.txt").unlink()
    body = _status(client)
    assert (body["status"], body["errorCode"]) == ("failed", "file_missing")


def test_an_unknown_upload_is_404(client):
    response = client.get(f"/uploads/{UID}", headers=AUTH)
    assert response.status_code == 404
    assert response.json() == {"detail": "not_found"}


@dir_fd_only
def test_the_status_block_names_the_folder(client, settings):
    index = client.get("/v1/status").json()["index"]
    assert index["uploads_folder"] == str(_folder(settings))
    assert [root["key"] for root in index["roots"]] == ["first", "second"]
    assert not _folder(settings).exists()  # reporting creates nothing


# --- delete --------------------------------------------------------------------------------------


@dir_fd_only
def test_delete_removes_the_unchanged_file(client, settings):
    assert _put(client).status_code == 202
    response = client.delete(f"/uploads/{UID}", headers=AUTH)
    assert response.status_code == 200
    assert response.json() == {"id": UID, "deleted": True, "fileRemoved": True}
    assert not (_folder(settings) / "Kiwi report.txt").exists()
    assert client.get(f"/uploads/{UID}", headers=AUTH).status_code == 404


@dir_fd_only
def test_delete_keeps_a_file_someone_changed(client, settings):
    assert _put(client).status_code == 202
    stored = _folder(settings) / "Kiwi report.txt"
    stored.write_bytes(TEXT + b"An edit by a colleague.\n")
    response = client.delete(f"/uploads/{UID}", headers=AUTH)
    assert response.status_code == 409
    assert response.json() == {"detail": "changed"}
    assert stored.exists()
    assert _status(client)["storedName"] == "Kiwi report.txt"  # the record stays


@dir_fd_only
def test_delete_keeps_a_file_replaced_by_a_link(client, settings, tmp_path):
    assert _put(client).status_code == 202
    stored = _folder(settings) / "Kiwi report.txt"
    elsewhere = tmp_path / "elsewhere.txt"
    elsewhere.write_bytes(TEXT)  # same content, but not the file the agent wrote
    stored.unlink()
    try:
        os.symlink(elsewhere, stored)
    except (OSError, NotImplementedError):
        pytest.skip("symbolic links are not available here")
    assert client.delete(f"/uploads/{UID}", headers=AUTH).status_code == 409
    assert elsewhere.exists()
    assert stored.is_symlink()


@dir_fd_only
def test_delete_of_a_file_that_is_gone_forgets_the_upload(client, settings):
    assert _put(client).status_code == 202
    (_folder(settings) / "Kiwi report.txt").unlink()
    response = client.delete(f"/uploads/{UID}", headers=AUTH)
    assert response.status_code == 200
    assert response.json()["fileRemoved"] is False
    assert client.get(f"/uploads/{UID}", headers=AUTH).status_code == 404


@dir_fd_only
def test_a_restart_clears_unfinished_staging_files(settings, db, scheduler):
    staging = _staging(settings)
    staging.mkdir(parents=True)
    (staging / f"{UID}.part").write_bytes(b"half")
    with _client(settings, db, scheduler) as client:
        assert not (staging / f"{UID}.part").exists()
        assert _put(client).status_code == 202


# --- Windows: real junctions, and swaps that must fail --------------------------------------------
#
# Junctions need no privilege, so these tests really create them in tmp_path and try to put one in
# place of a folder while the agent writes or deletes.

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="Windows file handles")


def _junction(link: Path, target: Path) -> None:
    _winapi.CreateJunction(str(target), str(link))


def _try_swap(folder: Path, outside: Path) -> BaseException | None:
    """Move ``folder`` aside and put a junction to ``outside`` in its place; the error, if any."""
    try:
        folder.rename(folder.with_name(f"{folder.name} (moved)"))
    except OSError as exc:
        return exc
    _junction(folder, outside)
    return None


@pytest.fixture
def outside(tmp_path: Path) -> Path:
    path = tmp_path / "outside"
    path.mkdir()
    return path


@windows_only
def test_a_junction_as_the_subfolder_is_refused(client, settings, outside):
    _junction(_folder(settings), outside)
    assert client.get("/v1/status").json()["index"]["uploads_folder"] is None
    response = _put(client)
    assert response.status_code == 409
    assert response.json() == {"detail": "target_unavailable"}
    assert not any(outside.iterdir())
    with pytest.raises(_win.Unavailable) as refused:
        _win.Folder.open(Path(settings.sources.roots[1].path), ["Polder uploads"], create=True)
    assert refused.value.reason == "link"


@windows_only
def test_a_junction_higher_up_the_subfolder_is_refused(client, settings, outside):
    settings.uploads.subfolder = "Shared/From chat"
    (outside / "From chat").mkdir()
    _junction(Path(settings.sources.roots[1].path) / "Shared", outside)
    response = _put(client)
    assert response.status_code == 409
    assert not any((outside / "From chat").iterdir())


@windows_only
def test_a_folder_swapped_for_a_junction_after_the_check_is_refused(
    client, settings, outside, monkeypatch
):
    _folder(settings).mkdir()
    real_stem = uploads_api.stored_stem
    swaps: list[BaseException | None] = []

    def swap_then_name(name: str, extension: str) -> str:
        # After resolve_target checked the folder, before the write walks to it again.
        swaps.append(_try_swap(_folder(settings), outside))
        return real_stem(name, extension)

    monkeypatch.setattr(uploads_api, "stored_stem", swap_then_name)
    response = _put(client)
    assert swaps == [None]  # nothing held the folder yet: the swap happened
    assert response.status_code == 409
    assert response.json() == {"detail": "target_unavailable"}
    assert not any(outside.iterdir())


@windows_only
@pytest.mark.parametrize("subfolder", ["Polder uploads", "Shared/From chat"])
def test_no_folder_on_the_way_can_be_swapped_while_the_file_is_written(
    client, settings, outside, monkeypatch, subfolder
):
    settings.uploads.subfolder = subfolder
    root = Path(settings.sources.roots[1].path)
    top = root / subfolder.split("/")[0]
    real_names = uploads_store.candidate_names
    real_copy = uploads_store._copy
    swaps: list[BaseException | None] = []

    def swap_then_names(stem: str, extension: str) -> Any:
        swaps.append(_try_swap(top, outside))  # the folders are held: before the create
        return real_names(stem, extension)

    def swap_then_copy(source: Path, handle: Any) -> None:
        swaps.append(_try_swap(top, outside))  # and while the bytes go in
        real_copy(source, handle)

    monkeypatch.setattr(uploads_store, "candidate_names", swap_then_names)
    monkeypatch.setattr(uploads_store, "_copy", swap_then_copy)
    response = _put(client)
    assert len(swaps) == 2
    assert all(isinstance(swap, PermissionError) for swap in swaps), swaps
    assert response.status_code == 202, response.text
    assert (root / subfolder / "Kiwi report.txt").read_bytes() == TEXT
    assert not any(outside.iterdir())


@windows_only
def test_no_folder_can_be_swapped_while_a_delete_checks_the_file(
    client, settings, outside, monkeypatch
):
    assert _put(client).status_code == 202
    victim = outside / "Kiwi report.txt"
    victim.write_bytes(TEXT)  # same name and content, but not the file the agent wrote
    real_hash = uploads_store._sha256_of
    swaps: list[BaseException | None] = []

    def hash_then_swap(handle: Any) -> str:
        digest = real_hash(handle)
        swaps.append(_try_swap(_folder(settings), outside))  # after the check, before the delete
        return digest

    monkeypatch.setattr(uploads_store, "_sha256_of", hash_then_swap)
    response = client.delete(f"/uploads/{UID}", headers=AUTH)
    assert len(swaps) == 1
    assert isinstance(swaps[0], PermissionError), swaps
    assert response.status_code == 200
    assert response.json()["fileRemoved"] is True
    assert not (_folder(settings) / "Kiwi report.txt").exists()
    assert victim.read_bytes() == TEXT


@windows_only
def test_delete_through_a_folder_swapped_for_a_junction_is_refused(client, settings, outside):
    assert _put(client).status_code == 202
    victim = outside / "Kiwi report.txt"
    victim.write_bytes(TEXT)
    assert _try_swap(_folder(settings), outside) is None  # between requests nothing is held
    response = client.delete(f"/uploads/{UID}", headers=AUTH)
    assert response.status_code == 409
    assert response.json() == {"detail": "changed"}
    assert victim.read_bytes() == TEXT
    assert _status(client)["storedName"] == "Kiwi report.txt"  # the record stays


@windows_only
def test_delete_keeps_a_file_replaced_by_a_junction(client, settings, outside):
    assert _put(client).status_code == 202
    stored = _folder(settings) / "Kiwi report.txt"
    stored.unlink()
    _junction(stored, outside)
    response = client.delete(f"/uploads/{UID}", headers=AUTH)
    assert response.status_code == 409
    assert response.json() == {"detail": "changed"}
    assert stored.is_junction()
    assert outside.is_dir()


@windows_only
def test_delete_while_someone_writes_the_file_is_refused_and_the_file_stays(client, settings):
    assert _put(client).status_code == 202
    stored = _folder(settings) / "Kiwi report.txt"
    with open(stored, "ab"):
        response = client.delete(f"/uploads/{UID}", headers=AUTH)
    assert response.status_code == 409
    assert response.json() == {"detail": "busy"}
    assert stored.read_bytes() == TEXT


@windows_only
def test_a_failed_copy_deletes_the_new_file_through_its_handle(client, settings, monkeypatch):
    def fail(source: Path, handle: Any) -> None:
        handle.write(b"partial")
        handle.flush()
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(uploads_store, "_copy", fail)
    response = _put(client)
    assert response.status_code == 507
    assert not any(_folder(settings).iterdir())


@windows_only
def test_an_existing_name_is_never_opened(client, settings, outside):
    folder = _folder(settings)
    folder.mkdir()
    _junction(folder / "Kiwi report.txt", outside)  # a link where the first name would go
    response = _put(client)
    assert response.status_code == 202, response.text
    assert response.json()["storedName"] == "Kiwi report (2).txt"
    assert not any(outside.iterdir())


@windows_only
@pytest.mark.parametrize(
    ("folder", "expected"),
    [
        # A drive root ends in a separator. Synthetic paths: hygiene: allow
        ("\\\\?\\C:\\", "\\\\?\\C:\\Polder uploads"),  # hygiene: allow
        ("\\\\?\\C:\\Shared", "\\\\?\\C:\\Shared\\Polder uploads"),  # hygiene: allow
    ],
)
def test_a_component_is_joined_with_one_separator(folder, expected):
    assert _win.join(folder, "Polder uploads") == expected


@pytest.fixture
def subst_drive(settings) -> Any:
    """The first root as the root of a ``subst`` drive; the drive is removed afterwards."""
    used = set(os.listdrives()) if hasattr(os, "listdrives") else set()
    free = [c for c in reversed(string.ascii_uppercase[3:]) if f"{c}:\\" not in used]
    if not free:
        pytest.skip("no free drive letter")
    drive = f"{free[0]}:"
    root = settings.sources.roots[1].path
    made = subprocess.run(["subst", drive, root], capture_output=True, check=False)
    if made.returncode != 0:
        pytest.skip("subst is not available here")
    try:
        settings.sources.roots[1].path = drive + "\\"
        yield Path(root)
    finally:
        subprocess.run(["subst", drive, "/d"], capture_output=True, check=False)


@windows_only
def test_an_upload_into_a_drive_root_lands_and_is_deleted(client, settings, subst_drive):
    response = _put(client)
    assert response.status_code == 202, response.text
    assert (subst_drive / "Polder uploads" / "Kiwi report.txt").read_bytes() == TEXT
    assert client.delete(f"/uploads/{UID}", headers=AUTH).status_code == 200
    assert not (subst_drive / "Polder uploads" / "Kiwi report.txt").exists()


@windows_only
@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("\\\\files.example.test\\share\\docs", True),
        ("//files.example.test/share/docs", True),
        ("relative\\docs", False),
    ],
)
def test_a_network_path_is_remote(path, expected):
    assert _win.remote(path) is expected


@windows_only
def test_a_local_root_is_not_remote(tmp_path):
    assert _win.remote(str(tmp_path)) is False


@windows_only
def test_a_root_on_a_network_share_is_refused(client, settings, monkeypatch):
    monkeypatch.setattr(_win, "remote", lambda path: True)
    assert client.get("/v1/status").json()["index"]["uploads_folder"] is None
    with pytest.raises(uploads_store.TargetUnavailable) as refused:
        uploads_store.resolve_target(settings, create=True)
    assert refused.value.reason == "remote_root"
    with pytest.raises(_win.Unavailable) as walk:
        _win.Folder.open(Path(settings.sources.roots[1].path), ["Polder uploads"], create=True)
    assert walk.value.reason == "remote_root"
    response = _put(client)
    assert response.status_code == 409
    assert response.json() == {"detail": "remote_root"}
    assert not _folder(settings).exists()


@windows_only
def test_a_new_file_is_not_shared_for_writing_while_it_is_written(client, settings, monkeypatch):
    real_copy = uploads_store._copy
    opened: list[BaseException | None] = []

    def try_to_write_then_copy(source: Path, handle: Any) -> None:
        try:
            with open(_folder(settings) / "Kiwi report.txt", "ab"):
                opened.append(None)
        except OSError as exc:
            opened.append(exc)
        real_copy(source, handle)

    monkeypatch.setattr(uploads_store, "_copy", try_to_write_then_copy)
    assert _put(client).status_code == 202
    assert len(opened) == 1
    assert isinstance(opened[0], PermissionError), opened
    assert (_folder(settings) / "Kiwi report.txt").read_bytes() == TEXT
