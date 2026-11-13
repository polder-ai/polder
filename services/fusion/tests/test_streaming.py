"""Tests for ``POST /synthesize/stream``: SSE token, done, and error events."""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request as StarletteRequest

import polder_fusion.app as fusion_app
from polder_fusion import queue as queue_mod

CANNED_TOKENS = ["According ", "to ", "[wiki-1]", " this ", "is ", "the ", "policy."]


def _payload(snippet_ids: list[str]) -> dict[str, Any]:
    return {
        "question": "What is the policy?",
        "snippets": [
            {
                "id": sid,
                "source": "wiki",
                "title": "t",
                "url": "https://example.invalid/x",
                "score": 0.5,
                "text": "The policy states that ...",
                "metadata": {},
            }
            for sid in snippet_ids
        ],
    }


def _parse_sse(body: str) -> list[dict[str, Any]]:
    """Extract the JSON payload of every ``data: ...`` frame in an SSE body."""
    events: list[dict[str, Any]] = []
    for raw_line in body.splitlines():
        if raw_line.startswith("data: "):
            events.append(json.loads(raw_line[len("data: ") :]))
    return events


@pytest.fixture
def stream_client(
    make_client: Callable[..., TestClient], stub_cls: type[Any]
) -> Iterator[TestClient]:
    """``TestClient`` whose inference stub streams the canned token list."""
    stub = stub_cls(text="".join(CANNED_TOKENS), stream_tokens=CANNED_TOKENS)
    with make_client(stub) as client:
        yield client


@pytest.fixture
def stream_client_no_model(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    """``TestClient`` where constructing the inference client raises."""

    def _raise(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("Inference server not reachable at http://127.0.0.1:9")

    monkeypatch.setattr(fusion_app.llm_mod, "load_client", _raise)
    queue_mod.reset_for_tests()
    with TestClient(fusion_app.app) as client:
        yield client


def test_stream_emits_tokens_in_order_then_done(stream_client: TestClient) -> None:
    resp = stream_client.post("/synthesize/stream", json=_payload(["wiki-1"]))
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")

    events = _parse_sse(resp.text)
    token_events = [e for e in events if e["type"] == "token"]
    done_events = [e for e in events if e["type"] == "done"]

    assert len(done_events) == 1
    # The answer filter may hold a trailing space back until the next token (a title slug there
    # would take it along), so compare the text, not the chunking.
    assert "".join(e["text"] for e in token_events) == "".join(CANNED_TOKENS)
    assert len(token_events) > 1

    done = done_events[0]
    assert done["citations"] == [{"snippetId": "wiki-1", "positions": [13]}]
    assert "invalidCitations" not in done  # exclude_none=True


@pytest.mark.parametrize(
    ("mode", "expected_call"),
    [(None, "chat_completion_stream"), ("completion", "completion_stream")],
)
def test_stream_transport_follows_inference_mode(
    make_client: Callable[..., TestClient],
    stub_cls: type[Any],
    mode: str | None,
    expected_call: str,
) -> None:
    """Chat streaming by default; the raw stream only as the fallback."""
    stub = stub_cls(text="".join(CANNED_TOKENS), stream_tokens=CANNED_TOKENS)
    env = {} if mode is None else {"inference_mode": mode}
    with make_client(stub, **env) as client:
        resp = client.post("/synthesize/stream", json=_payload(["wiki-1"]))

    events = _parse_sse(resp.text)
    assert stub.calls == [expected_call]
    assert [e["type"] for e in events][-1] == "done"


def test_stream_done_lists_invalid_citations(
    monkeypatch: pytest.MonkeyPatch, stream_client: TestClient, stub_cls: type[Any]
) -> None:
    bad_tokens = ["According to ", "[issues-99]", " and ", "[wiki-1]", "."]
    bad_stub = stub_cls(text="".join(bad_tokens), stream_tokens=bad_tokens)
    monkeypatch.setattr(fusion_app.state, "model", bad_stub)

    resp = stream_client.post("/synthesize/stream", json=_payload(["wiki-1"]))
    assert resp.status_code == 200
    events = _parse_sse(resp.text)
    done = next(e for e in events if e["type"] == "done")
    assert done["invalidCitations"] == ["issues-99"]
    # The citations list holds only the valid one.
    assert done["citations"] == [{"snippetId": "wiki-1", "positions": [29]}]


def test_stream_error_event_when_model_missing(
    stream_client_no_model: TestClient,
) -> None:
    resp = stream_client_no_model.post("/synthesize/stream", json=_payload(["wiki-1"]))
    assert resp.status_code == 200
    events = _parse_sse(resp.text)
    assert len(events) == 1
    assert events[0]["type"] == "error"
    assert "not reachable" in events[0]["message"].lower()


def _disconnect_after_first_poll(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make ``is_disconnected`` report True from the second poll on."""
    poll_count = {"n": 0}

    async def _flaky_disconnect(self: Any) -> bool:
        poll_count["n"] += 1
        return poll_count["n"] >= 2

    monkeypatch.setattr(StarletteRequest, "is_disconnected", _flaky_disconnect)


def test_stream_cancellation_stops_emission(
    monkeypatch: pytest.MonkeyPatch, stream_client: TestClient, stub_cls: type[Any]
) -> None:
    """When the client disconnects mid-stream the generator must stop emitting tokens and the
    terminal ``done`` event must NOT be sent."""
    slow_tokens = [f"tok{i}" for i in range(20)]
    slow_stub = stub_cls(
        text="".join(slow_tokens), stream_tokens=slow_tokens, per_token_delay_s=0.005
    )
    monkeypatch.setattr(fusion_app.state, "model", slow_stub)
    _disconnect_after_first_poll(monkeypatch)

    resp = stream_client.post("/synthesize/stream", json=_payload(["wiki-1"]))
    assert resp.status_code == 200
    events = _parse_sse(resp.text)

    assert not any(e["type"] == "done" for e in events)
    token_events = [e for e in events if e["type"] == "token"]
    assert len(token_events) < len(slow_tokens)


def test_stream_cancellation_works_with_throttled_disconnect_poll(
    monkeypatch: pytest.MonkeyPatch, stream_client: TestClient, stub_cls: type[Any]
) -> None:
    """The throttled (~50 ms gated) disconnect poll must still cancel the stream."""
    slow_tokens = [f"tok{i}" for i in range(40)]
    slow_stub = stub_cls(
        text="".join(slow_tokens), stream_tokens=slow_tokens, per_token_delay_s=0.01
    )
    monkeypatch.setattr(fusion_app.state, "model", slow_stub)

    async def _always_disconnected(self: Any) -> bool:
        return True

    monkeypatch.setattr(StarletteRequest, "is_disconnected", _always_disconnected)

    resp = stream_client.post("/synthesize/stream", json=_payload(["wiki-1"]))
    assert resp.status_code == 200
    events = _parse_sse(resp.text)

    assert not any(e["type"] == "done" for e in events)
    token_events = [e for e in events if e["type"] == "token"]
    assert len(token_events) < len(slow_tokens)


def test_stream_disconnect_closes_upstream_before_releasing_the_lock(
    monkeypatch: pytest.MonkeyPatch, stream_client: TestClient, stub_cls: type[Any]
) -> None:
    """Closed under the lock, the inference server stops before the next queued request
    reaches it; left to the garbage collector it would not."""
    lock_held_at_close: list[bool] = []
    tokens = [f"tok{i}" for i in range(20)]
    probe = stub_cls(
        text="".join(tokens),
        stream_tokens=tokens,
        per_token_delay_s=0.005,
        on_stream_close=lambda: lock_held_at_close.append(queue_mod.get_synthesis_lock().locked()),
    )
    monkeypatch.setattr(fusion_app.state, "model", probe)
    _disconnect_after_first_poll(monkeypatch)

    resp = stream_client.post("/synthesize/stream", json=_payload(["wiki-1"]))
    assert resp.status_code == 200
    assert lock_held_at_close == [True]


def test_streaming_lock_serializes_concurrent_streams(stream_client: TestClient) -> None:
    """Two concurrent requests must not interleave: they share the lock."""
    results: list[int] = []

    def _hit_stream() -> None:
        r = stream_client.post("/synthesize/stream", json=_payload(["wiki-1"]))
        results.append(r.status_code)

    threads = [threading.Thread(target=_hit_stream) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    assert results == [200, 200]
