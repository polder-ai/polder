"""Tests for POST /v1/search — retrieval only, no LLM.

The Polder gateway runs its own fusion step, so /v1/search must return its hits without ever
touching the synthesizer.
search() is stubbed with hand-made chunks; nothing is read from exports/ or
data/. The TestClient is used without its context manager so
the startup hook (embedding model preload) never runs.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from polder_agent_confluence.config import Settings, StorageConfig
from polder_agent_confluence.server.app import create_app

_BASE = "https://wiki.example.test"


def _chunk(idx: int, score: float) -> dict:
    return {
        "title": f"Page {idx}",
        "space_key": "HANDBOOK",
        "page_id": str(1000 + idx),
        "url": "",
        "score": score,
        "chunk": f"### Page {idx}\n\nContent of page {idx}.",
        "chunk_index": 0,
    }


@pytest.fixture
def client_and_calls(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    calls: list[dict] = []

    def fake_search(query, settings, k=5, space_keys=None):
        calls.append({"query": query, "k": k, "space_keys": space_keys})
        return [_chunk(i, 0.9 - i * 0.1) for i in range(1, k + 1)]

    def no_llm(*args, **kwargs):
        raise AssertionError("/v1/search must never load or call the synthesizer")

    monkeypatch.setattr("polder_agent_confluence.server.app._preload_models", lambda settings: None)
    monkeypatch.setattr("polder_agent_confluence.rag.search.search", fake_search)
    monkeypatch.setattr("polder_agent_confluence.rag.synthesize._get_synthesizer", no_llm)

    settings = Settings()
    settings.storage = StorageConfig(database_path="confluence.db")
    settings.deeplink.base_url = _BASE
    app = create_app(settings, project_root=tmp_path)
    return TestClient(app), calls, settings


def test_returns_the_hits_without_an_answer(client_and_calls) -> None:
    client, _, _ = client_and_calls

    resp = client.post("/v1/search", json={"query": "project dynamo", "top_k": 2})

    assert resp.status_code == 200
    body = resp.json()
    assert "answer" not in body
    hits = body["hits"]
    assert [h["n"] for h in hits] == [1, 2]
    first = hits[0]
    assert first["document"]["title"] == "Page 1"
    assert first["document"]["source_url"] == f"{_BASE}/display/HANDBOOK/Page+1"
    assert first["shard"] == "HANDBOOK"
    assert first["extra"]["page_id"] == "1001"
    assert first["text"] == "### Page 1\n\nContent of page 1."
    assert first["images"] == []


def test_honors_top_k_and_shards(client_and_calls) -> None:
    client, calls, _ = client_and_calls

    client.post("/v1/search", json={"query": "q", "top_k": 3, "shards": ["HANDBOOK"]})

    assert calls == [{"query": "q", "k": 3, "space_keys": ["HANDBOOK"]}]


def test_falls_back_to_research_top_k(client_and_calls) -> None:
    client, calls, settings = client_and_calls

    client.post("/v1/search", json={"query": "q"})

    assert calls[0]["k"] == settings.research.top_k
    assert calls[0]["space_keys"] is None


def test_empty_query_is_rejected(client_and_calls) -> None:
    client, calls, _ = client_and_calls

    resp = client.post("/v1/search", json={"query": "   "})

    assert resp.status_code == 422
    assert calls == []


def test_no_hits_gives_an_empty_list(client_and_calls, monkeypatch) -> None:
    client, _, _ = client_and_calls
    monkeypatch.setattr("polder_agent_confluence.rag.search.search", lambda *a, **kw: [])

    resp = client.post("/v1/search", json={"query": "q"})

    assert resp.status_code == 200
    assert resp.json() == {"hits": []}
