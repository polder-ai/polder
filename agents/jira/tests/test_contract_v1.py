"""The Jira agent against the agent contract v1 (ADR 0025), offline.

The SDK suite (:func:`polder_sdk.agent_contract.check_agent_contract`) runs against the agent's
FastAPI app with the manifest in ``agents/jira/agent.yaml``. Search is replaced by synthetic shard
records in the format ``cli/rebuild_index.py`` writes, the synthesizer by a stub, and the media
store lives in ``tmp_path``: no model, no index, no socket. The remaining tests pin how a Jira hit
becomes a v1 ``SearchHit`` and that the unversioned routes the gateway still calls answer as
before.
"""

from __future__ import annotations

import hashlib
import io
import random
from collections.abc import Iterator, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient

from polder_agent_jira.config import (
    EmbeddingsConfig,
    MediaConfig,
    ResearchConfig,
    Settings,
    StorageConfig,
)
from polder_agent_jira.server import v1
from polder_agent_jira.server.app import create_app
from polder_sdk.agent_contract import check_agent_contract, validate_search_response
from polder_sdk.mediastore import MediaStore

MANIFEST_FILE = Path(__file__).resolve().parents[1] / "agent.yaml"
BROWSE = "https://issues.example.test/browse"
ATTACHMENTS = "https://issues.example.test/secure/attachment"


def _doc_id(issue_key: str) -> str:
    """The opaque document id: ``jira:`` and the sha256 of the record's ``doc_key``."""
    return "jira:" + hashlib.sha256(f"issue:{issue_key}".encode()).hexdigest()


def _png() -> bytes:
    from PIL import Image

    raw = random.Random(7).randbytes(32 * 32 * 3)
    buf = io.BytesIO()
    Image.frombytes("RGB", (32, 32), raw).save(buf, format="PNG")
    return buf.getvalue()


def _record(media_id: str, **overrides: Any) -> dict[str, Any]:
    """One hit as rag.search.search returns it: the shard record and its score."""
    value: dict[str, Any] = {
        "project_key": "OPS",
        "issue_key": "OPS-12",
        "status": "Resolved",
        "updated": "2026-01-02 11:00:00.0",
        "summary": "Printer queue stalls",
        "chunk_index": 1,
        "chunk": "### [OPS-12] Printer queue stalls\n\nRestart the spooler service.",
        "doc_key": "issue:OPS-12",
        "score": 0.83,
        "images": [
            {
                "media_id": media_id,
                "file_name": "queue.png",
                "mime": "image/png",
                "caption": "",
                "width": 32,
                "height": 32,
                "attachment_id": "10001",
            }
        ],
    }
    value.update(overrides)
    return value


class _StubSynthesizer:
    """Stands in for every synthesis backend; no model is loaded and no socket opened."""

    def generate(self, prompt: str, max_new_tokens: int, stop: Sequence[str] = ()) -> str:
        return "Restart the spooler [1]."


class _Agent(SimpleNamespace):
    client: TestClient
    media_id: str
    calls: list[tuple[str, int, list[str] | None]]


def _build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **settings_overrides: Any
) -> Iterator[_Agent]:
    settings = Settings(
        storage=StorageConfig(database_path=":memory:"),
        media=MediaConfig(dir=str(tmp_path / "media")),
        embeddings=EmbeddingsConfig(index_dir=str(tmp_path / "index")),
        **settings_overrides,
    )
    media_id = MediaStore(tmp_path / "media").put(_png(), ext="png", mime="image/png").media_id
    calls: list[tuple[str, int, list[str] | None]] = []

    def fake_search(
        query: str, settings: Settings, k: int = 5, project_keys: list[str] | None = None
    ) -> list[dict[str, Any]]:
        calls.append((query, k, project_keys))
        hits = [
            _record(media_id),
            _record(
                media_id,
                project_key="HR",
                issue_key="HR-3",
                doc_key="issue:HR-3",
                summary="Leave request form",
                chunk="### [HR-3] Leave request form\n\nUse the portal.",
                chunk_index=0,
                score=0.41,
                images=[],
            ),
        ]
        # null routes by keyword (every project here), [] is every project, a list restricts.
        if project_keys:
            hits = [hit for hit in hits if hit["project_key"] in project_keys]
        return hits[:k]

    monkeypatch.setattr("polder_agent_jira.rag.search.search", fake_search)
    monkeypatch.setattr(
        "polder_agent_jira.rag.synthesize._select_backend",
        lambda *_a, **_kw: _StubSynthesizer(),
    )
    with TestClient(create_app(settings, project_root=tmp_path)) as client:
        yield _Agent(client=client, media_id=media_id, calls=calls)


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
        agent.client, manifest, shard="OPS", expect_hits=True, media_id=agent.media_id
    )
    assert checks == ["manifest", "healthz", "search", "ask", "media", "topics"]


def test_the_manifest_declares_the_contract_and_the_package_version(
    manifest: dict[str, Any],
) -> None:
    assert manifest["id"] == v1.AGENT_ID
    assert manifest["contract"] == v1.CONTRACT
    assert manifest["version"] == v1.agent_version()
    assert manifest["default_enabled"] is True
    # No status or operator routes: the manifest must not promise them.
    assert "index-status" not in manifest["capabilities"]
    assert "admin" not in manifest["capabilities"]


# --- how a Jira hit maps to the contract ------------------------------------------------------


def test_a_hit_carries_its_document(agent: _Agent) -> None:
    res = agent.client.post("/v1/search", json={"query": "printer queue"})

    assert res.status_code == 200
    [first, second] = res.json()["hits"]
    assert (first["n"], second["n"]) == (1, 2)
    assert first["score"] == pytest.approx(0.83)
    assert first["text"].startswith("### [OPS-12] Printer queue stalls")
    assert first["chunk_index"] == 1
    assert first["shard"] == "OPS"
    assert first["document"] == {
        "id": _doc_id("OPS-12"),
        "title": "OPS-12: Printer queue stalls",
        "source_url": f"{BROWSE}/OPS-12",
        "path": "OPS-12",
        # The shard records no reporter and no creation time.
        "author": None,
        "created_at": None,
        # The backup's own form has no offset: unknown, so null rather than a guess.
        "modified_at": None,
        "access": None,
    }
    assert first["images"] == [
        {
            "media_id": agent.media_id,
            "file_name": "queue.png",
            "mime": "image/png",
            "caption": None,
            "source_url": f"{ATTACHMENTS}/10001/queue.png",
            "width": 32,
            "height": 32,
        }
    ]
    assert first["extra"] == {
        "issue_key": "OPS-12",
        "project_key": "OPS",
        "status": "Resolved",
        "updated": "2026-01-02 11:00:00.0",
    }
    assert second["shard"] == "HR"
    assert second["document"]["id"] == _doc_id("HR-3")
    assert second["images"] == []


@pytest.mark.parametrize(
    ("shards", "project_keys"),
    [(None, None), ([], []), (["OPS", "HR"], ["OPS", "HR"])],
)
def test_shards_reach_search_as_project_keys(
    agent: _Agent, shards: list[str] | None, project_keys: list[str] | None
) -> None:
    body: dict[str, Any] = {"query": "q", "top_k": 7}
    if shards is not None:
        body["shards"] = shards
    assert agent.client.post("/v1/search", json=body).status_code == 200
    assert agent.calls[-1] == ("q", 7, project_keys)


def test_a_shard_filter_restricts_the_hits(agent: _Agent) -> None:
    hits = agent.client.post("/v1/search", json={"query": "q", "shards": ["HR"]}).json()["hits"]
    assert [hit["extra"]["issue_key"] for hit in hits] == ["HR-3"]
    assert hits[0]["n"] == 1


def test_without_top_k_the_configured_default_applies(agent: _Agent) -> None:
    agent.client.post("/v1/search", json={"query": "q"})
    assert agent.calls[-1] == ("q", ResearchConfig().top_k, None)


def test_a_configured_default_above_the_contract_bound_is_capped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for built in _build(tmp_path, monkeypatch, research=ResearchConfig(top_k=30)):
        built.client.post("/v1/ask", json={"question": "q"})
        assert built.calls[-1] == ("q", v1.ASK_TOP_K_MAX, None)
        built.client.post("/v1/search", json={"query": "q"})
        assert built.calls[-1] == ("q", 30, None)


def test_ask_answers_with_hit_shaped_sources(agent: _Agent) -> None:
    res = agent.client.post("/v1/ask", json={"question": "printer", "shards": ["OPS"]})

    assert res.status_code == 200
    body = res.json()
    assert body["answer"] == "Restart the spooler [1]."
    [source] = body["sources"]
    assert source["n"] == 1
    assert source["document"]["id"] == _doc_id("OPS-12")
    assert source["images"][0]["source_url"] == f"{ATTACHMENTS}/10001/queue.png"
    assert agent.calls[-1] == ("printer", ResearchConfig().top_k, ["OPS"])


def test_ask_without_synthesis_cites_no_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for built in _build(tmp_path, monkeypatch, research=ResearchConfig(enabled=False)):
        body = built.client.post("/v1/ask", json={"question": "q"}).json()
        assert body["answer"]
        assert body["sources"] == []


class _FailingSynthesizer:
    def generate(self, prompt: str, max_new_tokens: int, stop: Sequence[str] = ()) -> str:
        raise RuntimeError("backend said: secret-prompt-text")


class _EmptySynthesizer:
    """What the inference-server backend returns after it logged a failed call."""

    def generate(self, prompt: str, max_new_tokens: int, stop: Sequence[str] = ()) -> str:
        return ""


@pytest.mark.parametrize("backend", [_FailingSynthesizer, _EmptySynthesizer])
def test_ask_answers_503_when_generation_fails(
    agent: _Agent, monkeypatch: pytest.MonkeyPatch, backend: type
) -> None:
    monkeypatch.setattr(
        "polder_agent_jira.rag.synthesize._select_backend", lambda *_a, **_kw: backend()
    )

    res = agent.client.post("/v1/ask", json={"question": "printer"})

    assert res.status_code == 503
    assert res.json() == {"detail": "inference backend unavailable"}
    assert "secret-prompt-text" not in res.text


@pytest.mark.parametrize("shards", [["x" * 129], [""], ["OPS"] * 101])
@pytest.mark.parametrize("route", ["/v1/search", "/v1/ask"])
def test_shard_bounds_are_enforced(agent: _Agent, route: str, shards: list[str]) -> None:
    key = "query" if route == "/v1/search" else "question"
    assert agent.client.post(route, json={key: "q", "shards": shards}).status_code == 422


def test_shards_at_the_bounds_are_accepted(agent: _Agent) -> None:
    shards = ["x" * 128] * 100
    assert agent.client.post("/v1/search", json={"query": "q", "shards": shards}).status_code == 200


def test_unknown_and_malformed_media_ids_answer_alike(agent: _Agent) -> None:
    unknown = agent.client.get("/v1/media/" + "0" * 64)
    malformed = agent.client.get("/v1/media/" + "0" * 64 + "%0A")
    assert unknown.status_code == malformed.status_code == 404
    assert unknown.json() == malformed.json() == {"detail": "media not found"}
    # The unversioned route is the same handler.
    assert agent.client.get("/media/not-a-media-id").json() == unknown.json()


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        # The REST form carries an offset and parses.
        ("2026-01-02T11:00:00.000+0100", "2026-01-02T11:00:00+01:00"),
        ("2026-01-02T11:00:00Z", "2026-01-02T11:00:00+00:00"),
        # The backup form, a bare date, garbage, an offset RFC 3339 cannot write: null.
        ("2026-01-02 11:00:00.0", None),
        ("2026-01-02", None),
        ("garbage", None),
        ("2026-01-02T11:00:00+01:00:30", None),
        ("", None),
        (None, None),
        (1767351600, None),
    ],
)
def test_dates_become_rfc3339_or_null(value: object, expected: str | None) -> None:
    hit = v1.to_v1_hit(_record("ab" * 32, updated=value, created=value), 1)
    assert hit["document"]["modified_at"] == expected
    assert hit["document"]["created_at"] == expected
    validate_search_response({"hits": [hit]})


def test_a_reporter_becomes_the_author() -> None:
    document = v1.to_v1_hit(_record("ab" * 32, reporter="jdoe"), 1)["document"]
    assert document["author"] == "jdoe"


def test_a_record_without_doc_key_still_has_a_stable_id() -> None:
    record = _record("ab" * 32, doc_key=None)
    assert v1.to_v1_hit(record, 1)["document"]["id"] == _doc_id("OPS-12")


def test_a_record_without_project_key_takes_the_issue_key_prefix() -> None:
    record = _record("ab" * 32, project_key="")
    assert v1.to_v1_hit(record, 1)["shard"] == "OPS"


def test_a_record_without_issue_key_has_no_link() -> None:
    record = _record("ab" * 32, issue_key=None, doc_key=None, project_key="OPS")
    hit = v1.to_v1_hit(record, 1, BROWSE)
    assert hit["document"]["title"] == "Printer queue stalls"
    assert hit["document"]["source_url"] is None
    assert hit["document"]["path"] is None
    assert hit["document"]["id"].startswith("jira:")
    validate_search_response({"hits": [hit]})


def test_images_the_media_route_cannot_serve_are_left_out() -> None:
    record = _record("ab" * 32)
    record["images"].append({"media_id": "../../outside", "file_name": "x.png"})
    record["images"].append({"media_id": "ab" * 32 + "\n"})
    record["images"].append({"media_id": "cd" * 32, "width": 0, "height": True})
    hit = v1.to_v1_hit(record, 1)
    assert [i["media_id"] for i in hit["images"]] == ["ab" * 32, "cd" * 32]
    assert hit["images"][1]["width"] is None
    assert hit["images"][1]["height"] is None
    assert "attachment_id" not in hit["images"][0]
    validate_search_response({"hits": [hit]})


# --- the unversioned routes stay as they were ------------------------------------------------


def test_healthz_keeps_its_keys_and_adds_the_contract(agent: _Agent) -> None:
    body = agent.client.get("/healthz").json()
    assert {"status", "shards", "deeplink_base"} <= set(body)
    assert body["agent"] == "jira"
    assert body["contract"] == "1.0"


def test_the_unversioned_search_and_ask_keep_their_shapes(agent: _Agent) -> None:
    body = agent.client.post("/search", json={"query": "q", "project_keys": ["OPS"]}).json()
    assert set(body) == {"hits", "deeplink_base"}
    assert body["deeplink_base"] == BROWSE
    [hit] = body["hits"]
    assert hit["issue_key"] == "OPS-12"
    assert hit["chunk"].startswith("### [OPS-12]")
    assert hit["updated"] == "2026-01-02 11:00:00.0"
    assert hit["images"][0]["source_url"] == f"{ATTACHMENTS}/10001/queue.png"
    assert "document" not in hit
    assert agent.calls[-1] == ("q", ResearchConfig().top_k, ["OPS"])

    body = agent.client.post("/ask", json={"question": "q"}).json()
    assert set(body) == {"answer", "sources"}
    first = body["sources"][0]
    assert first["issue_key"] == "OPS-12"
    assert first["url"] == f"{BROWSE}/OPS-12"
    assert "document" not in first
