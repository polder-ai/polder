"""The admin endpoints (/api/run, /api/rebuild-index) fail closed without a configured key.

Also GET /status, whose ``index`` block reports indexing progress (#225).
"""

from __future__ import annotations

import os
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from polder_agent_filesystem.config import EmbeddingsConfig, MediaConfig, Settings
from polder_agent_filesystem.server.app import create_app
from polder_agent_filesystem.storage.database import Database
from polder_agent_filesystem.storage.models import ScannedFile

ENDPOINTS = ("/api/run", "/api/rebuild-index")


def _client(
    tmp_path, api_key: str, jobs: list[bool] | None = None, running: bool = False
) -> tuple[TestClient, Database]:
    settings = Settings()
    settings.server.api_key = api_key
    settings.media = MediaConfig(dir=str(tmp_path / "media"))
    settings.embeddings = EmbeddingsConfig(index_dir=str(tmp_path))
    db = Database(":memory:")
    db.initialize()
    spawned: list[object] = []

    async def job() -> None:
        return None

    def run_pipeline_job(retry_failed: bool = False):
        if jobs is not None:
            jobs.append(retry_failed)
        return job()

    scheduler = SimpleNamespace(
        is_running=running,
        spawn=lambda coro: (spawned.append(coro), coro.close()),
        run_pipeline_job=run_pipeline_job,
        _rebuild_index_in_subprocess=job,
    )
    return TestClient(create_app(settings, db, scheduler)), db  # type: ignore[arg-type]


@pytest.mark.parametrize("path", ENDPOINTS)
def test_disabled_without_a_configured_key(tmp_path, path):
    client, db = _client(tmp_path, api_key="")
    with client:
        res = client.post(path, headers={"X-API-Key": ""})
    db.close()
    assert res.status_code == 403
    assert "disabled" in res.json()["detail"]


@pytest.mark.parametrize("path", ENDPOINTS)
@pytest.mark.parametrize("header", [None, "wrong-key"])
def test_wrong_or_missing_key_is_rejected(tmp_path, path, header):
    client, db = _client(tmp_path, api_key="test-key-not-a-secret")
    headers = {"X-API-Key": header} if header is not None else {}
    with client:
        res = client.post(path, headers=headers)
    db.close()
    assert res.status_code == 401


@pytest.mark.parametrize("path", ENDPOINTS)
def test_correct_key_starts_the_job(tmp_path, path):
    client, db = _client(tmp_path, api_key="test-key-not-a-secret")
    with client:
        res = client.post(path, headers={"X-API-Key": "test-key-not-a-secret"})
    db.close()
    assert res.status_code == 200
    assert res.json() == {"status": "started"}


# --- retry_failed (#402) ---

RUN_PATHS = ("/api/run", "/v1/admin/run")
KEY = "test-key-not-a-secret"


@pytest.mark.parametrize("path", RUN_PATHS)
def test_a_run_without_retry_failed_does_not_retry(tmp_path, path):
    jobs: list[bool] = []
    client, db = _client(tmp_path, api_key=KEY, jobs=jobs)
    with client:
        res = client.post(path, headers={"X-API-Key": KEY})
    db.close()
    assert res.json() == {"status": "started"}
    assert jobs == [False]


@pytest.mark.parametrize("path", RUN_PATHS)
def test_retry_failed_starts_a_retrying_run_and_counts_the_files(tmp_path, path):
    jobs: list[bool] = []
    client, db = _client(tmp_path, api_key=KEY, jobs=jobs)
    for name in ("a.docx", "b.docx", "c.docx"):
        fid = db.insert_file(
            ScannedFile(
                root_key="docs",
                abspath=f"/srv/share/{name}",
                relpath=name,
                extension="docx",
                size_bytes=10,
                mtime=1.0,
            ),
            "hash",
        )
        if name != "c.docx":
            db.mark_error(fid, "parse failed", 6, 10, 1.0, "hash")
    with client:
        res = client.post(f"{path}?retry_failed=true", headers={"X-API-Key": KEY})
    db.close()
    assert res.status_code == 200
    assert res.json() == {"status": "started", "files_to_retry": 2}
    assert jobs == [True]


@pytest.mark.parametrize("path", RUN_PATHS)
def test_retry_failed_still_needs_the_key(tmp_path, path):
    jobs: list[bool] = []
    client, db = _client(tmp_path, api_key=KEY, jobs=jobs)
    with client:
        res = client.post(f"{path}?retry_failed=true", headers={"X-API-Key": "wrong"})
    db.close()
    assert res.status_code == 401
    assert jobs == []


def test_retry_failed_with_a_running_run_starts_nothing(tmp_path):
    jobs: list[bool] = []
    client, db = _client(tmp_path, api_key=KEY, jobs=jobs, running=True)
    with client:
        res = client.post("/api/run?retry_failed=true", headers={"X-API-Key": KEY})
    db.close()
    assert res.json() == {"status": "already-running"}
    assert jobs == []


# --- GET /status: the index block (#225) ---

_STATUS_KEYS = {"last_run", "stats", "pipeline_running", "potential_domains", "schedule"}


def test_status_keeps_its_keys_and_adds_the_index_block(tmp_path):
    from polder_agent_filesystem.config import SourceRootConfig, SourcesConfig

    client, db = _client(tmp_path, api_key="")
    with client:
        empty = client.get("/status").json()
    db.close()

    assert set(empty) == _STATUS_KEYS | {"index"}
    assert empty["index"] == {
        "roots": [],
        "run": None,
        "files_to_retry": 0,
        "files_unclassified": 0,
        "uploads_folder": None,
    }

    settings = Settings()
    settings.media = MediaConfig(dir=str(tmp_path / "media"))
    settings.embeddings = EmbeddingsConfig(index_dir=str(tmp_path))
    settings.sources = SourcesConfig(
        roots=[SourceRootConfig(key="docs", path=str(tmp_path / "docs"))]
    )
    db = Database(":memory:")
    db.initialize()
    run_id = db.start_run(os.getpid())  # this test process: alive
    db.update_progress(run_id, "parse", 120, 800, 3)
    with TestClient(create_app(settings, db)) as live:
        index = live.get("/status").json()["index"]
    db.close()

    assert index["roots"] == [{"key": "docs", "path": str(tmp_path / "docs")}]
    assert index["run"] == {
        "id": run_id,
        "state": "running",
        "phase": "parse",
        "files_done": 120,
        "files_total": 800,
        "files_failed": 3,
        "started_at": index["run"]["started_at"],
        "ended_at": None,
        "error": None,
    }
