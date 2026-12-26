"""Tests for the request's ``language`` (issue #124): the language an admin saved in the web app.

The gateway sends it only while a language is saved; fusion then uses that catalog for the
system prompt, the relevance-gate abstain answer and the uncited check of that request, and
falls back to its configured language for a request without it. The value is a closed set that
selects a shipped catalog, so anything else is a 422 before a prompt is rendered.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from importlib.resources import files
from pathlib import Path
from typing import Any, get_args

import pytest
from fastapi.testclient import TestClient

import polder_fusion.app as fusion_app
from polder_fusion.prompt import abstain_phrase
from polder_fusion.schema import RequestLanguage

ENDPOINTS = ["/synthesize", "/synthesize/stream"]
MODES = ["chat", "completion"]

#: The first words of the Dutch and the English system prompt.
DUTCH_START = "Je bent"
ENGLISH_START = "You are"


def _payload(*scores: float | None, **extra: Any) -> dict[str, Any]:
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
                "text": "Leave requests go through the example service desk.",
                "metadata": metadata,
            }
        )
    return {"question": "How do I request leave?", "snippets": snippets, **extra}


def _parse_sse(body: str) -> list[dict[str, Any]]:
    return [
        json.loads(line[len("data: ") :]) for line in body.splitlines() if line.startswith("data: ")
    ]


@pytest.fixture
def captured_prompts(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """``(language, system text)`` of every prompt the app renders, for both transports."""
    prompts: list[tuple[str, str]] = []
    for builder in ("build_messages", "build_prompt"):
        original = getattr(fusion_app.prompt_mod, builder)

        def _spy(*args: Any, _original: Any = original, **kwargs: Any) -> Any:
            rendered = _original(*args, **kwargs)
            system = rendered[0]["content"] if isinstance(rendered, list) else rendered
            prompts.append((kwargs["language"], system))
            return rendered

        monkeypatch.setattr(fusion_app.prompt_mod, builder, _spy)
    return prompts


# --- the prompt -----------------------------------------------------------------------------


@pytest.mark.parametrize("endpoint", ENDPOINTS)
@pytest.mark.parametrize("mode", MODES)
def test_request_language_reaches_the_prompt(
    make_client: Callable[..., TestClient],
    stub_cls: type[Any],
    captured_prompts: list[tuple[str, str]],
    endpoint: str,
    mode: str,
) -> None:
    with make_client(stub_cls(), inference_mode=mode, language="en") as client:
        resp = client.post(endpoint, json=_payload(language="nl"))
    assert resp.status_code == 200
    assert len(captured_prompts) == 1
    language, system = captured_prompts[0]
    assert language == "nl"
    assert system.startswith(DUTCH_START)


@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_request_language_wins_over_the_fusion_section(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    make_client: Callable[..., TestClient],
    stub_cls: type[Any],
    captured_prompts: list[tuple[str, str]],
    endpoint: str,
) -> None:
    config = tmp_path / "polder.yaml"
    config.write_text("fusion:\n  language: en\n", encoding="utf-8")
    monkeypatch.setenv("POLDER_CONFIG", str(config))
    with make_client(stub_cls()) as client:
        assert client.post(endpoint, json=_payload(language="nl")).status_code == 200
    assert [language for language, _ in captured_prompts] == ["nl"]
    assert captured_prompts[0][1].startswith(DUTCH_START)


@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_without_request_language_the_configured_language_is_used(
    make_client: Callable[..., TestClient],
    stub_cls: type[Any],
    captured_prompts: list[tuple[str, str]],
    endpoint: str,
) -> None:
    with make_client(stub_cls(), language="nl") as client:
        assert client.post(endpoint, json=_payload()).status_code == 200
    assert [language for language, _ in captured_prompts] == ["nl"]
    assert captured_prompts[0][1].startswith(DUTCH_START)


@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_a_null_request_language_is_the_configured_language(
    make_client: Callable[..., TestClient],
    stub_cls: type[Any],
    captured_prompts: list[tuple[str, str]],
    endpoint: str,
) -> None:
    with make_client(stub_cls(), language="nl") as client:
        assert client.post(endpoint, json=_payload(language=None)).status_code == 200
    assert [language for language, _ in captured_prompts] == ["nl"]


@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_request_language_does_not_leak_into_the_next_request(
    make_client: Callable[..., TestClient],
    stub_cls: type[Any],
    captured_prompts: list[tuple[str, str]],
    endpoint: str,
) -> None:
    with make_client(stub_cls(), language="en") as client:
        assert client.post(endpoint, json=_payload(language="nl")).status_code == 200
        assert client.post(endpoint, json=_payload()).status_code == 200
    assert [language for language, _ in captured_prompts] == ["nl", "en"]
    assert captured_prompts[1][1].startswith(ENGLISH_START)


# --- the relevance gate and the uncited check -----------------------------------------------


@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_the_relevance_gate_abstains_in_the_request_language(
    make_client: Callable[..., TestClient], stub_cls: type[Any], endpoint: str
) -> None:
    stub = stub_cls()
    with make_client(stub, language="en", min_rerank_score="0.3") as client:
        resp = client.post(endpoint, json=_payload(0.1, 0.2, language="nl"))
    assert resp.status_code == 200
    if endpoint == "/synthesize":
        assert resp.json()["answer"] == abstain_phrase("nl")
    else:
        assert _parse_sse(resp.text) == [
            {"type": "token", "text": abstain_phrase("nl")},
            {"type": "done", "citations": [], "uncited": False, "declined": True},
        ]
    assert stub.calls == []


@pytest.mark.parametrize("endpoint", ENDPOINTS)
@pytest.mark.parametrize("mode", MODES)
def test_a_model_abstain_in_the_request_language_is_not_uncited(
    make_client: Callable[..., TestClient], stub_cls: type[Any], endpoint: str, mode: str
) -> None:
    text = abstain_phrase("nl")
    stub = stub_cls(text=text, stream_tokens=[t + " " for t in text.split()])
    with make_client(stub, inference_mode=mode, language="en") as client:
        resp = client.post(endpoint, json=_payload(language="nl"))
    assert resp.status_code == 200
    if endpoint == "/synthesize":
        flag = resp.json()["uncited"]
    else:
        flag = _parse_sse(resp.text)[-1]["uncited"]
    assert flag is False


# --- validation -----------------------------------------------------------------------------


@pytest.mark.parametrize("endpoint", ENDPOINTS)
@pytest.mark.parametrize(
    "value",
    [
        pytest.param("xx", id="unknown"),
        pytest.param("EN", id="upper-case"),
        pytest.param("", id="empty"),
        pytest.param("../en", id="parent-path"),
        pytest.param("en/../nl", id="path"),
        pytest.param("nl\n", id="newline"),
        pytest.param(1, id="number"),
        pytest.param(["nl"], id="list"),
        pytest.param({"name": "nl"}, id="object"),
    ],
)
def test_an_invalid_request_language_is_a_422(
    make_client: Callable[..., TestClient],
    stub_cls: type[Any],
    captured_prompts: list[tuple[str, str]],
    endpoint: str,
    value: Any,
) -> None:
    stub = stub_cls()
    with make_client(stub) as client:
        resp = client.post(endpoint, json=_payload(language=value))
    assert resp.status_code == 422
    assert captured_prompts == []
    assert stub.calls == []


def test_request_languages_are_the_shipped_catalogs() -> None:
    locales = files("polder_fusion") / "locales"
    shipped = {entry.name for entry in locales.iterdir() if entry.is_dir()}
    assert set(get_args(RequestLanguage)) == shipped
