"""Incognito sessions in the filesystem agent (ADR 0020, #252): the /ephemeral routes, the
wipe at start, links, the job's temporary directory, and the configuration checks.

Offline in tmp_path: the ingest job runs in-process with a bag-of-words stub embedder, and the
documents are synthetic.
"""

from __future__ import annotations

import asyncio
import os
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from polder_agent_filesystem.config import Settings, load_config
from polder_agent_filesystem.projects import PENDING_STATUSES
from polder_agent_filesystem.projects import ephemeral as ephemeral_mod
from polder_agent_filesystem.projects import jobs as jobs_mod
from polder_agent_filesystem.projects import store as store_mod
from polder_agent_filesystem.projects.ephemeral import (
    INGEST_FLAG,
    MARKER,
    TMP_VARIABLES,
    EphemeralService,
    session_settings,
    wipe,
)
from polder_agent_filesystem.projects.ingest import ingest_project
from polder_agent_filesystem.projects.jobs import ProjectJobQueue
from polder_agent_filesystem.rag import search as search_mod
from polder_agent_filesystem.server.app import create_app
from polder_agent_filesystem.storage.database import Database

SID = "0b6f3f5e-1c2d-4e5f-8a9b-0c1d2e3f4a5b"
SID2 = "1c7a4b6f-2d3e-4f60-9bac-1d2e3f4a5b6c"
DID = "2d8b5c70-3e4f-4061-8cbd-2e3f4a5b6c7d"
#: The bearer token these tests configure (a test value, not a secret).
TOKEN = "test-only-projects-token-0123456789"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
KIWI = "Kiwi growers in the valley harvest in May. The kiwi crop was large this year."


@pytest.fixture(autouse=True)
def _clean_shard_cache():
    search_mod.invalidate_shard_cache()
    yield
    search_mod.invalidate_shard_cache()


class _Runner:
    """In-process ingest of a session (what ``--ephemeral`` does in the subprocess)."""

    def __init__(self, settings: Settings, embedder: Any) -> None:
        self.settings = session_settings(settings)
        self.embedder = embedder

    async def __call__(self, session_id: str) -> int:
        await asyncio.to_thread(ingest_project, self.settings, session_id, embedder=self.embedder)
        return 0


def _client(settings: Settings, embedder: Any = None, token: str | None = TOKEN) -> TestClient:
    db = Database(":memory:")
    db.initialize()
    runner = _Runner(settings, embedder) if embedder is not None else None
    return TestClient(
        create_app(settings, db, projects_token=token, ephemeral_runner=runner),
        raise_server_exceptions=False,
    )


def _make_link(target: Path, link: Path) -> None:
    """A directory junction on Windows (no privilege needed), a symbolic link elsewhere."""
    if sys.platform == "win32":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        os.symlink(target, link, target_is_directory=True)


def _mark(base: Path) -> None:
    """What Polder writes when it creates the ephemeral directory."""
    base.mkdir(parents=True, exist_ok=True)
    (base / MARKER).write_text("marker", encoding="utf-8")


def _left(base: Path) -> list[str]:
    return sorted(p.name for p in base.iterdir() if p.name != MARKER)


def _outside(tmp_path: Path) -> Path:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("not Polder's", encoding="utf-8")
    return outside


# --- the wipe ----------------------------------------------------------------------------------


def test_the_agent_deletes_every_session_before_it_serves(projects_settings, tmp_path):
    base = Path(projects_settings.projects.ephemeral_dir)
    _mark(base)
    (base / SID / "files").mkdir(parents=True)
    (base / SID / "files" / f"{DID}.txt").write_text(KIWI, encoding="utf-8")
    (base / "stray.bin").write_bytes(b"x")
    projects = Path(projects_settings.projects.dir) / SID2
    projects.mkdir(parents=True)

    with _client(projects_settings) as client:
        assert _left(base) == []
        assert projects.is_dir()  # a project is never touched
        response = client.get(f"/ephemeral/{SID}/documents", headers=AUTH)
        assert response.status_code == 404


def test_the_wipe_runs_without_a_token_too(projects_settings):
    base = Path(projects_settings.projects.ephemeral_dir)
    _mark(base)
    (base / SID).mkdir(parents=True)
    with _client(projects_settings, token=None) as client:
        assert not (base / SID).exists()
        assert client.put(f"/ephemeral/{SID}", headers=AUTH).status_code == 503


def test_a_link_in_place_of_the_directory_deletes_nothing_and_refuses_sessions(
    projects_settings, tmp_path, caplog
):
    outside = _outside(tmp_path)
    base = Path(projects_settings.projects.ephemeral_dir)
    base.parent.mkdir(parents=True, exist_ok=True)
    _make_link(outside, base)

    with _client(projects_settings) as client:
        assert (outside / "keep.txt").read_text(encoding="utf-8") == "not Polder's"
        response = client.put(f"/ephemeral/{SID}", headers=AUTH)
        assert response.status_code == 503
        assert response.json()["detail"] == "ephemeral_unavailable"
        assert client.delete("/ephemeral", headers=AUTH).status_code == 503
    assert (outside / "keep.txt").exists()
    assert "link" in caplog.text


def test_links_inside_the_directory_are_removed_and_never_followed(tmp_path):
    outside = _outside(tmp_path)
    base = tmp_path / "ephemeral"
    _mark(base)
    (base / SID).mkdir(parents=True)
    _make_link(outside, base / SID2)  # a whole "session" that is a link
    _make_link(outside, base / SID / "files")  # a link inside a session

    assert wipe(base) is True

    assert _left(base) == []
    assert (outside / "keep.txt").read_text(encoding="utf-8") == "not Polder's"


def test_a_file_in_place_of_the_directory_is_left_alone(tmp_path):
    base = tmp_path / "ephemeral"
    base.write_text("a file", encoding="utf-8")
    assert wipe(base) is False
    assert base.read_text(encoding="utf-8") == "a file"


def test_a_folder_without_the_marker_is_never_wiped(projects_settings):
    base = Path(projects_settings.projects.ephemeral_dir)
    base.mkdir(parents=True)
    (base / "notes.txt").write_text("someone else's", encoding="utf-8")
    (base / SID).mkdir()

    with _client(projects_settings) as client:
        assert (base / "notes.txt").read_text(encoding="utf-8") == "someone else's"
        assert (base / SID).is_dir()
        response = client.put(f"/ephemeral/{SID2}", headers=AUTH)
        assert response.status_code == 503
        assert client.delete("/ephemeral", headers=AUTH).status_code == 503
    assert sorted(p.name for p in base.iterdir()) == sorted(["notes.txt", SID])


def test_the_first_session_marks_an_empty_folder(projects_settings):
    base = Path(projects_settings.projects.ephemeral_dir)
    base.mkdir(parents=True)
    with _client(projects_settings) as client:
        assert client.put(f"/ephemeral/{SID}", headers=AUTH).status_code == 200
    assert (base / MARKER).is_file()


def test_a_failing_entry_does_not_stop_the_wipe_and_the_delete_answers_503(
    projects_settings, monkeypatch
):
    base = Path(projects_settings.projects.ephemeral_dir)
    real_rmtree = ephemeral_mod._rmtree
    stuck = {"on": True}

    def rmtree(path: Path, **kwargs: Any) -> None:
        if stuck["on"] and path.name == SID:
            raise PermissionError("held open")
        real_rmtree(path, **kwargs)

    with _client(projects_settings) as client:
        client.put(f"/ephemeral/{SID}", headers=AUTH)
        client.put(f"/ephemeral/{SID2}", headers=AUTH)
        monkeypatch.setattr(ephemeral_mod, "_rmtree", rmtree)

        response = client.delete("/ephemeral", headers=AUTH)
        assert response.status_code == 503
        assert _left(base) == [SID]  # the other session went anyway

        stuck["on"] = False
        assert client.delete("/ephemeral", headers=AUTH).status_code == 200
        assert _left(base) == []


def test_a_session_delete_answers_503_until_its_tombstone_is_gone(projects_settings, monkeypatch):
    base = Path(projects_settings.projects.ephemeral_dir)
    real_rmtree = ephemeral_mod._rmtree
    stuck = {"on": True}

    def failing(path: Path, **kwargs: Any) -> None:
        raise PermissionError("held open")

    def rmtree(path: Path, **kwargs: Any) -> None:
        if stuck["on"]:
            raise PermissionError("held open")
        real_rmtree(path, **kwargs)

    with _client(projects_settings) as client:
        client.put(f"/ephemeral/{SID}", headers=AUTH)
        monkeypatch.setattr(store_mod, "_rmtree", failing)
        monkeypatch.setattr(ephemeral_mod, "_rmtree", rmtree)

        response = client.delete(f"/ephemeral/{SID}", headers=AUTH)
        assert response.status_code == 503
        left = _left(base)
        assert len(left) == 1
        assert left[0].startswith(f"{store_mod.TOMBSTONE_PREFIX}{SID}-")

        # The gateway retries: the next delete sweeps the tombstone.
        stuck["on"] = False
        assert client.delete(f"/ephemeral/{SID}", headers=AUTH).status_code == 200
        assert _left(base) == []


def _swap_for_link(base: Path, outside: Path) -> Path:
    """Move ``base`` aside and put a link to ``outside`` in its place; returns the moved path."""
    moved = base.with_name(f"{base.name}-moved")
    base.rename(moved)
    _make_link(outside, base)
    return moved


@pytest.mark.skipif(not ephemeral_mod.FD_DELETES, reason="no handle-based deletes (Windows)")
def test_a_swap_after_the_wipe_checked_the_directory_deletes_nothing_outside(tmp_path, monkeypatch):
    """#410: the directory becomes a link between the marker check and the deletes."""
    outside = _outside(tmp_path)
    (outside / SID).mkdir()
    (outside / SID / "keep.txt").write_text("not Polder's", encoding="utf-8")
    base = tmp_path / "ephemeral"
    _mark(base)
    (base / SID / "files").mkdir(parents=True)
    (base / SID / "files" / f"{DID}.txt").write_text(KIWI, encoding="utf-8")
    real_scandir = os.scandir
    swapped: list[Path] = []

    def scandir(path: Any) -> Any:
        # The wipe lists the entries after its checks: swap right then, once.
        if not swapped:
            swapped.append(_swap_for_link(base, outside))
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", scandir)
    wipe(base)
    monkeypatch.undo()

    assert swapped, "the race was not staged"
    assert (outside / SID / "keep.txt").read_text(encoding="utf-8") == "not Polder's"
    assert (outside / "keep.txt").exists()
    assert _left(swapped[0]) == []  # the deletes went to the directory that was checked


@pytest.mark.skipif(not ephemeral_mod.FD_DELETES, reason="no handle-based deletes (Windows)")
def test_a_swap_before_a_session_delete_deletes_nothing_outside(
    projects_settings, tmp_path, monkeypatch
):
    """#410: the directory becomes a link after the route's check, before the delete."""
    outside = _outside(tmp_path)
    (outside / SID).mkdir()
    (outside / SID / "keep.txt").write_text("not Polder's", encoding="utf-8")
    base = Path(projects_settings.projects.ephemeral_dir)
    real_evict = search_mod.evict_shards_under
    swapped: list[Path] = []

    def evict(path: Path) -> None:
        # Called by the session delete after the route checked the directory.
        if not swapped and path.name == SID:
            swapped.append(_swap_for_link(base, outside))
        real_evict(path)

    with _client(projects_settings) as client:
        assert client.put(f"/ephemeral/{SID}", headers=AUTH).status_code == 200
        monkeypatch.setattr(search_mod, "evict_shards_under", evict)
        response = client.delete(f"/ephemeral/{SID}", headers=AUTH)
        monkeypatch.undo()

    assert swapped, "the race was not staged"
    assert response.status_code == 503
    assert sorted(p.name for p in outside.iterdir()) == sorted(["keep.txt", SID])
    assert (outside / SID / "keep.txt").read_text(encoding="utf-8") == "not Polder's"


def test_a_link_that_appears_after_the_start_is_refused(projects_settings, tmp_path):
    outside = _outside(tmp_path)
    base = Path(projects_settings.projects.ephemeral_dir)
    with _client(projects_settings) as client:
        base.parent.mkdir(parents=True, exist_ok=True)
        _make_link(outside, base)
        response = client.put(f"/ephemeral/{SID}", headers=AUTH)
        assert response.status_code == 503
    assert sorted(p.name for p in outside.iterdir()) == ["keep.txt"]


# --- the routes --------------------------------------------------------------------------------


def _wait_settled(client: TestClient, sid: str = SID, timeout: float = 20.0) -> list[dict]:
    deadline = time.monotonic() + timeout
    while True:
        response = client.get(f"/ephemeral/{sid}/documents", headers=AUTH)
        assert response.status_code == 200, response.text
        docs = response.json()["documents"]
        if docs and all(d["status"] not in PENDING_STATUSES for d in docs):
            return docs
        if time.monotonic() > deadline:
            raise AssertionError(f"documents did not settle: {docs}")
        time.sleep(0.02)


def _put(
    client: TestClient,
    sid: str = SID,
    body: bytes = KIWI.encode(),
    max_bytes: int | None = None,
) -> Any:
    return client.put(
        f"/ephemeral/{sid}/documents/{DID}",
        params={"ext": "txt", **({} if max_bytes is None else {"max_bytes": str(max_bytes)})},
        content=body,
        headers={**AUTH, "Content-Type": "application/octet-stream"},
    )


def test_a_session_stores_indexes_searches_and_deletes_its_files(projects_settings, bow_embedder):
    base = Path(projects_settings.projects.ephemeral_dir)
    with _client(projects_settings, bow_embedder) as client:
        assert client.put(f"/ephemeral/{SID}", headers=AUTH).status_code == 200
        assert _put(client).status_code == 202
        assert [d["status"] for d in _wait_settled(client)] == ["ready"]

        response = client.post(
            f"/ephemeral/{SID}/search", json={"query": "kiwi harvest", "topK": 3}, headers=AUTH
        )
        assert response.status_code == 200
        hits = response.json()["hits"]
        assert hits
        assert hits[0]["documentId"] == DID

        # Nothing of the session is in the projects directory or a domain shard.
        assert not Path(projects_settings.projects.dir).joinpath(SID).exists()
        assert search_mod.discover_shards(projects_settings.embeddings) == []

        response = client.delete(f"/ephemeral/{SID}", headers=AUTH)
        assert response.status_code == 200
        assert response.json()["deletedDocuments"] == 1
        assert not (base / SID).exists()
        assert client.get(f"/ephemeral/{SID}/documents", headers=AUTH).status_code == 404


@pytest.mark.parametrize(("max_bytes", "stored"), [(2048, 2048), (None, 25 * 1024 * 1024)])
def test_a_session_file_keeps_the_cap_that_applied(
    projects_settings, bow_embedder, max_bytes, stored
):
    with _client(projects_settings, bow_embedder) as client:
        assert client.put(f"/ephemeral/{SID}", headers=AUTH).status_code == 200
        assert _put(client, max_bytes=max_bytes).status_code == 202
        _wait_settled(client)
        path = Path(projects_settings.projects.ephemeral_dir) / SID / store_mod.PROJECT_DB_NAME
        with store_mod.open_project_db(path, create=False) as db:
            assert db.get_document(DID)["max_bytes"] == stored


def test_an_upload_never_creates_a_session(projects_settings):
    base = Path(projects_settings.projects.ephemeral_dir)
    with _client(projects_settings) as client:
        assert _put(client).status_code == 404
    assert not (base / SID).exists()


def test_deleting_one_file_keeps_the_session(projects_settings, bow_embedder):
    with _client(projects_settings, bow_embedder) as client:
        client.put(f"/ephemeral/{SID}", headers=AUTH)
        _put(client)
        _wait_settled(client)
        response = client.delete(f"/ephemeral/{SID}/documents/{DID}", headers=AUTH)
        assert response.status_code == 200
        listed = client.get(f"/ephemeral/{SID}/documents", headers=AUTH).json()["documents"]
        assert listed == []
        files = Path(projects_settings.projects.ephemeral_dir) / SID / "files"
        assert list(files.iterdir()) == []


def test_delete_all_removes_every_session(projects_settings):
    base = Path(projects_settings.projects.ephemeral_dir)
    with _client(projects_settings) as client:
        client.put(f"/ephemeral/{SID}", headers=AUTH)
        client.put(f"/ephemeral/{SID2}", headers=AUTH)
        response = client.delete("/ephemeral", headers=AUTH)
        assert response.status_code == 200
        assert response.json()["deletedSessions"] == 2
        assert _left(base) == []


@pytest.mark.parametrize("sid", ["not-a-uuid", "..", SID.upper()])
def test_an_invalid_session_id_is_a_404(projects_settings, sid):
    with _client(projects_settings) as client:
        assert client.put(f"/ephemeral/{sid}", headers=AUTH).status_code in (404, 405)


def test_the_routes_need_the_token(projects_settings):
    with _client(projects_settings) as client:
        assert client.put(f"/ephemeral/{SID}").status_code == 401
        assert client.delete("/ephemeral").status_code == 401


def test_logs_carry_no_file_content(projects_settings, bow_embedder, caplog):
    caplog.set_level("DEBUG")
    with _client(projects_settings, bow_embedder) as client:
        client.put(f"/ephemeral/{SID}", headers=AUTH)
        _put(client)
        _wait_settled(client)
        client.post(f"/ephemeral/{SID}/search", json={"query": "kiwi harvest"}, headers=AUTH)
    assert "Kiwi growers" not in caplog.text
    assert "kiwi harvest" not in caplog.text


# --- the job's temporary directory ---------------------------------------------------------------


def test_a_session_job_runs_with_its_temporary_directory_inside_the_session(
    projects_settings, monkeypatch
):
    service = EphemeralService(projects_settings, TOKEN)
    (Path(projects_settings.projects.ephemeral_dir) / SID).mkdir(parents=True)
    seen: dict[str, Any] = {}

    class _Proc:
        returncode = 0

        async def wait(self) -> int:
            return 0

    async def fake_exec(*cmd: str, env: dict[str, str], **_: Any) -> _Proc:
        seen["cmd"] = list(cmd)
        seen["env"] = env
        return _Proc()

    monkeypatch.setattr(jobs_mod.asyncio, "create_subprocess_exec", fake_exec)
    queue: ProjectJobQueue = service.queue

    asyncio.run(queue._run(SID))

    tmp = Path(projects_settings.projects.ephemeral_dir) / SID / "tmp"
    assert INGEST_FLAG in seen["cmd"]
    for name in TMP_VARIABLES:
        assert seen["env"][name] == str(tmp)
    assert tmp.is_dir()


def test_the_job_environment_never_recreates_a_deleted_session(projects_settings):
    service = EphemeralService(projects_settings, TOKEN)
    base = Path(projects_settings.projects.ephemeral_dir)

    assert service.job_environment(SID) == {}

    assert not (base / SID).exists()
    assert not base.exists()


def test_the_ingest_command_finds_a_session_with_the_flag(projects_settings):
    settings = session_settings(projects_settings)
    assert settings.projects.dir == projects_settings.projects.ephemeral_dir
    assert projects_settings.projects.dir != projects_settings.projects.ephemeral_dir


# --- configuration -----------------------------------------------------------------------------

CONFIG = """
domains:
  fallback_domain: "GENERAL"
  known:
    - key: "GENERAL"
      name: "General"
"""


def _load(tmp_path: Path, extra: str = "") -> Settings:
    config_path = tmp_path / "config.yaml"
    config_path.write_text(CONFIG + extra, encoding="utf-8")
    return load_config(config_path)


def test_the_ephemeral_directory_defaults_next_to_the_projects_directory(tmp_path):
    settings = _load(tmp_path)
    assert Path(settings.projects.ephemeral_dir) == tmp_path / "data" / "ephemeral"


@pytest.mark.parametrize(
    "value", ["data/projects/ephemeral", "data", "data/index", "data/media/x", "data/uploads/x"]
)
def test_the_ephemeral_directory_must_be_a_directory_of_its_own(tmp_path, value):
    extra = f'embeddings:\n  index_dir: data/index\nprojects:\n  ephemeral_dir: "{value}"\n'
    with pytest.raises(ValueError, match=r"ephemeral_dir"):
        _load(tmp_path, extra)


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        (
            'storage:\n  database_path: "data/eph/filesystem.db"\n'
            'projects:\n  ephemeral_dir: "data/eph"\n',
            "storage.database_path",
        ),
        (
            'logging:\n  file: "data/eph/logs/filesystem.log"\n'
            'projects:\n  ephemeral_dir: "data/eph"\n',
            "log directory",
        ),
        ('logging:\n  file: "logs/x.log"\nprojects:\n  ephemeral_dir: "logs"\n', "log directory"),
        (
            # Every other directory moved out of data/, so only the data root rule applies.
            "embeddings:\n  index_dir: idx\nmedia:\n  dir: med\nstorage:\n"
            "  database_path: db/f.db\nuploads:\n  dir: upl\n"
            "projects:\n  dir: prj\n  ephemeral_dir: data\n",
            "data directory root",
        ),
    ],
)
def test_the_ephemeral_directory_holds_no_database_logs_or_data_root(tmp_path, extra, message):
    with pytest.raises(ValueError, match=message):
        _load(tmp_path, extra)


def test_the_ephemeral_directory_must_not_overlap_a_source_root(tmp_path):
    folder = tmp_path / "shared"
    folder.mkdir()
    sources = f'sources:\n  roots:\n    - key: "docs"\n      path: "{folder.as_posix()}"\n'
    extra = f'projects:\n  ephemeral_dir: "{(folder / "eph").as_posix()}"\n'
    with pytest.raises(ValueError, match=r"ephemeral_dir .*source root docs"):
        _load(tmp_path, sources + extra)
