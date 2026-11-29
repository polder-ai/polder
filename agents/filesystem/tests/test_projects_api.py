"""The /projects routes end to end: upload, status, search, deletion, ids, token, limits.

Everything runs offline in tmp_path: the ingest job runs in-process (the queue's runner hook)
with a bag-of-words stub instead of the embedding model, and the documents are synthetic.
"""

from __future__ import annotations

import asyncio
import io
import logging
import sqlite3
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from polder_agent_filesystem.projects import ENV_TOKEN, PENDING_STATUSES
from polder_agent_filesystem.projects.ingest import ingest_project
from polder_agent_filesystem.projects.store import ProjectStore, open_project_db
from polder_agent_filesystem.rag import search as search_mod
from polder_agent_filesystem.server.app import create_app
from polder_agent_filesystem.storage.database import Database
from polder_sdk.mediastore import MediaStore

PID = "0b6f3f5e-1c2d-4e5f-8a9b-0c1d2e3f4a5b"
PID2 = "1c7a4b6f-2d3e-4f60-9bac-1d2e3f4a5b6c"
DID = "2d8b5c70-3e4f-4061-8cbd-2e3f4a5b6c7d"
DID2 = "3e9c6d81-4f50-4172-adce-3f4a5b6c7d8e"
#: The bearer token these tests configure (a test value, not a secret).
PROJECTS_TOKEN = "test-only-projects-token-0123456789"
AUTH = {"Authorization": f"Bearer {PROJECTS_TOKEN}"}

KIWI = "Kiwi growers in the valley harvest in May. The kiwi crop was large this year."
BRIDGE = "The bridge inspection found rust on the north span. Repairs start in spring."


@pytest.fixture(autouse=True)
def _clean_shard_cache():
    search_mod.invalidate_shard_cache()
    yield
    search_mod.invalidate_shard_cache()


class _Runner:
    """In-process job runner; ``enabled = False`` simulates a job that has not run yet."""

    def __init__(self, settings: Any, embedder: Any) -> None:
        self.settings = settings
        self.embedder = embedder
        self.enabled = True
        self.runs: list[str] = []

    async def __call__(self, project_id: str) -> int:
        self.runs.append(project_id)
        if self.enabled:
            await asyncio.to_thread(
                ingest_project, self.settings, project_id, embedder=self.embedder
            )
        return 0


@pytest.fixture
def runner(projects_settings, bow_embedder) -> _Runner:
    return _Runner(projects_settings, bow_embedder)


def _client(settings: Any, runner: Any, token: str | None = PROJECTS_TOKEN) -> TestClient:
    db = Database(":memory:")
    db.initialize()
    return TestClient(
        create_app(settings, db, projects_token=token, projects_runner=runner),
        raise_server_exceptions=False,
    )


@pytest.fixture
def client(projects_settings, runner):
    with _client(projects_settings, runner) as test_client:
        yield test_client


def _put(
    client: TestClient,
    body: bytes,
    ext: str = "txt",
    pid: str = PID,
    did: str = DID,
    headers: dict[str, str] | None = None,
) -> Any:
    return client.put(
        f"/projects/{pid}/documents/{did}",
        params={"ext": ext},
        content=body,
        headers={**AUTH, "Content-Type": "application/octet-stream", **(headers or {})},
    )


def _documents(client: TestClient, pid: str = PID) -> list[dict[str, Any]]:
    response = client.get(f"/projects/{pid}/documents", headers=AUTH)
    assert response.status_code == 200
    return response.json()["documents"]


def _wait_settled(client: TestClient, pid: str = PID, timeout: float = 20.0) -> list[dict]:
    deadline = time.monotonic() + timeout
    while True:
        docs = _documents(client, pid)
        if docs and all(d["status"] not in PENDING_STATUSES for d in docs):
            return docs
        if time.monotonic() > deadline:
            raise AssertionError(f"documents did not settle: {docs}")
        time.sleep(0.02)


def _search(client: TestClient, query: str, pid: str = PID, top_k: int = 5) -> list[dict]:
    response = client.post(
        f"/projects/{pid}/search", json={"query": query, "topK": top_k}, headers=AUTH
    )
    assert response.status_code == 200, response.text
    return response.json()["hits"]


def _blank_pdf() -> bytes:
    from reportlab.pdfgen import canvas

    buffer = io.BytesIO()
    pdf = canvas.Canvas(buffer)
    pdf.showPage()  # a page without a text layer, like a scan without OCR
    pdf.save()
    return buffer.getvalue()


def _project_dir(settings: Any, pid: str = PID) -> Path:
    return Path(settings.projects.dir) / pid


# --- upload, status, search ------------------------------------------------------------------


def test_an_upload_becomes_ready_and_searchable(client, projects_settings):
    response = _put(client, KIWI.encode())

    assert response.status_code == 202
    body = response.json()
    assert body["id"] == DID
    assert body["status"] == "queued"
    assert body["sizeBytes"] == len(KIWI.encode())
    assert len(body["sha256"]) == 64

    assert _wait_settled(client) == [{"id": DID, "status": "ready", "errorCode": None}]
    stored = _project_dir(projects_settings) / "files" / f"{DID}.txt"
    assert stored.read_bytes() == KIWI.encode()

    hits = _search(client, "When is the kiwi harvest?")
    assert hits
    assert hits[0]["documentId"] == DID
    assert "kiwi" in hits[0]["text"].lower()
    assert set(hits[0]) == {"documentId", "chunkId", "text", "score", "metadata"}
    # No local path ever leaves the agent.
    assert str(projects_settings.projects.dir) not in str(hits)
    assert hits[0]["metadata"] == {"extension": "txt"}


def test_search_ranks_the_matching_document_first_and_respects_top_k(client):
    assert _put(client, KIWI.encode()).status_code == 202
    assert _put(client, BRIDGE.encode(), did=DID2).status_code == 202
    _wait_settled(client)

    assert _search(client, "rust on the bridge span")[0]["documentId"] == DID2
    assert len(_search(client, "kiwi", top_k=1)) == 1


def test_a_scanned_pdf_without_ocr_fails_with_no_text(client):
    assert _put(client, _blank_pdf(), ext="pdf").status_code == 202
    assert _wait_settled(client) == [{"id": DID, "status": "failed", "errorCode": "no_text"}]
    assert _search(client, "anything") == []


def test_status_reports_the_agent_limits(client, projects_settings):
    response = client.get("/projects/status", headers=AUTH)
    assert response.json() == {
        "available": True,
        "maxFileSizeMb": 25,
        "allowedExtensions": ["pdf", "docx", "xlsx", "txt", "md", "html"],
    }


def test_the_project_list_holds_ids_with_a_directory_only(client, projects_settings):
    assert client.get("/projects", headers=AUTH).json() == {"projects": []}
    assert _put(client, KIWI.encode()).status_code == 202
    base = Path(projects_settings.projects.dir)
    (base / ".deleting-something").mkdir()
    (base / "not-a-project").mkdir()
    assert client.get("/projects", headers=AUTH).json() == {"projects": [PID]}


def test_unknown_projects_have_no_documents_and_no_hits(client, projects_settings):
    assert _documents(client, PID2) == []
    assert _search(client, "kiwi", pid=PID2) == []
    # Reading never creates a project.
    assert not _project_dir(projects_settings, PID2).exists()


# --- upload checks -----------------------------------------------------------------------------


@pytest.mark.parametrize("ext", ["exe", "doc", "zip", "", "TXT", "txt/../x"])
def test_an_extension_outside_the_allow_list_is_415(client, projects_settings, ext):
    response = _put(client, KIWI.encode(), ext=ext)
    assert response.status_code == 415
    assert response.json() == {"detail": "type_not_allowed"}
    assert not Path(projects_settings.projects.dir).exists()


def test_an_extension_switched_off_in_the_config_is_415(projects_settings, runner):
    projects_settings.projects.allowed_extensions = ["pdf"]
    with _client(projects_settings, runner) as client:
        assert _put(client, KIWI.encode(), ext="txt").status_code == 415


@pytest.mark.parametrize(
    ("ext", "body"),
    [("pdf", b"plain text, not a PDF"), ("docx", b"%PDF-1.7\n"), ("txt", b"MZ\x00\x00binary")],
)
def test_content_that_does_not_match_the_extension_is_415(client, projects_settings, ext, body):
    response = _put(client, body, ext=ext)
    assert response.status_code == 415
    assert response.json() == {"detail": "content_mismatch"}
    assert list((_project_dir(projects_settings) / "files").iterdir()) == []
    assert _documents(client) == []


def test_a_declared_size_over_the_cap_is_413_before_the_body_is_read(projects_settings, runner):
    projects_settings.projects.max_file_size_mb = 1
    with _client(projects_settings, runner) as client:
        response = _put(client, b"x" * (1024 * 1024 + 1))
        assert response.status_code == 413
        assert response.json() == {"detail": "too_large"}
        assert not Path(projects_settings.projects.dir).exists()
        # Exactly the cap is fine.
        assert _put(client, b"x" * (1024 * 1024)).status_code == 202


@pytest.mark.asyncio
async def test_the_cap_holds_while_streaming_even_when_the_header_lies(projects_settings, runner):
    """A body larger than its Content-Length is cut off at the cap; the partial file goes."""
    projects_settings.projects.max_file_size_mb = 1
    app = create_app(
        projects_settings,
        Database(":memory:"),
        projects_token=PROJECTS_TOKEN,
        projects_runner=runner,
    )
    chunks = [b"x" * 65536] * 20  # 1.25 MiB, declared as 100 bytes
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        body = chunks.pop() if chunks else b""
        return {"type": "http.request", "body": body, "more_body": bool(chunks)}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "PUT",
        "scheme": "http",
        "path": f"/projects/{PID}/documents/{DID}",
        "raw_path": f"/projects/{PID}/documents/{DID}".encode(),
        "root_path": "",
        "query_string": b"ext=txt",
        "headers": [
            (b"host", b"127.0.0.1"),
            (b"authorization", f"Bearer {PROJECTS_TOKEN}".encode()),
            (b"content-length", b"100"),
        ],
        "client": ("127.0.0.1", 50000),
        "server": ("127.0.0.1", 7777),
    }
    await app(scope, receive, send)

    assert sent[0]["status"] == 413
    files = _project_dir(projects_settings) / "files"
    assert list(files.iterdir()) == []


def test_a_missing_content_length_is_411(client):
    def body():
        yield KIWI.encode()

    response = client.put(
        f"/projects/{PID}/documents/{DID}",
        params={"ext": "txt"},
        content=body(),
        headers=AUTH,
    )
    assert response.status_code == 411


def test_an_existing_document_id_is_409(client):
    assert _put(client, KIWI.encode()).status_code == 202
    response = _put(client, BRIDGE.encode())
    assert response.status_code == 409
    assert response.json() == {"detail": "exists"}
    # Another extension for the same id is the same document.
    assert _put(client, b"# notes", ext="md").status_code == 409


# --- ids and paths -------------------------------------------------------------------------------

BAD_IDS = [
    "not-a-uuid",
    PID.upper(),
    "0b6f3f5e-1c2d-1e5f-8a9b-0c1d2e3f4a5b",  # version 1
    "0b6f3f5e-1c2d-4e5f-7a9b-0c1d2e3f4a5b",  # wrong variant
    f"{PID}%0A",
    "%2E%2E",
    "..%2F..%2Fetc",
]


@pytest.mark.parametrize("bad", BAD_IDS)
def test_an_invalid_project_id_is_404_without_touching_the_disk(client, projects_settings, bad):
    for method, path, kwargs in [
        ("PUT", f"/projects/{bad}/documents/{DID}?ext=txt", {"content": KIWI.encode()}),
        ("GET", f"/projects/{bad}/documents", {}),
        ("DELETE", f"/projects/{bad}/documents/{DID}", {}),
        ("DELETE", f"/projects/{bad}", {}),
        ("POST", f"/projects/{bad}/search", {"json": {"query": "kiwi", "topK": 3}}),
    ]:
        response = client.request(method, path, headers=AUTH, **kwargs)
        assert response.status_code == 404, (method, path, response.status_code)
    assert not Path(projects_settings.projects.dir).exists()


@pytest.mark.parametrize("bad", BAD_IDS)
def test_an_invalid_document_id_is_404_without_touching_the_disk(client, projects_settings, bad):
    assert _put(client, KIWI.encode(), did=bad).status_code == 404
    assert client.delete(f"/projects/{PID}/documents/{bad}", headers=AUTH).status_code == 404
    assert not Path(projects_settings.projects.dir).exists()


def test_the_search_body_is_validated(client):
    for body in [{"query": ""}, {"query": "kiwi", "topK": 0}, {"query": "kiwi", "topK": 51}, []]:
        response = client.post(f"/projects/{PID}/search", json=body, headers=AUTH)
        assert response.status_code == 422


# --- token -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "headers",
    [{}, {"Authorization": "Bearer wrong-but-well-formed-token"}, {"Authorization": "Basic eA=="}],
    ids=["missing", "wrong", "basic"],
)
def test_a_missing_or_wrong_token_is_401_and_the_body_never_lands(
    client, projects_settings, headers
):
    response = client.put(
        f"/projects/{PID}/documents/{DID}", params={"ext": "txt"}, content=KIWI, headers=headers
    )
    assert response.status_code == 401
    assert response.json() == {"detail": "unauthorized"}
    assert response.headers["www-authenticate"] == "Bearer"
    for path in ["/projects", "/projects/status", f"/projects/{PID}/documents"]:
        assert client.get(path, headers=headers).status_code == 401
    assert not Path(projects_settings.projects.dir).exists()


def test_without_a_token_the_routes_fail_closed_with_503(projects_settings, runner, caplog):
    caplog.set_level(logging.WARNING)
    with _client(projects_settings, runner, token=None) as client:
        for method, path in [
            ("GET", "/projects/status"),
            ("GET", "/projects"),
            ("PUT", f"/projects/{PID}/documents/{DID}?ext=txt"),
            ("POST", f"/projects/{PID}/search"),
            ("DELETE", f"/projects/{PID}"),
        ]:
            response = client.request(method, path, headers=AUTH, content=b"x")
            assert response.status_code == 503, (method, path)
            assert response.json() == {"detail": "projects_unavailable"}
        # The rest of the agent is unaffected.
        assert client.get("/healthz").status_code == 200
    warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert [ENV_TOKEN in r.getMessage() for r in warnings] == [True]
    assert not Path(projects_settings.projects.dir).exists()


def test_projects_switched_off_answer_503_even_with_a_token(projects_settings, runner):
    projects_settings.projects.enabled = False
    with _client(projects_settings, runner) as client:
        response = client.get("/projects/status", headers=AUTH)
    assert response.status_code == 503
    assert response.json() == {"detail": "projects_unavailable"}


# --- deletion ----------------------------------------------------------------------------------


def test_a_deleted_document_leaves_search_at_once_and_the_shard_after_compaction(
    client, projects_settings, runner, bow_embedder
):
    assert _put(client, KIWI.encode()).status_code == 202
    assert _put(client, BRIDGE.encode(), did=DID2).status_code == 202
    _wait_settled(client)
    runner.enabled = False  # the compaction job does not run yet

    response = client.delete(f"/projects/{PID}/documents/{DID}", headers=AUTH)

    assert response.status_code == 200
    assert response.json() == {"id": DID, "deleted": True}
    assert [d["id"] for d in _documents(client)] == [DID2]
    assert all(hit["documentId"] != DID for hit in _search(client, "kiwi harvest"))
    assert not (_project_dir(projects_settings) / "files" / f"{DID}.txt").exists()

    # The shard still holds its vectors until the queued compaction runs.
    shard_meta = _project_dir(projects_settings) / "index" / "project_meta_documents.json"
    assert DID in shard_meta.read_text(encoding="utf-8")
    ingest_project(projects_settings, PID, embedder=bow_embedder)
    assert DID not in shard_meta.read_text(encoding="utf-8")
    assert DID2 in shard_meta.read_text(encoding="utf-8")
    with open_project_db(_project_dir(projects_settings) / "project.db", create=False) as db:
        assert db.compaction_generation() == 0

    again = client.delete(f"/projects/{PID}/documents/{DID}", headers=AUTH)
    assert again.status_code == 404
    assert again.json() == {"detail": "not_found"}


def test_deleting_the_last_document_removes_the_shard(client, projects_settings):
    assert _put(client, KIWI.encode()).status_code == 202
    _wait_settled(client)
    assert client.delete(f"/projects/{PID}/documents/{DID}", headers=AUTH).status_code == 200
    index = _project_dir(projects_settings) / "index" / "project_documents.faiss"
    deadline = time.monotonic() + 10
    while index.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert not index.exists()
    assert _search(client, "kiwi") == []


def test_deleting_a_project_removes_everything_and_is_idempotent(client, projects_settings):
    assert _put(client, KIWI.encode()).status_code == 202
    assert _put(client, BRIDGE.encode(), did=DID2).status_code == 202
    _wait_settled(client)
    assert _search(client, "kiwi")  # loads the shard into the cache
    project_dir = _project_dir(projects_settings)

    response = client.delete(f"/projects/{PID}", headers=AUTH)

    assert response.status_code == 200
    assert response.json() == {"id": PID, "deletedDocuments": 2}
    assert not project_dir.exists()
    assert list(Path(projects_settings.projects.dir).iterdir()) == []
    assert not any(str(project_dir) in key for key in search_mod._shard_cache)
    assert client.get("/projects", headers=AUTH).json() == {"projects": []}
    assert _documents(client) == []
    assert _search(client, "kiwi") == []

    again = client.delete(f"/projects/{PID}", headers=AUTH)
    assert again.status_code == 200
    assert again.json() == {"id": PID, "deletedDocuments": 0}


def test_deleting_one_project_leaves_the_other_alone(client):
    assert _put(client, KIWI.encode()).status_code == 202
    assert _put(client, KIWI.encode(), pid=PID2).status_code == 202
    _wait_settled(client)
    _wait_settled(client, PID2)
    assert client.delete(f"/projects/{PID}", headers=AUTH).status_code == 200
    assert _search(client, "kiwi", pid=PID2)[0]["documentId"] == DID


# --- media -------------------------------------------------------------------------------------


def test_media_never_serves_a_project_image(client, projects_settings):
    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (128, 128), (200, 40, 40)).save(buffer, format="PNG")
    record = MediaStore(_project_dir(projects_settings) / "media").put(buffer.getvalue(), ext="png")
    assert record.path.is_file()
    assert client.get(f"/media/{record.media_id}").status_code == 404


# --- crash recovery ------------------------------------------------------------------------------


def test_documents_left_mid_job_are_queued_again_at_start(projects_settings, runner):
    store = ProjectStore(projects_settings.projects)
    paths = store.paths(PID)
    paths.files_dir.mkdir(parents=True)
    paths.file_path(DID, "txt").write_text(KIWI, encoding="utf-8")
    paths.file_path(DID2, "md").write_text(BRIDGE, encoding="utf-8")
    stray = paths.part_path("4fad7e92-5061-4283-8edf-4a5b6c7d8e9f", "txt")
    stray.write_bytes(b"half an upload")
    tombstone = Path(projects_settings.projects.dir) / f".deleting-{PID2}-abcd1234"
    (tombstone / "files").mkdir(parents=True)
    with open_project_db(paths.db_path, create=True) as db:
        db.add_document(DID, "txt", len(KIWI), "0" * 64)
        db.add_document(DID2, "md", len(BRIDGE), "1" * 64)
        db.set_status(DID, "parsing")
        db.set_status(DID2, "indexing")

    with _client(projects_settings, runner) as client:
        docs = _wait_settled(client)
        assert {d["id"]: d["status"] for d in docs} == {DID: "ready", DID2: "ready"}
        assert _search(client, "bridge rust")[0]["documentId"] == DID2

    assert runner.runs
    assert set(runner.runs) == {PID}
    assert not stray.exists()
    assert not tombstone.exists()


def test_a_stored_file_that_went_missing_fails_with_file_missing(projects_settings, bow_embedder):
    paths = ProjectStore(projects_settings.projects).paths(PID)
    with open_project_db(paths.db_path, create=True) as db:
        db.add_document(DID, "txt", 10, "0" * 64)
    ingest_project(projects_settings, PID, embedder=bow_embedder)
    with open_project_db(paths.db_path, create=False) as db:
        assert db.list_documents() == [{"id": DID, "status": "failed", "errorCode": "file_missing"}]


def test_an_embedding_failure_fails_with_index_failed(projects_settings):
    class Broken:
        dimension = 8

        def embed(self, texts, show_progress_bar=None):
            raise ConnectionError("embedding server down")

    paths = ProjectStore(projects_settings.projects).paths(PID)
    paths.files_dir.mkdir(parents=True)
    paths.file_path(DID, "txt").write_text(KIWI, encoding="utf-8")
    with open_project_db(paths.db_path, create=True) as db:
        db.add_document(DID, "txt", len(KIWI), "0" * 64)

    ingest_project(projects_settings, PID, embedder=Broken())

    with open_project_db(paths.db_path, create=False) as db:
        assert db.list_documents() == [{"id": DID, "status": "failed", "errorCode": "index_failed"}]


def test_reads_never_create_a_project_database(projects_settings):
    paths = ProjectStore(projects_settings.projects).paths(PID)
    with pytest.raises(sqlite3.OperationalError), open_project_db(paths.db_path, create=False):
        pass
    assert not paths.root.exists()


# --- logs ----------------------------------------------------------------------------------------


def test_logs_never_carry_document_text_or_the_query(client, caplog):
    caplog.set_level(logging.DEBUG)
    assert _put(client, KIWI.encode()).status_code == 202
    _wait_settled(client)
    _search(client, "secret question about orchards")
    client.delete(f"/projects/{PID}", headers=AUTH)

    assert caplog.records
    text = caplog.text.lower()
    assert "kiwi" not in text
    assert "orchards" not in text
    assert PROJECTS_TOKEN not in caplog.text
