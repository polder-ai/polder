"""The Confluence agent against the agent contract v1 (ADR 0025), offline.

The SDK suite (:func:`polder_sdk.agent_contract.check_agent_contract`) runs against the agent's
FastAPI app with the manifest in ``agents/confluence/agent.yaml``. Search is replaced by synthetic
chunk records in the format ``cli/rebuild_index.py`` writes, the synthesizer by a stub, and the
media store lives in ``tmp_path``: no model, no index, no socket. The remaining tests pin how a
Confluence hit becomes a v1 ``SearchHit`` and that the unversioned routes the gateway and the
built-in page still call answer as before.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import random
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient
from pydantic import ValidationError

from polder_agent_confluence.config import MediaConfig, Settings, StorageConfig
from polder_agent_confluence.rag import search as search_mod
from polder_agent_confluence.server import v1
from polder_agent_confluence.server.app import _to_thread_held, create_app
from polder_sdk.agent_contract import check_agent_contract, validate_search_response
from polder_sdk.mediastore import MediaStore

MANIFEST_FILE = Path(__file__).resolve().parents[1] / "agent.yaml"
BASE = "https://wiki.example.test"
ANSWER = "Request leave in the form [1]."


def _doc_id(doc_key: str) -> str:
    """The opaque document id: ``confluence:`` and the sha256 of the record's ``doc_key``."""
    return "confluence:" + hashlib.sha256(doc_key.encode("utf-8")).hexdigest()


def _png_bytes(width: int = 32, height: int = 32) -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.frombytes("RGB", (width, height), random.Random(7).randbytes(width * height * 3)).save(
        buf, format="PNG"
    )
    return buf.getvalue()


def _page(media_id: str, **overrides: Any) -> dict[str, Any]:
    """One hit as rag.search.search returns it: a shard record with its score."""
    value: dict[str, Any] = {
        "space_key": "HANDBOOK",
        "page_id": "1001",
        "url": "",
        "last_modified": "2026-03-02T09:30:00.000Z",
        "source": "zip",
        "title": "Leave policy",
        "chunk_index": 1,
        "chunk": "### Leave policy\n\nRequest leave in the form.",
        "doc_key": "page:HANDBOOK:1001",
        "context": {"labels": ["leave"], "ancestors": ["People", "Policies"]},
        "score": 0.83,
        "images": [
            {
                "media_id": media_id,
                "file_name": "form.png",
                "mime": "image/png",
                "caption": "",
                "width": 32,
                "height": 32,
                "attachment_id": "5001",
            }
        ],
    }
    value.update(overrides)
    return value


def _hits(media_id: str) -> list[dict[str, Any]]:
    """Three hits, best first: a page, a page in another space, and a document attachment."""
    return [
        _page(media_id),
        _page(
            media_id,
            space_key="IT",
            page_id="2002",
            title="VPN",
            doc_key="page:IT:2002",
            context={},
            last_modified="",
            chunk="### VPN\n\nConnect before you sign in.",
            chunk_index=0,
            score=0.61,
            images=[],
        ),
        _page(
            media_id,
            source="attachment",
            file_name="leave-form.pdf",
            title="leave-form.pdf",
            doc_key="attachment:HANDBOOK:1001:leave-form.pdf",
            context={},
            last_modified="",
            chunk="### leave-form.pdf\n\nName, dates, signature.",
            chunk_index=0,
            score=0.40,
            images=[],
        ),
    ]


class _StubSynthesizer:
    """Stands in for every synthesis backend; no model is loaded and no socket is opened."""

    def generate(self, prompt: str, max_new_tokens: int, cancel_criteria: Any = None) -> str:
        return ANSWER


class _Agent(SimpleNamespace):
    client: TestClient
    media_id: str
    settings: Settings
    calls: list[tuple[str, int, list[str] | None]]


@pytest.fixture
def agent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[_Agent]:
    settings = Settings()
    settings.media = MediaConfig(dir="media")
    settings.storage = StorageConfig(database_path="confluence.db")
    settings.embeddings.index_dir = str(tmp_path / "index")
    settings.deeplink.base_url = BASE
    media_id = MediaStore(tmp_path / "media").put(_png_bytes(), ext="png").media_id
    calls: list[tuple[str, int, list[str] | None]] = []

    def fake_search(
        query: str, _settings: Settings, k: int = 5, space_keys: list[str] | None = None
    ) -> list[dict[str, Any]]:
        calls.append((query, k, space_keys))
        hits = _hits(media_id)
        if space_keys:  # None routes by keyword (here: every space), [] searches every space
            hits = [hit for hit in hits if hit["space_key"] in space_keys]
        return hits[:k]

    monkeypatch.setattr("polder_agent_confluence.server.app._preload_models", lambda s: None)
    monkeypatch.setattr("polder_agent_confluence.rag.search.search", fake_search)
    monkeypatch.setattr(
        "polder_agent_confluence.rag.synthesize._get_synthesizer",
        lambda *_a, **_kw: _StubSynthesizer(),
    )
    with TestClient(create_app(settings, project_root=tmp_path)) as client:
        yield _Agent(client=client, media_id=media_id, settings=settings, calls=calls)


@pytest.fixture
def manifest() -> dict[str, Any]:
    loaded: dict[str, Any] = yaml.safe_load(MANIFEST_FILE.read_text(encoding="utf-8"))
    return loaded


# --- the shared suite ------------------------------------------------------------------------


def test_the_agent_passes_the_contract_suite(agent: _Agent, manifest: dict[str, Any]) -> None:
    checks = check_agent_contract(
        agent.client, manifest, shard="HANDBOOK", expect_hits=True, media_id=agent.media_id
    )
    assert checks == ["manifest", "healthz", "search", "ask", "media", "topics"]


def test_the_manifest_declares_the_contract_and_the_package_version(
    manifest: dict[str, Any],
) -> None:
    assert manifest["id"] == v1.AGENT_ID
    assert manifest["contract"] == v1.CONTRACT
    assert manifest["version"] == v1.agent_version()
    assert manifest["health"] == "/healthz"
    assert manifest["default_enabled"] is True


# --- how a Confluence hit maps to the contract ------------------------------------------------


def test_a_hit_carries_its_document(agent: _Agent) -> None:
    res = agent.client.post("/v1/search", json={"query": "how do I request leave"})

    assert res.status_code == 200
    [page, other, attachment] = res.json()["hits"]
    assert [page["n"], other["n"], attachment["n"]] == [1, 2, 3]
    assert page["score"] == 0.83
    assert page["text"] == "### Leave policy\n\nRequest leave in the form."
    assert page["chunk_index"] == 1
    assert page["shard"] == "HANDBOOK"
    assert page["document"] == {
        "id": _doc_id("page:HANDBOOK:1001"),
        "title": "Leave policy",
        "source_url": f"{BASE}/display/HANDBOOK/Leave+policy",
        "path": "HANDBOOK / People / Policies / Leave policy",
        "author": None,
        "created_at": None,
        "modified_at": "2026-03-02T09:30:00+00:00",
        "access": None,
    }
    assert page["images"] == [
        {
            "media_id": agent.media_id,
            "file_name": "form.png",
            "mime": "image/png",
            "caption": None,
            "source_url": f"{BASE}/display/HANDBOOK/Leave+policy?preview=/1001/5001/form.png",
            "width": 32,
            "height": 32,
        }
    ]
    assert page["extra"] == {"space_key": "HANDBOOK", "page_id": "1001", "source": "zip"}

    assert other["shard"] == "IT"
    assert other["document"]["path"] == "IT / VPN"
    assert other["document"]["modified_at"] is None
    assert attachment["document"]["id"] == _doc_id("attachment:HANDBOOK:1001:leave-form.pdf")
    assert attachment["document"]["source_url"] == f"{BASE}/pages/viewpage.action?pageId=1001"
    assert attachment["extra"] == {
        "space_key": "HANDBOOK",
        "page_id": "1001",
        "source": "attachment",
        "file_name": "leave-form.pdf",
    }


@pytest.mark.parametrize(
    ("shards", "space_keys"),
    [(None, None), ([], []), (["HANDBOOK", "IT"], ["HANDBOOK", "IT"])],
)
def test_shards_reach_search_as_space_keys(
    agent: _Agent, shards: list[str] | None, space_keys: list[str] | None
) -> None:
    body: dict[str, Any] = {"query": "q", "top_k": 7}
    if shards is not None:
        body["shards"] = shards
    assert agent.client.post("/v1/search", json=body).status_code == 200
    assert agent.calls[-1] == ("q", 7, space_keys)


def test_without_top_k_search_takes_the_configured_default(agent: _Agent) -> None:
    agent.client.post("/v1/search", json={"query": "q"})
    agent.client.post("/v1/ask", json={"question": "q"})
    default = agent.settings.research.top_k
    assert [call[1] for call in agent.calls] == [default, default]


def test_the_default_top_k_stays_within_the_contract_bounds() -> None:
    assert v1.resolve_top_k(None, 80, v1.ASK_TOP_K_MAX) == 20
    assert v1.resolve_top_k(None, 0, v1.SEARCH_TOP_K_MAX) == 1
    assert v1.resolve_top_k(3, 80, v1.ASK_TOP_K_MAX) == 3


def test_ask_answers_in_the_request_with_hit_shaped_sources(agent: _Agent) -> None:
    res = agent.client.post("/v1/ask", json={"question": "leave", "shards": ["HANDBOOK"]})

    assert res.status_code == 200
    body = res.json()
    assert set(body) == {"answer", "sources"}
    assert body["answer"] == ANSWER
    assert [s["n"] for s in body["sources"]] == [1, 2]
    assert [s["shard"] for s in body["sources"]] == ["HANDBOOK", "HANDBOOK"]
    assert body["sources"][0]["document"]["id"] == _doc_id("page:HANDBOOK:1001")
    assert agent.calls[-1] == ("leave", agent.settings.research.top_k, ["HANDBOOK"])


def test_ask_without_hits_answers_without_sources(agent: _Agent) -> None:
    res = agent.client.post("/v1/ask", json={"question": "q", "shards": ["NOWHERE"]})
    assert res.status_code == 200
    body = res.json()
    assert body["sources"] == []
    assert body["answer"]  # the catalog's no-sources answer, not an empty string


SECRET_ERROR = "backend exploded at http://192.0.2.10:9999 with the prompt text"


class _FailingSynthesizer:
    def generate(self, prompt: str, max_new_tokens: int, cancel_criteria: Any = None) -> str:
        raise RuntimeError(SECRET_ERROR)


def test_ask_does_not_return_the_text_of_a_failed_generation(
    agent: _Agent, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "polder_agent_confluence.rag.synthesize._get_synthesizer",
        lambda *_a, **_kw: _FailingSynthesizer(),
    )
    res = agent.client.post("/v1/ask", json={"question": "leave"})

    assert res.status_code == 503
    assert res.json() == {"detail": "inference backend unavailable"}
    assert SECRET_ERROR not in res.text


def test_ask_answers_503_when_the_ask_path_raises(
    agent: _Agent, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_a: Any, **_kw: Any) -> list[dict[str, Any]]:
        raise RuntimeError(SECRET_ERROR)

    monkeypatch.setattr("polder_agent_confluence.rag.search.search", broken)
    res = agent.client.post("/v1/ask", json={"question": "leave"})

    assert res.status_code == 503
    assert res.json() == {"detail": "inference backend unavailable"}
    assert SECRET_ERROR not in res.text


def test_a_cancelled_caller_keeps_waiting_for_its_worker_thread() -> None:
    """The LLM lock is held across the thread: a cancelled await must not release it early."""
    started = threading.Event()
    release = threading.Event()

    def work() -> str:
        started.set()
        release.wait(10)
        return "done"

    async def scenario() -> None:
        task = asyncio.create_task(_to_thread_held(work))
        await asyncio.to_thread(started.wait, 10)
        task.cancel()
        await asyncio.sleep(0.05)
        assert not task.done()  # still waiting for the thread
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())


def test_a_thread_error_reaches_the_caller() -> None:
    def boom() -> None:
        raise ValueError("x")

    with pytest.raises(ValueError, match="x"):
        asyncio.run(_to_thread_held(boom))


def test_shard_bounds() -> None:
    assert v1.AskRequestV1(question="q", shards=["a" * 128] * 100).shards
    for shards in (["a" * 129], ["a"] * 101, [""]):
        with pytest.raises(ValidationError):
            v1.AskRequestV1(question="q", shards=shards)
        with pytest.raises(ValidationError):
            v1.SearchRequestV1(query="q", shards=shards)


def test_a_non_finite_score_is_zero() -> None:
    for score in (float("nan"), float("inf"), -float("inf"), None, "x"):
        hit = v1.to_v1_hit({"chunk": "t", "score": score}, {}, 1)
        assert hit["score"] == 0.0
    assert v1.to_v1_hit({"chunk": "t", "score": 0.25}, {}, 1)["score"] == 0.25


@pytest.mark.parametrize(
    ("last_modified", "modified_at"),
    [
        ("2026-03-02T09:30:00Z", "2026-03-02T09:30:00+00:00"),
        ("2026-03-02T10:30:00.250+01:00", "2026-03-02T10:30:00.250000+01:00"),
        # No offset, no time, or not a date at all: null, never a guess, never an error.
        ("2026-03-02T09:30:00", None),
        ("2026-03-02", None),
        ("last Tuesday", None),
        ("", None),
        (None, None),
        (1772443800, None),
        # An offset with seconds: Python parses it, RFC 3339 cannot write it.
        ("2026-03-02T09:30:00+01:00:30", None),
    ],
)
def test_dates_become_rfc3339_or_null(last_modified: object, modified_at: str | None) -> None:
    record = _page("ab" * 32, last_modified=last_modified)
    hit = v1.to_v1_hit(record, {"url": "", "images": []}, 1)
    assert hit["document"]["modified_at"] == modified_at
    validate_search_response({"hits": [hit]})


def test_a_record_without_doc_key_is_keyed_by_space_and_page() -> None:
    record = _page("ab" * 32, doc_key=None, context=None)
    document = v1.to_v1_hit(record, {"url": "", "images": []}, 1)["document"]
    assert document["id"] == _doc_id("page:HANDBOOK:1001")
    assert document["source_url"] is None
    assert document["path"] == "HANDBOOK / Leave policy"


def test_a_record_with_no_key_at_all_still_has_an_id() -> None:
    record = _page("ab" * 32, doc_key=None, page_id="", space_key="", title="")
    document = v1.to_v1_hit(record, {"url": "", "images": []}, 1)["document"]
    assert document["id"] == _doc_id("unknown")
    assert document["path"] is None


def test_images_the_media_route_cannot_serve_are_left_out() -> None:
    source = {
        "url": "",
        "images": [
            {"media_id": "ab" * 32, "file_name": "a.png"},
            {"media_id": "../../outside", "file_name": "x.png"},
            {"media_id": "AB" * 32},
            {"media_id": "ab" * 32 + "\n"},
            {"media_id": "cd" * 32, "width": 0, "height": True},
        ],
    }
    hit = v1.to_v1_hit(_page("ab" * 32), source, 1)
    assert [i["media_id"] for i in hit["images"]] == ["ab" * 32, "cd" * 32]
    assert hit["images"][1]["width"] is None
    assert hit["images"][1]["height"] is None
    validate_search_response({"hits": [hit]})


def test_images_come_from_the_filtered_sources_not_the_raw_record(
    agent: _Agent, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The boilerplate filter of /search applies to /v1/search too."""
    monkeypatch.setattr(
        "polder_agent_confluence.rag.synthesize.boilerplate_media_ids",
        lambda *_a, **_kw: {agent.media_id},
    )
    hits = agent.client.post("/v1/search", json={"query": "q"}).json()["hits"]
    assert hits[0]["images"] == []


def test_boosted_hits_come_best_first_by_the_score_they_carry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The real search re-sorts after the context bonus; v1 keeps that order and that score."""
    plain = _page("ab" * 32, context={}, score=0.50, page_id="1", doc_key="page:HANDBOOK:1")
    labeled = _page("ab" * 32, context={"labels": ["vacation"]}, score=0.49, page_id="2")
    shard = SimpleNamespace(
        total_vectors=2, search_with_embedded_query=lambda _q, k: [plain, labeled][:k]
    )
    monkeypatch.setattr(search_mod, "discover_shards", lambda _config: ["HANDBOOK"])
    monkeypatch.setattr(search_mod, "_get_shard", lambda _config, _space: shard)
    monkeypatch.setattr(
        search_mod, "get_query_embedder", lambda _config: SimpleNamespace(embed=lambda q: q)
    )

    chunks = search_mod.search("vacation rules", Settings(), k=2, space_keys=[])
    sources = [{"url": "", "images": []} for _ in chunks]
    hits = v1.to_v1_hits(chunks, sources)

    assert [hit["extra"]["page_id"] for hit in hits] == ["2", "1"]
    assert hits[0]["score"] > hits[1]["score"]
    validate_search_response({"hits": hits})


def test_hits_and_sources_must_pair_up() -> None:
    with pytest.raises(ValueError, match="every chunk needs"):
        v1.to_v1_hits([_page("ab" * 32)], [])


# --- GET /healthz is new; the unversioned routes stay as they were ----------------------------


def test_healthz_reports_the_agent_and_its_spaces(agent: _Agent) -> None:
    index_dir = Path(agent.settings.embeddings.index_dir)
    index_dir.mkdir()
    (index_dir / "confluence_HANDBOOK.faiss").write_bytes(b"")  # a name, not an index

    body = agent.client.get("/healthz").json()

    assert body == {
        "status": "ok",
        "agent": "confluence",
        "version": v1.agent_version(),
        "contract": "1.0",
        "shards": ["HANDBOOK"],
    }


def test_the_unversioned_search_keeps_its_shape(agent: _Agent) -> None:
    body = agent.client.post(
        "/search", json={"query": "q", "top_k": 2, "space_keys": ["HANDBOOK"]}
    ).json()
    assert set(body) == {"sources"}
    first = body["sources"][0]
    assert first["idx"] == 1
    assert first["snippet"] == "Request leave in the form."
    assert first["url"] == f"{BASE}/display/HANDBOOK/Leave+policy"
    assert "document" not in first
    assert agent.calls[-1] == ("q", 2, ["HANDBOOK"])
    assert agent.client.post("/search", json={"query": "  "}).status_code == 400


def test_the_unversioned_ask_still_queues_a_job(agent: _Agent) -> None:
    queued = agent.client.post("/ask", json={"question": "leave"}).json()
    assert queued["queued"] is True
    deadline = time.monotonic() + 10
    while (job := agent.client.get(f"/job/{queued['job_id']}").json())["status"] != "done":
        assert job["status"] in ("queued", "running"), job.get("error")
        assert time.monotonic() < deadline, "the job did not finish"
        time.sleep(0.02)
    assert job["answer"] == ANSWER
    assert job["sources"][0]["idx"] == 1
    assert "document" not in job["sources"][0]
    # The queue searches every routed space with research.top_k, as before.
    assert agent.calls[-1] == ("leave", agent.settings.research.top_k, None)


def test_the_unversioned_status_keeps_its_shape(agent: _Agent) -> None:
    assert set(agent.client.get("/status").json()) == {"is_busy", "queue_size", "running_job_id"}


def test_the_media_routes_answer_their_own_errors(agent: _Agent) -> None:
    assert agent.client.get(f"/media/{'0' * 64}").json() == {"error": "media not found"}
    assert agent.client.get("/media/not-a-hash").json() == {"error": "invalid media id"}
    assert agent.client.get(f"/v1/media/{'0' * 64}").json() == {"detail": "Unknown media id"}
    for path in (f"/media/{agent.media_id}", f"/v1/media/{agent.media_id}"):
        res = agent.client.get(path)
        assert res.status_code == 200
        assert res.headers["etag"] == agent.media_id
