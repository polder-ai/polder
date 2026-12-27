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
import zipfile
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
_MIB = 1024 * 1024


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
    max_bytes: int | None = None,
) -> Any:
    return client.put(
        f"/projects/{pid}/documents/{did}",
        params={"ext": ext, **({} if max_bytes is None else {"max_bytes": str(max_bytes)})},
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


def _image_only_pdf() -> bytes:
    """A one-page PDF with only a picture, like a page scan (flat, so no media is harvested)."""
    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (64, 64), "white").save(buffer, format="PDF")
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


def test_a_pdf_without_text_or_images_fails_with_no_text(client):
    assert _put(client, _blank_pdf(), ext="pdf").status_code == 202
    assert _wait_settled(client) == [{"id": DID, "status": "failed", "errorCode": "no_text"}]
    assert _search(client, "anything") == []


def test_a_scanned_pdf_without_ocr_fails_with_scanned(client):
    assert _put(client, _image_only_pdf(), ext="pdf").status_code == 202
    assert _wait_settled(client) == [{"id": DID, "status": "failed", "errorCode": "scanned"}]
    assert _search(client, "anything") == []


def test_status_reports_the_agent_limits(client, projects_settings):
    response = client.get("/projects/status", headers=AUTH)
    assert response.json() == {
        "available": True,
        "maxFileSizeMb": 25,
        "allowedExtensions": ["pdf", "docx", "xlsx", "txt", "md", "html", "doc", "xls"],
        "calculate": True,  # projects.calculation.enabled is on by default (#319)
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


@pytest.mark.parametrize("ext", ["exe", "rtf", "zip", "", "TXT", "txt/../x"])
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


def test_the_gateways_cap_wins_over_config_yaml(projects_settings, runner):
    """The gateway sends its size setting; config.yaml's value from first setup no longer counts."""
    mib = 1024 * 1024
    projects_settings.projects.max_file_size_mb = 1
    with _client(projects_settings, runner) as client:

        def put(body: bytes, max_bytes: int, did: str) -> Any:
            return client.put(
                f"/projects/{PID}/documents/{did}",
                params={"ext": "txt", "max_bytes": str(max_bytes)},
                content=body,
                headers={**AUTH, "Content-Type": "application/octet-stream"},
            )

        # Above config.yaml's 1 MB, within the gateway's 2 MB.
        assert put(b"x" * (mib + 1), 2 * mib, DID).status_code == 202
        # Below config.yaml's 1 MB, above the gateway's cap.
        refused = put(b"x" * 2048, 1024, DID2)
        assert refused.status_code == 413
        assert refused.json() == {"detail": "too_large"}


@pytest.mark.parametrize("max_bytes", ["0", "-1", str(100 * 1024 * 1024 + 1), "ten"])
def test_a_cap_outside_1_byte_to_the_ceiling_is_422(client, projects_settings, max_bytes):
    response = client.put(
        f"/projects/{PID}/documents/{DID}",
        params={"ext": "txt", "max_bytes": max_bytes},
        content=KIWI.encode(),
        headers={**AUTH, "Content-Type": "application/octet-stream"},
    )
    assert response.status_code == 422
    assert not Path(projects_settings.projects.dir).exists()


@pytest.mark.parametrize(("file_s", "job_s", "expected"), [(600, 900, 450), (60, 900, 60)])
def test_the_parser_knows_the_time_limit_a_project_parse_really_has(
    projects_settings, file_s, job_s, expected
):
    """The parser stops tables and OCR at half of its limit, so it must know the lower one."""
    from polder_agent_filesystem.projects.ingest import parse_limits, project_parsers

    projects_settings.parsers.file_timeout_s = file_s
    projects_settings.projects.job_timeout_s = job_s

    assert parse_limits(projects_settings).timeout_s == expected
    assert project_parsers(projects_settings).file_timeout_s == expected


def test_the_parsers_never_refuse_for_size_what_the_upload_let_in(projects_settings, tmp_path):
    """A per-type cap below the upload cap (20 MB .doc under 25 MB uploads) no longer applies."""
    from polder_agent_filesystem.config import (
        PROJECT_MAX_FILE_SIZE_MB_CEILING,
        ParserExtensionConfig,
    )
    from polder_agent_filesystem.projects.ingest import project_parsers
    from polder_agent_filesystem.projects.parse_worker import parse_upload

    for ext in ("txt", "doc", "xls", "html"):
        projects_settings.parsers.extensions[ext] = ParserExtensionConfig(max_bytes_mb=1)
    parsers = project_parsers(projects_settings)
    assert {ext: cfg.max_bytes_mb for ext, cfg in parsers.extensions.items()} == dict.fromkeys(
        projects_settings.projects.allowed_extensions, PROJECT_MAX_FILE_SIZE_MB_CEILING
    )
    # The domain shards keep their own caps.
    assert projects_settings.parsers.extensions["doc"].max_bytes_mb == 1

    upload = tmp_path / "large.txt"
    upload.write_text((KIWI + "\n") * (1024 * 1024 // len(KIWI) + 10), encoding="utf-8")
    assert upload.stat().st_size > 1024 * 1024
    code, text, _media, _detail = parse_upload(
        (str(upload), "txt"),
        parsers,
        projects_settings.media,
        PROJECT_MAX_FILE_SIZE_MB_CEILING,
    )
    assert code is None
    assert text.startswith("Kiwi growers")


def _stored_cap(settings: Any, did: str) -> int | None:
    with open_project_db(_project_dir(settings) / "project.db", create=False) as db:
        return db.get_document(did)["max_bytes"]


def test_the_cap_that_applied_is_stored_with_the_document(projects_settings, runner):
    projects_settings.projects.max_file_size_mb = 3
    runner.enabled = False
    with _client(projects_settings, runner) as client:
        assert _put(client, KIWI.encode(), max_bytes=2 * _MIB).status_code == 202
        assert _put(client, BRIDGE.encode(), did=DID2).status_code == 202

    assert _stored_cap(projects_settings, DID) == 2 * _MIB
    assert _stored_cap(projects_settings, DID2) == 3 * _MIB


@pytest.mark.parametrize("failed_job", [False, True], ids=["first-job", "after-a-failed-job"])
def test_a_stored_file_over_its_own_cap_is_never_parsed(
    projects_settings, runner, bow_embedder, monkeypatch, failed_job
):
    """#403: the job holds the file to the cap of its upload, not to the 100 MB ceiling."""
    from polder_agent_filesystem.processor.isolation import ParseProcesses

    runner.enabled = False
    with _client(projects_settings, runner) as client:
        assert _put(client, KIWI.encode(), max_bytes=_MIB).status_code == 202
    paths = ProjectStore(projects_settings.projects).paths(PID)
    with paths.file_path(DID, "txt").open("ab") as stored:
        stored.write(b" " * _MIB)
    if failed_job:
        with open_project_db(paths.db_path, create=False) as db:
            db.set_status(DID, "parsing")
            assert db.record_failed_job(3) == (1, 0)  # the job itself queues it again

    def parsed(self, task):
        raise AssertionError("a parser must not see the file")

    monkeypatch.setattr(ParseProcesses, "run", parsed)
    ingest_project(projects_settings, PID, embedder=bow_embedder)

    with open_project_db(paths.db_path, create=False) as db:
        assert db.list_documents() == [{"id": DID, "status": "failed", "errorCode": "too_large"}]


def test_a_file_deleted_before_its_size_check_fails_alone(
    projects_settings, bow_embedder, monkeypatch
):
    from polder_agent_filesystem.projects import ingest as ingest_mod

    def gone(path, document):
        raise FileNotFoundError(path)

    monkeypatch.setattr(ingest_mod, "exceeds_upload_cap", gone)
    paths = ProjectStore(projects_settings.projects).paths(PID)
    paths.files_dir.mkdir(parents=True)
    paths.file_path(DID, "txt").write_text(KIWI, encoding="utf-8")
    with open_project_db(paths.db_path, create=True) as db:
        db.add_document(DID, "txt", len(KIWI), "0" * 64)

    ingest_project(projects_settings, PID, embedder=bow_embedder)

    with open_project_db(paths.db_path, create=False) as db:
        assert db.list_documents() == [{"id": DID, "status": "failed", "errorCode": "file_missing"}]


def test_a_lowered_limit_does_not_fail_a_waiting_file(projects_settings, runner, bow_embedder):
    runner.enabled = False
    with _client(projects_settings, runner) as client:
        body = KIWI.encode() + b" " * _MIB
        assert _put(client, body, max_bytes=2 * _MIB).status_code == 202

    projects_settings.projects.max_file_size_mb = 1
    assert ingest_project(projects_settings, PID, embedder=bow_embedder).ready == 1


def test_a_workbook_that_unpacks_to_many_times_its_cap_is_read(
    projects_settings, runner, bow_embedder
):
    """#307: the guard on the unpacked size keeps the ceiling; a low cap does not scale it."""
    from openpyxl import Workbook

    book = Workbook()
    book.active.append(["kiwi", "harvest"])
    buffer = io.BytesIO()
    book.save(buffer)
    with zipfile.ZipFile(buffer, "a", zipfile.ZIP_DEFLATED) as package:
        package.writestr("xl/media/filler.bin", bytes(21 * _MIB))  # over 20 times a 1 MiB cap
    runner.enabled = False
    with _client(projects_settings, runner) as client:
        assert _put(client, buffer.getvalue(), ext="xlsx", max_bytes=_MIB).status_code == 202

    assert ingest_project(projects_settings, PID, embedder=bow_embedder).ready == 1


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
    assert not any(str(project_dir) in key for key in search_mod._bounded_cache)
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
    assert client.get(f"/v1/media/{record.media_id}").status_code == 404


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


class _Crash(BaseException):
    """Ends the in-process job the way a hard crash ends the subprocess (not an Exception)."""


def test_a_document_that_keeps_crashing_the_job_fails_and_spares_the_others(
    projects_settings, bow_embedder, monkeypatch
):
    """No endless retries: a failed job counts against the document it was parsing only."""
    from polder_agent_filesystem.projects import ingest as ingest_mod

    projects_settings.projects.max_attempts = 2
    real_parse = ingest_mod._parse

    def parse(settings, paths, doc, runner):
        if doc["id"] == DID2:
            raise _Crash
        return real_parse(settings, paths, doc, runner)

    monkeypatch.setattr(ingest_mod, "_parse", parse)
    runs: list[str] = []

    async def crashing_runner(project_id: str) -> int:
        runs.append(project_id)
        try:
            await asyncio.to_thread(
                ingest_project, projects_settings, project_id, embedder=bow_embedder
            )
        except _Crash:
            return 1
        return 0

    with _client(projects_settings, crashing_runner) as client:
        assert _put(client, KIWI.encode()).status_code == 202
        assert _put(client, BRIDGE.encode(), did=DID2).status_code == 202
        docs = _wait_settled(client)

    assert {d["id"]: (d["status"], d["errorCode"]) for d in docs} == {
        DID: ("ready", None),
        DID2: ("failed", "parse_failed"),
    }
    assert 2 <= len(runs) <= 4  # bounded: two failures, then the rest finishes
    with open_project_db(_project_dir(projects_settings) / "project.db", create=False) as db:
        rows = db._query("SELECT id, attempts FROM project_documents")
    assert {r["id"]: r["attempts"] for r in rows} == {DID: 0, DID2: 2}


def test_the_server_limits_each_job_per_pending_document(projects_settings, runner):
    projects_settings.projects.job_timeout_s = 120
    paths = ProjectStore(projects_settings.projects).paths(PID)
    with open_project_db(paths.db_path, create=True) as db:
        for did, status in ((DID, "queued"), (DID2, "parsing"), (PID2, "ready")):
            db.add_document(did, "txt", 1, "0" * 64)
            db.set_status(did, status)
    runner.enabled = False

    with _client(projects_settings, runner) as client:
        service = client.app.state.projects
        assert service.queue._timeout_s == 120
        assert service.queue._job_size == service.pending_documents
        assert service.pending_documents(PID) == 2
        assert service.pending_documents(PID2) == 1  # no such project: the plain limit


def test_a_job_that_dies_while_indexing_counts_against_the_batch(projects_settings):
    paths = ProjectStore(projects_settings.projects).paths(PID)
    with open_project_db(paths.db_path, create=True) as db:
        db.add_document(DID, "txt", 1, "0" * 64)
        db.add_document(DID2, "txt", 1, "1" * 64)
        db.set_status(DID, "indexing")
        db.set_status(DID2, "ready")
        assert db.record_failed_job(2) == (1, 0)
        assert db.get_document(DID)["status"] == "indexing"
        assert db.record_failed_job(2) == (1, 1)
        assert db.list_documents() == [
            {"id": DID, "status": "failed", "errorCode": "index_failed"},
            {"id": DID2, "status": "ready", "errorCode": None},
        ]
        assert db.requeue_interrupted() == 0  # a document that gave up is never taken again


def test_an_older_project_database_gains_the_attempts_column(projects_settings):
    paths = ProjectStore(projects_settings.projects).paths(PID)
    paths.root.mkdir(parents=True)
    conn = sqlite3.connect(paths.db_path)
    conn.execute(
        "CREATE TABLE project_documents (id TEXT PRIMARY KEY, extension TEXT NOT NULL, "
        "size_bytes INTEGER NOT NULL, sha256 TEXT NOT NULL, status TEXT NOT NULL, "
        "error_code TEXT, full_text TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
    )
    conn.execute(
        "INSERT INTO project_documents VALUES (?, 'txt', 1, ?, 'parsing', NULL, NULL, 't', 't')",
        (DID, "0" * 64),
    )
    conn.commit()
    conn.close()

    with open_project_db(paths.db_path, create=False) as db:
        assert db.record_failed_job(1) == (1, 1)
        assert db.list_documents() == [{"id": DID, "status": "failed", "errorCode": "parse_failed"}]
    with open_project_db(paths.db_path, create=False) as db:  # the migration runs only once
        assert db.get_document(DID)["status"] == "failed"


def test_a_0_1_0_project_database_gains_the_max_bytes_column(projects_settings, bow_embedder):
    """A document queued by 0.1.0 has no recorded cap and is read under the ceiling, as before."""
    paths = ProjectStore(projects_settings.projects).paths(PID)
    paths.files_dir.mkdir(parents=True)
    paths.file_path(DID, "txt").write_text(KIWI, encoding="utf-8")
    conn = sqlite3.connect(paths.db_path)
    conn.execute(
        "CREATE TABLE project_documents (id TEXT PRIMARY KEY, extension TEXT NOT NULL, "
        "size_bytes INTEGER NOT NULL, sha256 TEXT NOT NULL, status TEXT NOT NULL, "
        "error_code TEXT, full_text TEXT, attempts INTEGER NOT NULL DEFAULT 0, "
        "created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
    )
    conn.execute(
        "INSERT INTO project_documents VALUES (?, 'txt', ?, ?, 'queued', NULL, NULL, 0, 't', 't')",
        (DID, len(KIWI), "0" * 64),
    )
    conn.commit()
    conn.close()

    assert ingest_project(projects_settings, PID, embedder=bow_embedder).ready == 1

    with open_project_db(paths.db_path, create=False) as db:  # the migration runs only once
        document = db.get_document(DID)
    assert document["status"] == "ready"
    assert document["max_bytes"] is None


_KNOWN_MEDIA = "a" * 64
_STRAY_MEDIA = "b" * 64


def _media_files(paths) -> tuple[list[Path], list[Path]]:
    """One recorded image and the leftovers of a killed job; returns (kept, strays)."""
    known = paths.media_dir / "aa" / f"{_KNOWN_MEDIA}.png"
    strays = [
        paths.media_dir / "bb" / f"{_STRAY_MEDIA}.png",
        paths.media_dir / "bb" / f"{_STRAY_MEDIA}.ocr.txt",
        paths.media_dir / "bb" / f"{_STRAY_MEDIA}.w256.webp",
        paths.media_dir / "aa" / "tmpq1w2e3.part",
    ]
    for path in [known, *strays]:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"synthetic")
    return [known], strays


def _project_with_a_recorded_image(settings) -> Any:
    paths = ProjectStore(settings.projects).paths(PID)
    paths.files_dir.mkdir(parents=True)
    paths.file_path(DID, "txt").write_text(KIWI, encoding="utf-8")
    with open_project_db(paths.db_path, create=True) as db:
        db.add_document(DID, "txt", len(KIWI), "0" * 64)
        db.upsert_media_for_file(DID, [{"media_id": _KNOWN_MEDIA, "ext": "png"}])
    return paths


def test_images_a_killed_job_left_behind_are_removed_at_start(projects_settings, runner):
    paths = _project_with_a_recorded_image(projects_settings)
    kept, strays = _media_files(paths)
    runner.enabled = False

    with _client(projects_settings, runner):
        pass

    assert all(p.exists() for p in kept)
    assert not any(p.exists() for p in strays)


def test_images_a_killed_job_left_behind_are_removed_after_the_job(projects_settings):
    paths = _project_with_a_recorded_image(projects_settings)
    leftovers: list[list[Path]] = []

    async def killed_runner(project_id: str) -> int:
        leftovers.append(_media_files(paths)[1])  # written while the job "runs"
        return -9

    with _client(projects_settings, killed_runner) as client:
        assert _put(client, BRIDGE.encode(), did=DID2).status_code == 202
        service = client.app.state.projects
        deadline = time.monotonic() + 10
        while (not leftovers or service.queue.is_running(PID)) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert leftovers
        assert not any(p.exists() for p in leftovers[0])
    assert (paths.media_dir / "aa" / f"{_KNOWN_MEDIA}.png").exists()


def test_the_lock_map_holds_no_entry_once_a_project_is_deleted(client):
    assert _put(client, KIWI.encode()).status_code == 202
    _wait_settled(client)
    assert client.delete(f"/projects/{PID}/documents/{DID}", headers=AUTH).status_code == 200
    assert client.delete(f"/projects/{PID}", headers=AUTH).status_code == 200
    assert client.app.state.projects._locks == {}


def test_a_parse_error_logs_its_type_never_its_message(
    projects_settings, caplog, monkeypatch, parse_fakes
):
    from polder_agent_filesystem.projects import ingest as ingest_mod

    # Parsing runs in a child process: the fake replaces extract_document there.
    monkeypatch.setattr(ingest_mod, "parse_upload", parse_fakes.upload_with_parse_error)
    caplog.set_level(logging.DEBUG, logger="filesystem.projects.ingest")
    paths = ProjectStore(projects_settings.projects).paths(PID)
    paths.files_dir.mkdir(parents=True)
    paths.file_path(DID, "txt").write_text(KIWI, encoding="utf-8")
    with open_project_db(paths.db_path, create=True) as db:
        db.add_document(DID, "txt", len(KIWI), "0" * 64)

    ingest_project(projects_settings, PID, embedder=None)

    assert "ParseError" in caplog.text
    assert "kiwi" not in caplog.text.lower()


def test_an_unsupported_format_fails_as_parse_failed_and_logs_only_its_reason(
    projects_settings, caplog, monkeypatch, parse_fakes
):
    from polder_agent_filesystem.projects import ingest as ingest_mod

    monkeypatch.setattr(ingest_mod, "parse_upload", parse_fakes.upload_in_unsupported_format)
    caplog.set_level(logging.DEBUG, logger="filesystem.projects.ingest")
    paths = ProjectStore(projects_settings.projects).paths(PID)
    paths.files_dir.mkdir(parents=True)
    paths.file_path(DID, "txt").write_text(KIWI, encoding="utf-8")
    with open_project_db(paths.db_path, create=True) as db:
        db.add_document(DID, "txt", len(KIWI), "0" * 64)

    ingest_project(projects_settings, PID, embedder=None)

    with open_project_db(paths.db_path, create=False) as db:
        assert db.list_documents() == [{"id": DID, "status": "failed", "errorCode": "parse_failed"}]
    assert "unsupported format (encrypted)" in caplog.text
    assert "kiwi" not in caplog.text.lower()


def test_an_upload_that_hangs_the_parser_fails_as_too_large_and_spares_the_others(
    projects_settings, bow_embedder, monkeypatch, parse_fakes, caplog
):
    """Issue #244: the parse limit ends one upload, well before the job limit ends the job."""
    from polder_agent_filesystem.projects import ingest as ingest_mod

    monkeypatch.setattr(ingest_mod, "parse_upload", parse_fakes.stalling_upload)
    projects_settings.projects.job_timeout_s = 10  # the parse limit becomes 5 s (half of it)
    caplog.set_level(logging.INFO, logger="filesystem.projects.ingest")
    paths = ProjectStore(projects_settings.projects).paths(PID)
    paths.files_dir.mkdir(parents=True)
    hang = "HANG " + KIWI
    paths.file_path(DID, "txt").write_text(hang, encoding="utf-8")
    paths.file_path(DID2, "txt").write_text(BRIDGE, encoding="utf-8")
    with open_project_db(paths.db_path, create=True) as db:
        db.add_document(DID, "txt", len(hang), "0" * 64)
        db.add_document(DID2, "txt", len(BRIDGE), "1" * 64)

    started = time.monotonic()
    ingest_project(projects_settings, PID, embedder=bow_embedder)

    assert time.monotonic() - started < 30
    with open_project_db(paths.db_path, create=False) as db:
        assert sorted(db.list_documents(), key=lambda d: d["id"]) == [
            {"id": DID, "status": "failed", "errorCode": "too_large"},
            {"id": DID2, "status": "ready", "errorCode": None},
        ]
    assert "parsing took longer than 5 s" in caplog.text
    assert "kiwi" not in caplog.text.lower()


def test_a_parse_process_that_cannot_start_fails_the_job_but_charges_no_document(
    projects_settings, bow_embedder, monkeypatch, caplog
):
    """Issue #244: no parse process is a system fault; the documents stay queued, uncounted."""
    from polder_agent_filesystem.processor.isolation import ParseProcessError, ParseProcesses

    def cannot_start(self, task):
        raise ParseProcessError("the parse process could not start (exit code 1)")

    monkeypatch.setattr(ParseProcesses, "run", cannot_start)
    caplog.set_level(logging.INFO, logger="filesystem.projects.ingest")
    paths = ProjectStore(projects_settings.projects).paths(PID)
    paths.files_dir.mkdir(parents=True)
    paths.file_path(DID, "txt").write_text(KIWI, encoding="utf-8")
    paths.file_path(DID2, "txt").write_text(BRIDGE, encoding="utf-8")
    with open_project_db(paths.db_path, create=True) as db:
        db.add_document(DID, "txt", len(KIWI), "0" * 64)
        db.add_document(DID2, "txt", len(BRIDGE), "1" * 64)

    with pytest.raises(ParseProcessError):
        ingest_project(projects_settings, PID, embedder=bow_embedder)

    with open_project_db(paths.db_path, create=False) as db:
        assert sorted(db.list_documents(), key=lambda d: d["id"]) == [
            {"id": DID, "status": "queued", "errorCode": None},
            {"id": DID2, "status": "queued", "errorCode": None},
        ]
        # What the server does after the failed job: nothing to count against a document.
        assert db.record_failed_job(projects_settings.projects.max_attempts) == (0, 0)
    assert "no parse process could start" in caplog.text


def test_stopped_parse_work_fails_the_job_as_a_stop_and_charges_no_document(
    projects_settings, bow_embedder, monkeypatch, caplog
):
    """rc.1 review L1: a stop is logged as a stop, not as a parse process that could not start."""
    from polder_agent_filesystem.processor.isolation import ParseProcesses, ParseStopped

    def stopped(self, task):
        raise ParseStopped("the parse work was stopped")

    monkeypatch.setattr(ParseProcesses, "run", stopped)
    caplog.set_level(logging.INFO, logger="filesystem.projects.ingest")
    paths = ProjectStore(projects_settings.projects).paths(PID)
    paths.files_dir.mkdir(parents=True)
    paths.file_path(DID, "txt").write_text(KIWI, encoding="utf-8")
    with open_project_db(paths.db_path, create=True) as db:
        db.add_document(DID, "txt", len(KIWI), "0" * 64)

    with pytest.raises(ParseStopped):
        ingest_project(projects_settings, PID, embedder=bow_embedder)

    with open_project_db(paths.db_path, create=False) as db:
        assert db.list_documents() == [{"id": DID, "status": "queued", "errorCode": None}]
        assert db.record_failed_job(projects_settings.projects.max_attempts) == (0, 0)
    assert "its parse work was stopped" in caplog.text
    assert "no parse process could start" not in caplog.text
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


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
