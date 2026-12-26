"""Endpoint tests for the citation repairs: ``(id)`` (issue #2) and title slugs (#3, #20).

Both endpoints must give the client the same repaired text; the stream repairs it while it
passes, so a marker split over several tokens must still be caught. A slug that names exactly one
snippet becomes its citation (#20); any other slug is removed and reported.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import pytest
from fastapi.testclient import TestClient


def _snippet(sid: str, title: str = "back-upschema.html", text: str = "") -> dict[str, Any]:
    """A snippet shaped like the gateway's filesystem mapping: the title is the file name."""
    return {
        "id": sid,
        "source": "filesystem",
        "title": title,
        "url": f"https://files.example.test/it/{title}",
        "score": 0.7,
        "text": text or f"### {title}\n\nBackups run nightly.",
        "metadata": {"relpath": f"it/{title}", "path": f"/srv/docs/it/{title}"},
    }


def _payload(snippet_ids: list[str]) -> dict[str, Any]:
    return {
        "question": "When do backups run?",
        "snippets": [_snippet(sid) for sid in snippet_ids],
    }


def _parse_sse(body: str) -> list[dict[str, Any]]:
    return [
        json.loads(line[len("data: ") :]) for line in body.splitlines() if line.startswith("data: ")
    ]


# Split mid-marker on purpose: the stream must hold the pieces until the marker is complete. The
# first slug is the one from issue #20 and names the only snippet; the second names nothing.
TOKENS = [
    "Backups run ",
    "nightly (",
    "fs",
    "-2-0). The ",
    "schedule is fixed [dijkzicht-",
    "conserven-bv-back",
    "-upschema]",
    ". Travel [acme-",
    "travel-policy].",
    " See [see appendix] and [1] (fs-9-9).",
]
RAW = "".join(TOKENS)
EXPECTED = (
    "Backups run nightly [fs-2-0]. The schedule is fixed [fs-2-0]. Travel."
    " See [see appendix] and [1] (fs-9-9)."
)
EXPECTED_CITATIONS = [
    {
        "snippetId": "fs-2-0",
        "positions": [EXPECTED.index("[fs-2-0]"), EXPECTED.rindex("[fs-2-0]")],
    }
]


def test_synthesize_repairs_parenthesized_ids_and_title_slugs(
    make_client: Callable[..., TestClient], stub_cls: type[Any]
) -> None:
    with make_client(stub_cls(text=RAW)) as client:
        body = client.post("/synthesize", json=_payload(["fs-2-0"])).json()

    assert body["answer"] == EXPECTED
    assert body["citations"] == EXPECTED_CITATIONS
    # The removed slug is reported; an unretrieved parenthesized id is plain text, not a citation.
    assert body["invalidCitations"] == ["acme-travel-policy"]


@pytest.mark.parametrize("mode", ["chat", "completion"])
def test_stream_repairs_parenthesized_ids_and_title_slugs(
    make_client: Callable[..., TestClient], stub_cls: type[Any], mode: str
) -> None:
    stub = stub_cls(text=RAW, stream_tokens=TOKENS)
    with make_client(stub, inference_mode=mode) as client:
        resp = client.post("/synthesize/stream", json=_payload(["fs-2-0"]))

    events = _parse_sse(resp.text)
    texts = [e["text"] for e in events if e["type"] == "token"]
    assert "".join(texts) == EXPECTED
    assert not any("dijkzicht" in text or "acme" in text or "(fs-2-0" in text for text in texts)
    done = events[-1]
    assert done["type"] == "done"
    assert done["citations"] == EXPECTED_CITATIONS
    assert done["invalidCitations"] == ["acme-travel-policy"]


TRUNCATED = "dijkzicht-conserven-b-v-fictief-voorbeeldbedrijf-afdeling-financien-…-per-kilometer"
HTML_TITLE = (
    "Dijkzicht Conserven B.V. (fictief voorbeeldbedrijf) — afdeling Financiën —"
    " Reiskostenvergoeding per kilometer"
)


def _truncated_payload() -> dict[str, Any]:
    # The filesystem agent writes the HTML <title> into the chunk as a ``[title]`` line; the
    # snippet title is only the file name.
    return {
        "question": "Hoeveel is de kilometervergoeding?",
        "snippets": [
            _snippet("fs-0-0"),
            _snippet(
                "fs-1-0",
                title="reiskosten.html",
                text=f"### reiskosten.html\n\n[title] {HTML_TITLE}\n€ 0,23 per kilometer.",
            ),
        ],
    }


def test_synthesize_maps_a_truncated_title_slug(
    make_client: Callable[..., TestClient], stub_cls: type[Any]
) -> None:
    raw = f"De vergoeding is € 0,23 per kilometer [{TRUNCATED}]."
    with make_client(stub_cls(text=raw)) as client:
        body = client.post("/synthesize", json=_truncated_payload()).json()

    assert body["answer"] == "De vergoeding is € 0,23 per kilometer [fs-1-0]."
    assert [c["snippetId"] for c in body["citations"]] == ["fs-1-0"]
    assert body["invalidCitations"] is None


def test_stream_maps_a_truncated_title_slug(
    make_client: Callable[..., TestClient], stub_cls: type[Any]
) -> None:
    tokens = ["De vergoeding is € 0,23 per kilometer [", TRUNCATED[:40], TRUNCATED[40:], "]."]
    stub = stub_cls(text="".join(tokens), stream_tokens=tokens)
    with make_client(stub) as client:
        resp = client.post("/synthesize/stream", json=_truncated_payload())

    events = _parse_sse(resp.text)
    answer = "".join(e["text"] for e in events if e["type"] == "token")
    assert answer == "De vergoeding is € 0,23 per kilometer [fs-1-0]."
    done = events[-1]
    assert done["citations"] == [{"snippetId": "fs-1-0", "positions": [answer.index("[fs-1-0]")]}]
    assert "invalidCitations" not in done


def test_slug_naming_two_snippets_is_stripped_and_reported(
    make_client: Callable[..., TestClient], stub_cls: type[Any]
) -> None:
    """Two chunks of the same file share its names, so the slug is ambiguous."""
    raw = "Backups run nightly [dijkzicht-conserven-bv-back-upschema]."
    with make_client(stub_cls(text=raw)) as client:
        body = client.post("/synthesize", json=_payload(["fs-0-0", "fs-1-3"])).json()

    assert body["answer"] == "Backups run nightly."
    assert body["citations"] == []
    assert body["invalidCitations"] == ["dijkzicht-conserven-bv-back-upschema"]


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
    assert events[-1]["invalidCitations"] == ["acme-backup-schedule"]


def test_stream_keeps_bracketed_prose_and_link_labels(
    make_client: Callable[..., TestClient], stub_cls: type[Any]
) -> None:
    tokens = ["Read [the-install-", "guide]", "(https://docs.example.com/x) ", "[TODO] [1]."]
    stub = stub_cls(text="".join(tokens), stream_tokens=tokens)
    with make_client(stub) as client:
        resp = client.post("/synthesize/stream", json=_payload(["wiki-1"]))

    events = _parse_sse(resp.text)
    assert "".join(e["text"] for e in events if e["type"] == "token") == "".join(tokens)


# Issue #26: labels and file names around a retrieved id, split over tokens on purpose. The
# second chunk of the runbook makes its title slug ambiguous, so only the labeled forms cite.
LABEL_TOKENS = [
    "Acknowledge a SEV1 page within the agreed time [Ci",
    "te: fs-",
    "0-0]. Escalate after that [Citation:",
    " fs-1-0] [oncall-runbook",
    ".md:fs-0-0]. Unknown [Cite: fs-9-9]",
    " and [Note: see below].",
]
LABEL_RAW = "".join(LABEL_TOKENS)
LABEL_STREAMED = (
    "Acknowledge a SEV1 page within the agreed time [fs-0-0]. Escalate after that [fs-1-0]"
    " [fs-0-0]. Unknown [fs-9-9] and [Note: see below]."
)


def _label_payload() -> dict[str, Any]:
    return {
        "question": "How quickly must the on-call engineer acknowledge a SEV1 page?",
        "snippets": [
            _snippet("fs-0-0", title="oncall-runbook.md"),
            _snippet("fs-1-0", title="oncall-runbook.md"),
        ],
    }


def test_synthesize_rewrites_labeled_ids(
    make_client: Callable[..., TestClient], stub_cls: type[Any]
) -> None:
    with make_client(stub_cls(text=LABEL_RAW)) as client:
        body = client.post("/synthesize", json=_label_payload()).json()

    # The unretrieved id after a label is validated like a bare marker: removed and reported.
    assert body["answer"] == LABEL_STREAMED.replace("[fs-9-9]", "")
    assert [c["snippetId"] for c in body["citations"]] == ["fs-0-0", "fs-1-0"]
    assert body["invalidCitations"] == ["fs-9-9"]


@pytest.mark.parametrize("mode", ["chat", "completion"])
def test_stream_rewrites_labeled_ids(
    make_client: Callable[..., TestClient], stub_cls: type[Any], mode: str
) -> None:
    stub = stub_cls(text=LABEL_RAW, stream_tokens=LABEL_TOKENS)
    with make_client(stub, inference_mode=mode) as client:
        resp = client.post("/synthesize/stream", json=_label_payload())

    events = _parse_sse(resp.text)
    texts = [e["text"] for e in events if e["type"] == "token"]
    assert "".join(texts) == LABEL_STREAMED
    assert not any("Cit" in text or ".md:" in text for text in texts)
    done = events[-1]
    assert done["type"] == "done"
    assert done["citations"] == [
        {
            "snippetId": "fs-0-0",
            "positions": [LABEL_STREAMED.index("[fs-0-0]"), LABEL_STREAMED.rindex("[fs-0-0]")],
        },
        {"snippetId": "fs-1-0", "positions": [LABEL_STREAMED.index("[fs-1-0]")]},
    ]
    # Hallucinated ids are reported, not removed, in the stream (see the README).
    assert done["invalidCitations"] == ["fs-9-9"]


def test_synthesize_maps_a_slug_ending_with_a_long_one_part_name(
    make_client: Callable[..., TestClient], stub_cls: type[Any]
) -> None:
    raw = "Leave requests go to HR [acme-hr-verlofregeling]."
    payload = {
        "question": "Waar vraag ik verlof aan?",
        "snippets": [_snippet("fs-0-0"), _snippet("fs-1-0", title="verlofregeling.txt")],
    }
    with make_client(stub_cls(text=raw)) as client:
        body = client.post("/synthesize", json=payload).json()

    assert body["answer"] == "Leave requests go to HR [fs-1-0]."
    assert [c["snippetId"] for c in body["citations"]] == ["fs-1-0"]
    assert body["invalidCitations"] is None


# Issue #513: a diagram comes out as the model wrote it, and holds no citations.
DIAGRAM = "```mermaid\ngraph TD\nA(wiki-1) --> B[wiki-1]\nB --> C[step-1]\nC --> D[x-y-z]\n```"


@pytest.mark.parametrize("endpoint", ["/synthesize", "/synthesize/stream"])
@pytest.mark.parametrize(
    ("before", "expected_before", "cited"),
    [
        ("The steps (wiki-1):\n\n", "The steps [wiki-1]:\n\n", ["wiki-1"]),
        ("The steps:\n\n", "The steps:\n\n", []),
    ],
)
def test_a_code_block_is_left_as_written_and_not_cited(
    make_client: Callable[..., TestClient],
    stub_cls: type[Any],
    endpoint: str,
    before: str,
    expected_before: str,
    cited: list[str],
) -> None:
    raw = before + DIAGRAM
    tokens = [raw[i : i + 5] for i in range(0, len(raw), 5)]
    with make_client(stub_cls(text=raw, stream_tokens=tokens)) as client:
        resp = client.post(endpoint, json=_payload(["wiki-1"]))

    if endpoint == "/synthesize":
        result = resp.json()
        answer = result["answer"]
    else:
        events = _parse_sse(resp.text)
        result = events[-1]
        answer = "".join(e["text"] for e in events if e["type"] == "token")
    assert answer == expected_before + DIAGRAM
    assert [c["snippetId"] for c in result["citations"]] == cited
    assert result["uncited"] is (not cited)
    assert result.get("invalidCitations") is None


@pytest.mark.parametrize("endpoint", ["/synthesize", "/synthesize/stream"])
def test_an_answer_that_starts_with_an_indented_block_keeps_its_later_citation(
    make_client: Callable[..., TestClient], stub_cls: type[Any], endpoint: str
) -> None:
    block = "     ```mermaid\n     A[step-1] --> B\n     ```\n"
    raw = f"\n \n{block}The steps (wiki-1)."
    tokens = [raw[i : i + 3] for i in range(0, len(raw), 3)]
    with make_client(stub_cls(text=raw, stream_tokens=tokens)) as client:
        resp = client.post(endpoint, json=_payload(["wiki-1"]))

    if endpoint == "/synthesize":
        result = resp.json()
        answer = result["answer"]
    else:
        events = _parse_sse(resp.text)
        result = events[-1]
        answer = "".join(e["text"] for e in events if e["type"] == "token")
    assert answer == f"{block}The steps [wiki-1]."
    assert [c["snippetId"] for c in result["citations"]] == ["wiki-1"]
    assert result["uncited"] is False
