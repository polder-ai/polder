"""The filesystem agent against the agent contract v1 (ADR 0025), offline.

The SDK suite (:func:`polder_sdk.agent_contract.check_agent_contract`) runs against the agent's
FastAPI app with the manifest in ``agents/filesystem/agent.yaml``. Search is replaced by
synthetic shard records in the format ``cli/rebuild_index.py`` writes, the inference server by a
stub, and the media store and database live in ``tmp_path``: no model, no index, no socket.
The remaining tests pin how a filesystem hit becomes a v1 ``SearchHit`` and that the unversioned
routes the gateway still calls answer as before.
"""

from __future__ import annotations

import hashlib
import io
import os
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient

from polder_agent_filesystem.config import EmbeddingsConfig, MediaConfig, Settings
from polder_agent_filesystem.rag.search import SearchOutcome
from polder_agent_filesystem.server import v1
from polder_agent_filesystem.server.app import create_app
from polder_agent_filesystem.storage.database import Database
from polder_sdk.agent_contract import (
    check_agent_contract,
    validate_admin_result,
    validate_search_response,
)
from polder_sdk.mediastore import MediaStore

MANIFEST_FILE = Path(__file__).resolve().parents[1] / "agent.yaml"
ADMIN_KEY = "test-key-not-a-secret"
ABSPATH = "/srv/share/general/manual.docx"
MTIME = 1772443800.0  # 2026-03-02T09:30:00Z
#: What search reports for a question that names a period and a file type.
QUESTION_FILTER = {
    "applied": True,
    "date_from": "2026-01-01",
    "date_to": "2026-12-31",
    "file_types": ["docx"],
}


def _doc_id(doc_key: str) -> str:
    """The opaque document id: ``file:`` and the sha256 of the shard record's ``doc_key``."""
    return "file:" + hashlib.sha256(doc_key.encode("utf-8")).hexdigest()


def _png_bytes(width: int = 32, height: int = 32) -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.frombytes("RGB", (width, height), os.urandom(width * height * 3)).save(buf, format="PNG")
    return buf.getvalue()


def _record(media_id: str, **overrides: Any) -> dict[str, Any]:
    """One hit as rag.search.search returns it: shard record, score, url and path."""
    value: dict[str, Any] = {
        "domain": "GENERAL",
        "root_key": "share",
        "relpath": "general/manual.docx",
        "abspath": ABSPATH,
        "extension": ".docx",
        "mtime": MTIME,
        "modified_at": "2026-03-02",
        "created_at": "2026-03-01",
        "url": "file:///srv/share/general/manual.docx",
        "path": ABSPATH,
        "title": "manual.docx",
        "chunk_index": 2,
        "chunk": "### manual.docx\n\nClick Save to keep the signature.",
        "doc_key": f"file:{ABSPATH}",
        "score": 0.83,
        "images": [
            {
                "media_id": media_id,
                "file_name": "image1.png",
                "mime": "image/png",
                "caption": "",
                "width": 32,
                "height": 32,
            }
        ],
    }
    value.update(overrides)
    return value


class _StubInference:
    """Stands in for the shared inference server; no socket is opened."""

    def __init__(self, *_a: Any, **_kw: Any) -> None:
        pass

    def chat_completion(self, **_kw: Any) -> str:
        return "Click Save [1]."

    def close(self) -> None:
        pass


class _Agent(SimpleNamespace):
    client: TestClient
    media_id: str
    calls: list[tuple[str, int, list[str] | None]]


def _build(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, api_key: str = "") -> Iterator[_Agent]:
    settings = Settings()
    settings.server.api_key = api_key
    settings.media = MediaConfig(dir=str(tmp_path / "media"))
    settings.embeddings = EmbeddingsConfig(index_dir=str(tmp_path / "index"))
    settings.projects.dir = str(tmp_path / "projects")
    settings.projects.ephemeral_dir = str(tmp_path / "ephemeral")
    settings.uploads.dir = str(tmp_path / "uploads")
    db = Database(":memory:")
    db.initialize()
    media_id = MediaStore(Path(settings.media.dir)).put(_png_bytes(), ext="png", mime="image/png")
    calls: list[tuple[str, int, list[str] | None]] = []

    def fake_search(
        query: str, _settings: Settings, k: int = 5, domains: list[str] | None = None
    ) -> SearchOutcome:
        calls.append((query, k, domains))
        hits = [
            _record(media_id.media_id),
            _record(
                media_id.media_id,
                score=0.41,
                chunk_index=0,
                relpath="general/notes.txt",
                abspath="/srv/share/general/notes.txt",
                doc_key="file:/srv/share/general/notes.txt",
                images=[],
            ),
        ]
        if domains:
            hits = [hit for hit in hits if hit["domain"] in domains]
        question_filter = QUESTION_FILTER if "2026" in query else None
        return SearchOutcome(hits[:k], question_filter)

    monkeypatch.setattr("polder_agent_filesystem.rag.search.search_detailed", fake_search)
    monkeypatch.setattr("polder_agent_filesystem.rag.synthesize.InferenceClient", _StubInference)

    async def job(retry_failed: bool = False) -> None:
        return None

    scheduler = SimpleNamespace(
        is_running=False,
        spawn=lambda coro: coro.close(),
        run_pipeline_job=job,
        _rebuild_index_in_subprocess=job,
    )
    app = create_app(settings, db, scheduler)  # type: ignore[arg-type]
    with TestClient(app) as client:
        yield _Agent(client=client, media_id=media_id.media_id, calls=calls)
    db.close()


@pytest.fixture
def agent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[_Agent]:
    yield from _build(tmp_path, monkeypatch)


@pytest.fixture
def manifest() -> dict[str, Any]:
    loaded: dict[str, Any] = yaml.safe_load(MANIFEST_FILE.read_text(encoding="utf-8"))
    return loaded


# --- the shared suite ------------------------------------------------------------------------


def test_the_agent_passes_the_contract_suite(agent: _Agent, manifest: dict[str, Any]) -> None:
    checks = check_agent_contract(
        agent.client, manifest, shard="GENERAL", expect_hits=True, media_id=agent.media_id
    )
    assert checks == [
        "manifest",
        "healthz",
        "search",
        "ask",
        "media",
        "index-status",
        "topics",
        "admin",
    ]


def test_the_suite_passes_with_a_configured_admin_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, manifest: dict[str, Any]
) -> None:
    for built in _build(tmp_path, monkeypatch, api_key=ADMIN_KEY):
        assert "admin" in check_agent_contract(built.client, manifest, admin_key_configured=True)
        for path in ("/v1/admin/run", "/v1/admin/rebuild-index"):
            res = built.client.post(path, headers={"X-API-Key": ADMIN_KEY})
            assert res.status_code == 200
            validate_admin_result(res.json())


def test_the_manifest_declares_the_contract_and_the_package_version(
    manifest: dict[str, Any],
) -> None:
    assert manifest["id"] == v1.AGENT_ID
    assert manifest["contract"] == v1.CONTRACT
    assert manifest["version"] == v1.agent_version()


# --- how a filesystem hit maps to the contract ------------------------------------------------


def test_a_hit_carries_its_document(agent: _Agent) -> None:
    res = agent.client.post("/v1/search", json={"query": "how do I add a signature"})

    assert res.status_code == 200
    [first, second] = res.json()["hits"]
    assert first["n"] == 1
    assert second["n"] == 2
    assert first["text"] == "### manual.docx\n\nClick Save to keep the signature."
    assert first["chunk_index"] == 2
    assert first["shard"] == "GENERAL"
    assert first["document"] == {
        "id": _doc_id(f"file:{ABSPATH}"),
        "title": "manual.docx",
        "source_url": "file:///srv/share/general/manual.docx",
        "path": ABSPATH,
        "author": None,
        # The shard keeps only the creation date: midnight UTC of that date.
        "created_at": "2026-03-01T00:00:00+00:00",
        # The exact mtime, not the date the shard keeps for display.
        "modified_at": datetime.fromtimestamp(MTIME, tz=UTC).isoformat(),
        "access": None,
    }
    assert first["document"]["modified_at"] == "2026-03-02T09:30:00+00:00"
    assert first["images"] == [
        {
            "media_id": agent.media_id,
            "file_name": "image1.png",
            "mime": "image/png",
            "caption": None,
            "width": 32,
            "height": 32,
        }
    ]
    assert first["extra"] == {
        "domain": "GENERAL",
        "root_key": "share",
        "relpath": "general/manual.docx",
        "extension": ".docx",
    }
    assert ABSPATH not in first["document"]["id"]
    assert second["document"]["id"] == _doc_id("file:/srv/share/general/notes.txt")
    assert second["images"] == []


@pytest.mark.parametrize(
    ("shards", "domains"),
    [(None, None), ([], []), (["GENERAL", "HR"], ["GENERAL", "HR"])],
)
def test_shards_reach_search_as_domains(
    agent: _Agent, shards: list[str] | None, domains: list[str] | None
) -> None:
    body: dict[str, Any] = {"query": "q", "top_k": 7}
    if shards is not None:
        body["shards"] = shards
    assert agent.client.post("/v1/search", json=body).status_code == 200
    assert agent.calls[-1] == ("q", 7, domains)


def test_ask_answers_with_hit_shaped_sources(agent: _Agent) -> None:
    res = agent.client.post("/v1/ask", json={"question": "where is Save", "shards": ["GENERAL"]})

    assert res.status_code == 200
    body = res.json()
    assert body["answer"] == "Click Save [1]."
    assert [s["n"] for s in body["sources"]] == [1, 2]
    assert body["sources"][0]["document"]["id"] == _doc_id(f"file:{ABSPATH}")
    assert agent.calls[-1] == ("where is Save", 5, ["GENERAL"])


def test_status_is_the_index_block_of_the_unversioned_route(agent: _Agent) -> None:
    assert agent.client.get("/v1/status").json() == {
        "index": agent.client.get("/status").json()["index"]
    }


@pytest.mark.parametrize(
    ("overrides", "modified_at", "created_at"),
    [
        # A shard without mtime: the date it keeps, as midnight UTC.
        ({"mtime": None}, "2026-03-02T00:00:00+00:00", "2026-03-01T00:00:00+00:00"),
        # Nothing recorded, or nothing usable: null, never a guess.
        ({"mtime": None, "modified_at": "", "created_at": ""}, None, None),
        (
            {"mtime": "garbage", "modified_at": "2026-03-02 09:30"},
            None,
            "2026-03-01T00:00:00+00:00",
        ),
    ],
)
def test_dates_become_rfc3339_or_null(
    overrides: dict[str, Any], modified_at: str | None, created_at: str | None
) -> None:
    document = v1.to_v1_hit(_record("ab" * 32, **overrides), 1)["document"]
    assert document["modified_at"] == modified_at
    assert document["created_at"] == created_at


def test_a_record_without_doc_key_or_abspath_still_has_an_id() -> None:
    record = _record("ab" * 32, doc_key=None, abspath="", url="", path="")
    document = v1.to_v1_hit(record, 1)["document"]
    assert document["id"] == _doc_id("general/manual.docx")
    assert document["source_url"] is None
    assert document["path"] is None


def test_images_the_media_route_cannot_serve_are_left_out() -> None:
    record = _record("ab" * 32)
    record["images"].append({"media_id": "../../outside", "file_name": "x.png"})
    record["images"].append({"media_id": "cd" * 32, "width": 0, "height": True})
    hit = v1.to_v1_hit(record, 1)
    assert [i["media_id"] for i in hit["images"]] == ["ab" * 32, "cd" * 32]
    assert hit["images"][1]["width"] is None
    assert hit["images"][1]["height"] is None
    validate_search_response({"hits": [hit]})


# --- the unversioned routes stay as they were ------------------------------------------------


def test_healthz_keeps_its_keys_and_adds_the_contract(agent: _Agent) -> None:
    body = agent.client.get("/healthz").json()
    assert {"status", "shards", "schedule_enabled"} <= set(body)
    assert body["agent"] == "filesystem"
    assert body["contract"] == "1.0"


def test_the_unversioned_search_and_ask_keep_their_shapes(agent: _Agent) -> None:
    hits = agent.client.post("/search", json={"query": "q", "domains": ["GENERAL"]}).json()["hits"]
    assert hits[0]["chunk"].startswith("### manual.docx")
    assert hits[0]["modified_at"] == "2026-03-02"
    assert "document" not in hits[0]
    assert agent.calls[-1] == ("q", 5, ["GENERAL"])

    sources = agent.client.post("/ask", json={"question": "q"}).json()["sources"]
    assert sources[0]["snippet"].startswith("### manual.docx")
    assert "document" not in sources[0]


@pytest.mark.parametrize("route", ["/v1/search", "/v1/ask"])
@pytest.mark.parametrize("shards", [["x" * 129], [""], ["x"] * 101])
def test_shard_bounds_are_enforced(agent: _Agent, route: str, shards: list[str]) -> None:
    key = "query" if route == "/v1/search" else "question"
    assert agent.client.post(route, json={key: "q", "shards": shards}).status_code == 422


# --- question filters (#437) -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("route", "body"),
    [
        ("/v1/search", {"query": "Word files from 2026"}),
        ("/v1/ask", {"question": "Word files from 2026"}),
        ("/search", {"query": "Word files from 2026"}),
        ("/ask", {"question": "Word files from 2026"}),
    ],
)
def test_a_recognized_question_filter_is_reported(
    agent: _Agent, route: str, body: dict[str, Any]
) -> None:
    res = agent.client.post(route, json=body)
    assert res.status_code == 200
    assert res.json()["question_filter"] == QUESTION_FILTER
    if route == "/v1/search":
        validate_search_response(res.json())


@pytest.mark.parametrize("route", ["/v1/search", "/v1/ask", "/search", "/ask"])
def test_no_question_filter_key_without_a_filter(agent: _Agent, route: str) -> None:
    key = "query" if "search" in route else "question"
    res = agent.client.post(route, json={key: "where is Save"})
    assert res.status_code == 200
    assert "question_filter" not in res.json()
