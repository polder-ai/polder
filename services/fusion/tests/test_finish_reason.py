"""The inference server's finish reason reaches the log and the gateway (#447).

An answer that stops at ``fusion.max_tokens`` is cut off mid-sentence. Fusion reads the finish
reason the server reports, logs it in ``synthesize_done`` / ``synthesize_stream_done`` and sends
it as ``finishReason``, so the gateway can say under the answer that it was cut off.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from polder_sdk.inference_client import AsyncInferenceClient

TOKENS = ["According ", "to ", "[wiki-1]", " the ", "first ", "row; the sec"]
MODES = ["chat", "completion"]


def _payload() -> dict[str, Any]:
    return {
        "question": "List the rows.",
        "snippets": [
            {
                "id": "wiki-1",
                "source": "wiki",
                "title": "t",
                "url": "https://docs.example.test/x",
                "score": 0.5,
                "text": "Row one, row two.",
                "metadata": {},
            }
        ],
    }


def _events(body: str) -> list[dict[str, Any]]:
    return [
        json.loads(line[len("data: ") :]) for line in body.splitlines() if line.startswith("data: ")
    ]


def _done_record(caplog: pytest.LogCaptureFixture, event: str) -> logging.LogRecord:
    return next(r for r in caplog.records if r.getMessage() == event)


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("reason", ["length", "stop"])
def test_synthesize_sends_and_logs_the_finish_reason(
    make_client: Callable[..., TestClient],
    stub_cls: type[Any],
    caplog: pytest.LogCaptureFixture,
    mode: str,
    reason: str,
) -> None:
    stub = stub_cls(text="".join(TOKENS), finish_reason=reason)
    caplog.set_level(logging.INFO)
    with make_client(stub, inference_mode=mode) as client:
        resp = client.post("/synthesize", json=_payload())
    assert resp.status_code == 200
    assert resp.json()["finishReason"] == reason
    assert vars(_done_record(caplog, "synthesize_done"))["finish_reason"] == reason


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("reason", ["length", "stop"])
def test_stream_done_sends_and_logs_the_finish_reason(
    make_client: Callable[..., TestClient],
    stub_cls: type[Any],
    caplog: pytest.LogCaptureFixture,
    mode: str,
    reason: str,
) -> None:
    stub = stub_cls(text="".join(TOKENS), stream_tokens=TOKENS, finish_reason=reason)
    caplog.set_level(logging.INFO)
    with make_client(stub, inference_mode=mode) as client:
        resp = client.post("/synthesize/stream", json=_payload())
    done = _events(resp.text)[-1]
    assert done["type"] == "done"
    assert done["finishReason"] == reason
    assert vars(_done_record(caplog, "synthesize_stream_done"))["finish_reason"] == reason


def test_a_server_that_reports_no_reason_sends_none(
    make_client: Callable[..., TestClient],
    stub_cls: type[Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Backward compatible: no reason is null on /synthesize and absent from the done event."""
    caplog.set_level(logging.INFO)
    with make_client(stub_cls(text="".join(TOKENS), stream_tokens=TOKENS)) as client:
        sync = client.post("/synthesize", json=_payload())
        stream = client.post("/synthesize/stream", json=_payload())
    assert sync.json()["finishReason"] is None
    assert "finishReason" not in _events(stream.text)[-1]
    assert vars(_done_record(caplog, "synthesize_stream_done"))["finish_reason"] is None


def test_another_reason_counts_as_stop(
    make_client: Callable[..., TestClient], stub_cls: type[Any]
) -> None:
    """Only ``length`` means cut off; the wire carries ``stop`` or ``length``, nothing else."""
    stub = stub_cls(text="".join(TOKENS), stream_tokens=TOKENS, finish_reason="tool_calls")
    with make_client(stub) as client:
        resp = client.post("/synthesize/stream", json=_payload())
    assert _events(resp.text)[-1]["finishReason"] == "stop"


def _llama_server(mode: str, reason: str) -> httpx.MockTransport:
    """A llama-server double that streams TOKENS and ends with ``finish_reason``."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if mode == "chat":
            frames: list[dict[str, Any]] = [
                {"choices": [{"index": 0, "delta": {"content": t}, "finish_reason": None}]}
                for t in TOKENS
            ]
            frames.append({"choices": [{"index": 0, "delta": {}, "finish_reason": reason}]})
        else:
            frames = [{"choices": [{"index": 0, "text": t, "finish_reason": None}]} for t in TOKENS]
            frames.append({"choices": [{"index": 0, "text": "", "finish_reason": reason}]})
        body = "".join(f"data: {json.dumps(f)}\n\n" for f in frames) + "data: [DONE]\n\n"
        return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})

    return httpx.MockTransport(handler)


@pytest.mark.parametrize("mode", MODES)
def test_the_reason_of_a_real_stream_reaches_the_done_event(
    make_client: Callable[..., TestClient], mode: str
) -> None:
    """Through the SDK's client: the server's last chunk sets ``finishReason`` on ``done``."""
    client = AsyncInferenceClient(
        "http://127.0.0.1:8005",
        client=httpx.AsyncClient(transport=_llama_server(mode, "length")),
    )
    with make_client(client, inference_mode=mode) as test_client:
        resp = test_client.post("/synthesize/stream", json=_payload())
    events = _events(resp.text)
    assert "".join(e.get("text", "") for e in events if e["type"] == "token").endswith("the sec")
    assert events[-1]["type"] == "done"
    assert events[-1]["finishReason"] == "length"
