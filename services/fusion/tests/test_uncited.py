"""Tests for the ``uncited`` flag (issue #26) on ``/synthesize`` and ``/synthesize/stream``.

``uncited`` is true when a model answer is not empty, is not the abstain answer, and kept no
valid citation after all repairs. Both endpoints and both inference modes compute it the same way.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from typing import Any

import pytest
from fastapi.testclient import TestClient

from polder_fusion.prompt import abstain_phrase

SNIPPET_TEXT = "Leave requests go through the example service desk."
UNCITED_ANSWER = "Leave is requested through the service desk."

MODES = ["chat", "completion"]


def _payload(*scores: float | None) -> dict[str, Any]:
    snippets = []
    for i, score in enumerate(scores or (None,), start=1):
        metadata: dict[str, Any] = {} if score is None else {"rerankScore": score}
        snippets.append(
            {
                "id": f"wiki-{i}",
                "source": "wiki",
                "title": "Leave",
                "url": "https://wiki.example.test/leave",
                "score": 0.8,
                "text": SNIPPET_TEXT,
                "metadata": metadata,
            }
        )
    return {"question": "How do I request leave?", "snippets": snippets}


def _parse_sse(body: str) -> list[dict[str, Any]]:
    return [
        json.loads(line[len("data: ") :]) for line in body.splitlines() if line.startswith("data: ")
    ]


def _synthesize(make_client: Callable[..., TestClient], stub: Any, **env: str) -> dict[str, Any]:
    with make_client(stub, **env) as client:
        resp = client.post("/synthesize", json=_payload())
    assert resp.status_code == 200
    body: dict[str, Any] = resp.json()
    return body


def _stream(
    make_client: Callable[..., TestClient],
    stub: Any,
    payload: dict[str, Any] | None = None,
    **env: str,
) -> list[dict[str, Any]]:
    with make_client(stub, **env) as client:
        resp = client.post("/synthesize/stream", json=payload or _payload())
    assert resp.status_code == 200
    return _parse_sse(resp.text)


def _words(text: str) -> list[str]:
    return [t + " " for t in text.split()]


# --- Uncited answers ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize(
    "text",
    [
        UNCITED_ANSWER,
        # The only marker names an id that was not retrieved: removed, nothing valid is left.
        "Leave is requested through the service desk [wiki-9].",
        # A title slug that names no snippet: removed as well.
        "Leave is requested through the service desk [acme-travel-policy-2019].",
    ],
)
def test_synthesize_marks_an_answer_without_a_valid_citation(
    make_client: Callable[..., TestClient], stub_cls: type[Any], mode: str, text: str
) -> None:
    body = _synthesize(make_client, stub_cls(text=text), inference_mode=mode)

    assert body["citations"] == []
    assert body["uncited"] is True


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize(
    "text",
    [UNCITED_ANSWER, "Leave is requested through the service desk [wiki-9]."],
)
def test_stream_marks_an_answer_without_a_valid_citation(
    make_client: Callable[..., TestClient], stub_cls: type[Any], mode: str, text: str
) -> None:
    events = _stream(make_client, stub_cls(stream_tokens=_words(text)), inference_mode=mode)

    done = events[-1]
    assert done["type"] == "done"
    assert done["citations"] == []
    assert done["uncited"] is True
    # Only the done event carries the flag.
    assert all("uncited" not in e for e in events[:-1])


# --- Cited answers -----------------------------------------------------------------------------


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize(
    "text",
    [
        "Leave is requested through the service desk [wiki-1].",
        # Repaired forms count once they became a valid citation.
        "Leave is requested through the service desk (wiki-1).",
        "Leave is requested through the service desk [Cite: wiki-1].",
    ],
)
def test_synthesize_does_not_mark_a_cited_answer(
    make_client: Callable[..., TestClient], stub_cls: type[Any], mode: str, text: str
) -> None:
    body = _synthesize(make_client, stub_cls(text=text), inference_mode=mode)

    assert [c["snippetId"] for c in body["citations"]] == ["wiki-1"]
    assert body["uncited"] is False


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize(
    "tokens",
    [
        _words("Leave is requested through the service desk [wiki-1]."),
        ["Leave is requested ", "(wiki", "-1)."],
        ["Leave is requested ", "[Cite: ", "wiki-1]."],
    ],
)
def test_stream_does_not_mark_a_cited_answer(
    make_client: Callable[..., TestClient], stub_cls: type[Any], mode: str, tokens: list[str]
) -> None:
    events = _stream(make_client, stub_cls(stream_tokens=tokens), inference_mode=mode)

    done = events[-1]
    assert [c["snippetId"] for c in done["citations"]] == ["wiki-1"]
    assert done["uncited"] is False


# --- Abstain and empty answers -----------------------------------------------------------------


def _abstain_variants(language: str) -> list[str]:
    phrase = abstain_phrase(language)
    return [phrase, f"  {phrase}\n", f"**{phrase}**", phrase.rstrip(".").upper()]


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("language", ["en", "nl"])
def test_synthesize_does_not_mark_the_abstain_answer_of_the_model(
    make_client: Callable[..., TestClient], stub_cls: type[Any], mode: str, language: str
) -> None:
    for text in _abstain_variants(language):
        body = _synthesize(make_client, stub_cls(text=text), inference_mode=mode, language=language)
        assert body["uncited"] is False, text


@pytest.mark.parametrize("mode", MODES)
def test_the_english_abstain_answer_is_recognized_under_another_language(
    make_client: Callable[..., TestClient], stub_cls: type[Any], mode: str
) -> None:
    body = _synthesize(
        make_client, stub_cls(text=abstain_phrase("en")), inference_mode=mode, language="nl"
    )
    assert body["uncited"] is False


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("language", ["en", "nl"])
def test_stream_does_not_mark_the_abstain_answer_of_the_model(
    make_client: Callable[..., TestClient], stub_cls: type[Any], mode: str, language: str
) -> None:
    tokens = _words(abstain_phrase(language))
    events = _stream(
        make_client, stub_cls(stream_tokens=tokens), inference_mode=mode, language=language
    )
    assert events[-1]["uncited"] is False


def test_an_answer_that_only_mentions_the_abstain_text_is_still_uncited(
    make_client: Callable[..., TestClient], stub_cls: type[Any]
) -> None:
    text = f"{abstain_phrase('en')} Leave is requested through the service desk."
    assert _synthesize(make_client, stub_cls(text=text))["uncited"] is True


@pytest.mark.parametrize("mode", MODES)
def test_an_empty_answer_is_not_marked(
    make_client: Callable[..., TestClient], stub_cls: type[Any], mode: str
) -> None:
    assert _synthesize(make_client, stub_cls(text="  "), inference_mode=mode)["uncited"] is False
    events = _stream(make_client, stub_cls(stream_tokens=[]), inference_mode=mode)
    assert events == [{"type": "done", "citations": [], "uncited": False}]


@pytest.mark.parametrize("mode", MODES)
def test_the_relevance_gate_answer_is_not_marked(
    make_client: Callable[..., TestClient], stub_cls: type[Any], mode: str
) -> None:
    env = {"inference_mode": mode, "min_rerank_score": "0.3"}
    with make_client(stub_cls(text=UNCITED_ANSWER), **env) as client:
        sync = client.post("/synthesize", json=_payload(0.1)).json()
        events = _parse_sse(client.post("/synthesize/stream", json=_payload(0.1)).text)

    assert sync["answer"] == abstain_phrase("en")
    assert sync["uncited"] is False
    assert events[-1] == {"type": "done", "citations": [], "uncited": False}


# --- Logging -----------------------------------------------------------------------------------


def test_the_flag_is_logged_without_the_answer(
    make_client: Callable[..., TestClient],
    stub_cls: type[Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger="polder_fusion.app")
    stub = stub_cls(text=UNCITED_ANSWER, stream_tokens=_words(UNCITED_ANSWER))
    with make_client(stub) as client:
        client.post("/synthesize", json=_payload())
        client.post("/synthesize/stream", json=_payload())

    done = [
        r for r in caplog.records if r.getMessage() in {"synthesize_done", "synthesize_stream_done"}
    ]
    assert [r.__dict__["uncited"] for r in done] == [True, True]
    for record in caplog.records:
        dumped = json.dumps(record.__dict__, default=str)
        assert "service desk" not in dumped
