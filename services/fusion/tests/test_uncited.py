"""Tests for the ``uncited`` (issue #26) and ``declined`` (#519) flags on both endpoints.

``uncited`` is true when a model answer is not empty, is not a decline, and kept no valid citation
after all repairs. ``declined`` is true when the whole answer says only that the sources do not
hold what was asked; ``test_decline.py`` has the table of such answers. Both endpoints and both
inference modes compute the flags the same way.
"""

from __future__ import annotations

import json
import logging
import re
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


# --- Identity answers (the persona paragraph allows them without a citation) -------------------

ENDPOINTS = ["/synthesize", "/synthesize/stream"]
LONG_CLAIM = (
    "Berta notes that leave is requested through the example service desk "
    + "and approved by the team lead within five working days " * 5
).strip()
assert len(LONG_CLAIM) > 290


def _uncited_flag(
    make_client: Callable[..., TestClient],
    stub_cls: type[Any],
    endpoint: str,
    text: str,
    persona: str | None,
    **env: str,
) -> bool:
    """The ``uncited`` flag of ``text`` as the model answer, on ``endpoint``."""
    payload = _payload()
    if persona is not None:
        payload["persona"] = {"name": persona}
    # Word-sized tokens that keep their own whitespace, newlines included.
    stub = stub_cls(text=text, stream_tokens=re.findall(r"\S+\s*", text))
    with make_client(stub, **env) as client:
        resp = client.post(endpoint, json=payload)
    assert resp.status_code == 200
    if endpoint == "/synthesize":
        flag = resp.json()["uncited"]
    else:
        flag = _parse_sse(resp.text)[-1]["uncited"]
    assert isinstance(flag, bool)
    return flag


@pytest.mark.parametrize("endpoint", ENDPOINTS)
@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize(
    ("language", "text", "persona"),
    [
        ("en", "My name is Berta, I answer from your documents.", None),
        ("en", "My name is Berta, I answer from your documents.", "Berta"),
        ("en", "I am Fien!", "Fien"),
        ("nl", "Ik heet Berta.", None),
        ("nl", "Ik heet Berta.", "Berta"),
        ("nl", "**Ik heet Fien.**", "Fien"),
    ],
)
def test_a_short_identity_answer_is_not_uncited(
    make_client: Callable[..., TestClient],
    stub_cls: type[Any],
    endpoint: str,
    mode: str,
    language: str,
    text: str,
    persona: str | None,
) -> None:
    flag = _uncited_flag(
        make_client, stub_cls, endpoint, text, persona, inference_mode=mode, language=language
    )
    assert flag is False


@pytest.mark.parametrize("endpoint", ENDPOINTS)
@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize(
    ("language", "text", "persona"),
    [
        # Two sentences: the name, then a factual claim.
        ("en", "My name is Berta. Leave is requested through the service desk.", None),
        ("nl", "Ik heet Berta. Verlof vraag je aan via de servicedesk.", "Berta"),
        ("en", "Who am I? Berta, and leave is requested through the service desk.", None),
        # No name at all.
        ("en", "I am an assistant that answers from your documents.", None),
        ("nl", "Ik ben een assistent.", None),
        # Another name than the effective one.
        ("nl", "Ik heet Berta.", "Fien"),
        # The name as part of another word.
        ("en", "Bertals is the name of the service desk.", None),
        # The name inside a long (about 300 characters) single-sentence claim.
        ("en", LONG_CLAIM, None),
        # The name on one line, a claim on the next.
        ("en", "My name is Berta\n- leave goes through the service desk", None),
    ],
)
def test_other_uncited_answers_with_or_without_the_name_stay_uncited(
    make_client: Callable[..., TestClient],
    stub_cls: type[Any],
    endpoint: str,
    mode: str,
    language: str,
    text: str,
    persona: str | None,
) -> None:
    flag = _uncited_flag(
        make_client, stub_cls, endpoint, text, persona, inference_mode=mode, language=language
    )
    assert flag is True


@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_the_configured_name_counts_when_the_request_has_no_persona(
    monkeypatch: pytest.MonkeyPatch,
    make_client: Callable[..., TestClient],
    stub_cls: type[Any],
    endpoint: str,
) -> None:
    monkeypatch.setenv("POLDER_ASSISTANT_NAME", "Fien")
    assert _uncited_flag(make_client, stub_cls, endpoint, "Ik heet Fien.", None) is False
    assert _uncited_flag(make_client, stub_cls, endpoint, "Ik heet Berta.", None) is True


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
def test_an_empty_answer_is_an_error_not_an_uncited_answer(
    make_client: Callable[..., TestClient], stub_cls: type[Any], mode: str
) -> None:
    """#318: a reply without text is a failed answer, never an empty one the gateway stores."""
    with make_client(stub_cls(text="  "), inference_mode=mode) as client:
        resp = client.post("/synthesize", json=_payload())
    assert resp.status_code == 502
    assert resp.json()["detail"]["code"] == "inference_failed"
    for tokens in ([], ["  ", "\n"]):
        events = _stream(make_client, stub_cls(stream_tokens=tokens), inference_mode=mode)
        assert [(e["type"], e.get("code")) for e in events] == [("error", "inference_failed")]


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
    assert sync["declined"] is True
    assert events[-1] == {"type": "done", "citations": [], "uncited": False, "declined": True}


# --- Declines in the model's own words (#519, #493) ----------------------------------------------


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize(
    ("text", "finish_reason", "declined"),
    [
        ("The sources contain no information about how to request leave.", "stop", True),
        ("The sources contain no information about how to request leave.", None, True),
        # Under the English prompt a Dutch question gets a Dutch answer.
        ("De bronnen bevatten daar geen informatie over.", "stop", True),
        # An invented id is no citation; only /synthesize removes it from the text.
        ("The sources contain no information about how to request leave [wiki-9].", "stop", True),
        # Cut off, the model might have gone on to state something.
        ("The sources contain no information about how to request leave", "length", False),
        ("The sources do not mention a form. Leave goes through the desk.", "stop", False),
        ("The sources do not mention a form, but leave goes through the desk.", "stop", False),
        (UNCITED_ANSWER, "stop", False),
    ],
)
def test_a_decline_is_declined_and_not_uncited_on_both_endpoints(
    make_client: Callable[..., TestClient],
    stub_cls: type[Any],
    mode: str,
    text: str,
    finish_reason: str | None,
    declined: bool,
) -> None:
    stub = stub_cls(text=text, stream_tokens=_words(text), finish_reason=finish_reason)
    with make_client(stub, inference_mode=mode) as client:
        sync = client.post("/synthesize", json=_payload()).json()
        done = _parse_sse(client.post("/synthesize/stream", json=_payload()).text)[-1]

    assert (sync["declined"], sync["uncited"]) == (declined, not declined)
    # The stream leaves the flag out when it is false.
    assert (done.get("declined"), done["uncited"]) == (declined or None, not declined)


def test_a_cited_answer_is_not_declined(
    make_client: Callable[..., TestClient], stub_cls: type[Any]
) -> None:
    text = "The sources contain no information about how to request leave [wiki-1]."
    body = _synthesize(make_client, stub_cls(text=text))
    assert (body["declined"], body["uncited"]) == (False, False)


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
    assert [r.__dict__["declined"] for r in done] == [False, False]
    for record in caplog.records:
        dumped = json.dumps(record.__dict__, default=str)
        assert "service desk" not in dumped
