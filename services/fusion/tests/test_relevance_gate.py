"""Tests for the relevance gate (``fusion.minRerankScore``, issue #2) on both endpoints.

Below the threshold the service answers with the catalog's abstain text and never calls the
inference server; without rerank scores, or without a threshold, it asks the model as before.
A request with ``inventory: true`` (a question about a project's documents as a whole, #455)
skips the gate and asks the model; anything but a JSON boolean there is a 422.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from polder_fusion.config import FusionSettings
from polder_fusion.prompt import abstain_phrase

SNIPPET_TEXT = "Confidential payroll figures for the example department."
QUESTION = "Which coffee machine is on the third floor?"


def _snippet(snippet_id: str, rerank_score: Any = None) -> dict[str, Any]:
    metadata: dict[str, Any] = {}
    if rerank_score is not None:
        metadata["rerankScore"] = rerank_score
    return {
        "id": snippet_id,
        "source": "wiki",
        "title": "Payroll",
        "url": "https://wiki.example.test/payroll",
        "score": 0.45,
        "text": SNIPPET_TEXT,
        "metadata": metadata,
    }


def _payload(*scores: Any) -> dict[str, Any]:
    return {
        "question": QUESTION,
        "snippets": [_snippet(f"wiki-{i}", score) for i, score in enumerate(scores, start=1)],
    }


def _parse_sse(body: str) -> list[dict[str, Any]]:
    return [
        json.loads(line[len("data: ") :]) for line in body.splitlines() if line.startswith("data: ")
    ]


# --- /synthesize -------------------------------------------------------------------------------


@pytest.mark.parametrize("language", ["en", "nl"])
def test_synthesize_abstains_below_the_threshold_without_calling_the_model(
    make_client: Callable[..., TestClient],
    stub_cls: type[Any],
    caplog: pytest.LogCaptureFixture,
    language: str,
) -> None:
    stub = stub_cls(text="The sources hold nothing, but [wiki-1] and [wiki-2] say ...")
    caplog.set_level(logging.INFO, logger="polder_fusion.app")
    with make_client(stub, min_rerank_score="0.3", language=language) as client:
        resp = client.post("/synthesize", json=_payload(0.12, 0.25))

    assert resp.status_code == 200
    assert resp.json() == {
        "answer": abstain_phrase(language),
        "citations": [],
        "invalidCitations": None,
        "uncited": False,
        "declined": True,
        "droppedSnippetIds": None,
        "finishReason": None,
    }
    assert stub.calls == []

    gate = [r for r in caplog.records if r.getMessage() == "synthesize_relevance_gate"]
    assert len(gate) == 1
    assert gate[0].levelno == logging.INFO
    assert gate[0].__dict__["best_rerank_score"] == pytest.approx(0.25)
    assert gate[0].__dict__["min_rerank_score"] == pytest.approx(0.3)
    # Never snippet text or the question, at any level.
    for record in caplog.records:
        rendered = json.dumps(record.__dict__, default=str)
        assert SNIPPET_TEXT not in rendered
        assert QUESTION not in rendered


def test_synthesize_gate_works_with_logit_scores(
    make_client: Callable[..., TestClient], stub_cls: type[Any]
) -> None:
    """Raw cross-encoder logits are negative for irrelevant pairs; the gate compares as is."""
    stub = stub_cls()
    with make_client(stub, min_rerank_score="-2.0") as client:
        low = client.post("/synthesize", json=_payload(-7.5, -3.1)).json()
        high = client.post("/synthesize", json=_payload(-7.5, 4.2)).json()

    assert low["answer"] == abstain_phrase("en")
    assert high["answer"] == "According to [wiki-1] this is the policy."
    assert stub.calls == ["chat_completion"]


def test_synthesize_abstains_even_when_the_inference_server_is_down(
    make_client: Callable[..., TestClient], stub_cls: type[Any]
) -> None:
    stub = stub_cls(healthy=False)
    with make_client(stub, min_rerank_score="0.3") as client:
        resp = client.post("/synthesize", json=_payload(0.1))

    assert resp.status_code == 200
    assert resp.json()["answer"] == abstain_phrase("en")


def test_synthesize_asks_the_model_at_or_above_the_threshold(
    make_client: Callable[..., TestClient], stub_cls: type[Any]
) -> None:
    stub = stub_cls()
    with make_client(stub, min_rerank_score="0.3") as client:
        resp = client.post("/synthesize", json=_payload(0.1, 0.3))

    assert resp.json()["citations"] == [{"snippetId": "wiki-1", "positions": [13]}]
    assert stub.calls == ["chat_completion"]


@pytest.mark.parametrize(
    "scores",
    [
        (None, None),  # rerank disabled: no scores at all
        ("0.1", None),  # not a number
        (True, None),  # a boolean is no score
    ],
)
def test_synthesize_is_not_gated_without_rerank_scores(
    make_client: Callable[..., TestClient], stub_cls: type[Any], scores: tuple[Any, ...]
) -> None:
    stub = stub_cls()
    with make_client(stub, min_rerank_score="0.3") as client:
        resp = client.post("/synthesize", json=_payload(*scores))

    assert resp.json()["answer"] == "According to [wiki-1] this is the policy."
    assert stub.calls == ["chat_completion"]


def test_synthesize_is_not_gated_by_default(
    make_client: Callable[..., TestClient], stub_cls: type[Any]
) -> None:
    stub = stub_cls()
    with make_client(stub) as client:
        resp = client.post("/synthesize", json=_payload(-9.0, 0.01))

    assert resp.json()["answer"] == "According to [wiki-1] this is the policy."
    assert stub.calls == ["chat_completion"]


# --- /synthesize/stream ------------------------------------------------------------------------


@pytest.mark.parametrize("language", ["en", "nl"])
def test_stream_abstains_below_the_threshold_without_calling_the_model(
    make_client: Callable[..., TestClient],
    stub_cls: type[Any],
    caplog: pytest.LogCaptureFixture,
    language: str,
) -> None:
    stub = stub_cls(stream_tokens=["The ", "sources ", "hold ", "nothing ", "[wiki-1]"])
    caplog.set_level(logging.INFO, logger="polder_fusion.app")
    with make_client(stub, min_rerank_score="0.3", language=language) as client:
        resp = client.post("/synthesize/stream", json=_payload(0.12, 0.25))

    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")
    # The same shape as a full answer: its text as token events, then a done event.
    assert _parse_sse(resp.text) == [
        {"type": "token", "text": abstain_phrase(language)},
        {"type": "done", "citations": [], "uncited": False, "declined": True},
    ]
    assert stub.calls == []
    gate = [r for r in caplog.records if r.getMessage() == "synthesize_relevance_gate"]
    assert [r.__dict__["endpoint"] for r in gate] == ["synthesize_stream"]
    for record in caplog.records:
        assert SNIPPET_TEXT not in json.dumps(record.__dict__, default=str)


def test_stream_asks_the_model_at_or_above_the_threshold(
    make_client: Callable[..., TestClient], stub_cls: type[Any]
) -> None:
    stub = stub_cls()
    with make_client(stub, min_rerank_score="0.3") as client:
        resp = client.post("/synthesize/stream", json=_payload(0.9))

    events = _parse_sse(resp.text)
    assert "".join(e["text"] for e in events if e["type"] == "token").startswith("According")
    assert events[-1]["citations"] == [{"snippetId": "wiki-1", "positions": [13]}]
    assert stub.calls == ["chat_completion_stream"]


def test_stream_is_not_gated_without_rerank_scores(
    make_client: Callable[..., TestClient], stub_cls: type[Any]
) -> None:
    stub = stub_cls()
    with make_client(stub, min_rerank_score="0.3") as client:
        resp = client.post("/synthesize/stream", json=_payload(None))

    assert _parse_sse(resp.text)[-1]["type"] == "done"
    assert stub.calls == ["chat_completion_stream"]


# --- inventory (#455) --------------------------------------------------------------------------


def _skipped(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.getMessage() == "synthesize_relevance_gate_skipped"]


def test_synthesize_asks_the_model_for_an_inventory_question_below_the_threshold(
    make_client: Callable[..., TestClient],
    stub_cls: type[Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    stub = stub_cls()
    caplog.set_level(logging.INFO, logger="polder_fusion.app")
    with make_client(stub, min_rerank_score="-5.0") as client:
        resp = client.post("/synthesize", json={**_payload(-6.91, -7.2), "inventory": True})

    assert resp.status_code == 200
    assert resp.json()["answer"] == "According to [wiki-1] this is the policy."
    assert stub.calls == ["chat_completion"]
    skipped = _skipped(caplog)
    assert len(skipped) == 1
    assert skipped[0].__dict__["endpoint"] == "synthesize"
    assert skipped[0].__dict__["best_rerank_score"] == pytest.approx(-6.91)
    assert skipped[0].__dict__["min_rerank_score"] == pytest.approx(-5.0)
    assert not [r for r in caplog.records if r.getMessage() == "synthesize_relevance_gate"]
    request = [r for r in caplog.records if r.getMessage() == "synthesize_request"]
    assert request[0].__dict__["inventory"] is True
    for record in caplog.records:
        rendered = json.dumps(record.__dict__, default=str)
        assert SNIPPET_TEXT not in rendered
        assert QUESTION not in rendered


def test_stream_asks_the_model_for_an_inventory_question_below_the_threshold(
    make_client: Callable[..., TestClient],
    stub_cls: type[Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    stub = stub_cls()
    caplog.set_level(logging.INFO, logger="polder_fusion.app")
    with make_client(stub, min_rerank_score="-5.0") as client:
        resp = client.post("/synthesize/stream", json={**_payload(-6.91), "inventory": True})

    events = _parse_sse(resp.text)
    assert "".join(e["text"] for e in events if e["type"] == "token").startswith("According")
    assert events[-1]["type"] == "done"
    assert stub.calls == ["chat_completion_stream"]
    assert [r.__dict__["endpoint"] for r in _skipped(caplog)] == ["synthesize_stream"]
    request = [r for r in caplog.records if r.getMessage() == "synthesize_stream_request"]
    assert request[0].__dict__["inventory"] is True
    for record in caplog.records:
        assert SNIPPET_TEXT not in json.dumps(record.__dict__, default=str)


@pytest.mark.parametrize("endpoint", ["/synthesize", "/synthesize/stream"])
@pytest.mark.parametrize("extra", [{}, {"inventory": False}])
def test_a_question_without_inventory_is_still_gated(
    make_client: Callable[..., TestClient],
    stub_cls: type[Any],
    caplog: pytest.LogCaptureFixture,
    endpoint: str,
    extra: dict[str, Any],
) -> None:
    stub = stub_cls()
    caplog.set_level(logging.INFO, logger="polder_fusion.app")
    with make_client(stub, min_rerank_score="-5.0") as client:
        resp = client.post(endpoint, json={**_payload(-6.91), **extra})

    assert resp.status_code == 200
    assert abstain_phrase("en") in resp.text
    assert stub.calls == []
    assert _skipped(caplog) == []


@pytest.mark.parametrize("endpoint", ["/synthesize", "/synthesize/stream"])
@pytest.mark.parametrize("value", ["true", 1, None, "yes"])
def test_inventory_must_be_a_boolean(
    make_client: Callable[..., TestClient],
    stub_cls: type[Any],
    endpoint: str,
    value: Any,
) -> None:
    stub = stub_cls()
    with make_client(stub, min_rerank_score="-5.0") as client:
        resp = client.post(endpoint, json={**_payload(-6.91), "inventory": value})

    assert resp.status_code == 422
    assert stub.calls == []


# --- Setting -----------------------------------------------------------------------------------


def test_min_rerank_score_defaults_to_disabled() -> None:
    assert FusionSettings().min_rerank_score is None


def test_min_rerank_score_from_the_platform_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "polder.yaml"
    config.write_text("fusion:\n  minRerankScore: -1.5\n", encoding="utf-8")
    monkeypatch.setenv("POLDER_CONFIG", str(config))
    assert FusionSettings().min_rerank_score == -1.5


def test_min_rerank_score_env_wins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = tmp_path / "polder.yaml"
    config.write_text("fusion:\n  minRerankScore: 0.2\n", encoding="utf-8")
    monkeypatch.setenv("POLDER_CONFIG", str(config))
    monkeypatch.setenv("POLDER_FUSION_MIN_RERANK_SCORE", "0.4")
    assert FusionSettings().min_rerank_score == 0.4


@pytest.mark.parametrize("value", ["nan", "inf", "high"])
def test_min_rerank_score_must_be_a_finite_number(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("POLDER_FUSION_MIN_RERANK_SCORE", value)
    with pytest.raises(ValidationError):
        FusionSettings()
