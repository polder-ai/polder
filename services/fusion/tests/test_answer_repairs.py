"""Endpoint tests for the citation repairs: ``(id)`` (issue #2) and title slugs (issue #3).

Both endpoints must give the client the same repaired text; the stream repairs it while it
passes, so a marker split over several tokens must still be caught.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import pytest
from fastapi.testclient import TestClient


def _payload(snippet_ids: list[str]) -> dict[str, Any]:
    return {
        "question": "When do backups run?",
        "snippets": [
            {
                "id": sid,
                "source": "fs",
                "title": "Dijkzicht Conserven BV back-upschema",
                "url": "https://files.example.test/backup",
                "score": 0.7,
                "text": "Backups run nightly.",
                "metadata": {},
            }
            for sid in snippet_ids
        ],
    }


def _parse_sse(body: str) -> list[dict[str, Any]]:
    return [
        json.loads(line[len("data: ") :]) for line in body.splitlines() if line.startswith("data: ")
    ]


# Split mid-marker on purpose: the stream must hold the pieces until the marker is complete.
TOKENS = [
    "Backups run ",
    "nightly (",
    "fs",
    "-2-0). The ",
    "schedule is fixed [dijkzicht-",
    "conserven-bv-back",
    "-upschema]",
    ". See [see appendix] and [1] (fs-9-9).",
]
RAW = "".join(TOKENS)
EXPECTED = (
    "Backups run nightly [fs-2-0]. The schedule is fixed. See [see appendix] and [1] (fs-9-9)."
)


def test_synthesize_repairs_parenthesized_ids_and_drops_title_slugs(
    make_client: Callable[..., TestClient], stub_cls: type[Any]
) -> None:
    with make_client(stub_cls(text=RAW)) as client:
        body = client.post("/synthesize", json=_payload(["fs-2-0"])).json()

    assert body["answer"] == EXPECTED
    assert body["citations"] == [{"snippetId": "fs-2-0", "positions": [EXPECTED.index("[fs-2-0]")]}]
    # Neither the slug nor an unretrieved parenthesized id counts as a hallucinated citation.
    assert body["invalidCitations"] is None


@pytest.mark.parametrize("mode", ["chat", "completion"])
def test_stream_repairs_parenthesized_ids_and_drops_title_slugs(
    make_client: Callable[..., TestClient], stub_cls: type[Any], mode: str
) -> None:
    stub = stub_cls(text=RAW, stream_tokens=TOKENS)
    with make_client(stub, inference_mode=mode) as client:
        resp = client.post("/synthesize/stream", json=_payload(["fs-2-0"]))

    events = _parse_sse(resp.text)
    texts = [e["text"] for e in events if e["type"] == "token"]
    assert "".join(texts) == EXPECTED
    assert not any("dijkzicht" in text or "(fs-2-0" in text for text in texts)
    done = events[-1]
    assert done["type"] == "done"
    assert done["citations"] == [{"snippetId": "fs-2-0", "positions": [EXPECTED.index("[fs-2-0]")]}]
    assert "invalidCitations" not in done


def test_stream_flushes_a_slug_at_the_very_end(
    make_client: Callable[..., TestClient], stub_cls: type[Any]
) -> None:
    tokens = ["Fixed [wiki-1] ", "[acme-backup-schedule]"]
    stub = stub_cls(text="".join(tokens), stream_tokens=tokens)
    with make_client(stub) as client:
        resp = client.post("/synthesize/stream", json=_payload(["wiki-1"]))

    events = _parse_sse(resp.text)
    assert "".join(e["text"] for e in events if e["type"] == "token") == "Fixed [wiki-1]"
    assert events[-1]["citations"] == [{"snippetId": "wiki-1", "positions": [6]}]


def test_stream_keeps_bracketed_prose_and_link_labels(
    make_client: Callable[..., TestClient], stub_cls: type[Any]
) -> None:
    tokens = ["Read [the-install-", "guide]", "(https://docs.example.com/x) ", "[TODO] [1]."]
    stub = stub_cls(text="".join(tokens), stream_tokens=tokens)
    with make_client(stub) as client:
        resp = client.post("/synthesize/stream", json=_payload(["wiki-1"]))

    events = _parse_sse(resp.text)
    assert "".join(e["text"] for e in events if e["type"] == "token") == "".join(tokens)
