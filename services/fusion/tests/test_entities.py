"""Tests for ``polder_fusion.entities``: the prompt's XML escape is undone in an answer's code."""

from __future__ import annotations

import json
import random
import time
from collections.abc import AsyncIterator, Callable
from typing import Any

import pytest
from fastapi.testclient import TestClient

from polder_fusion import prompt as prompt_mod
from polder_fusion.entities import ENTITIES, EntityDecoder, escaped_entities
from polder_sdk.inference_client import InferenceError

ALL = frozenset(ENTITIES)


def _decode(pieces: list[str], is_code: bool, entities: frozenset[str] = ALL) -> str:
    decoder = EntityDecoder(entities)
    return "".join(decoder.feed(piece, is_code) for piece in pieces) + decoder.flush()


def _assert_every_split(text: str, is_code: bool, expected: str) -> None:
    """``text`` decodes to ``expected`` whole, per character, and cut at every one or two places."""
    assert _decode([text], is_code) == expected
    assert _decode(list(text), is_code) == expected
    for first in range(len(text) + 1):
        for second in range(first, len(text) + 1):
            pieces = [text[:first], text[first:second], text[second:]]
            assert _decode(pieces, is_code) == expected, pieces


def test_the_table_reverses_the_prompt_escape() -> None:
    for entity, character in ENTITIES.items():
        assert prompt_mod._xml_escape(character) == entity


@pytest.mark.parametrize(
    ("text", "found"),
    [
        ('a & b < c > d "e"', ALL),
        ("a --> b", {"&gt;"}),
        ("plain", set()),
        # A document that says ``&gt;`` itself is sent as ``&amp;gt;``.
        ("a &gt; b", {"&amp;"}),
    ],
)
def test_escaped_entities_reads_the_prompt_as_sent(text: str, found: set[str]) -> None:
    escaped = prompt_mod._xml_escape(text)
    messages = [{"role": "system", "content": "x"}, {"role": "user", "content": escaped}]
    assert escaped_entities(escaped) == found
    assert escaped_entities(messages) == found


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("e1@--&gt; B", "e1@--> B"),
        ("click A &quot;https://example.com&quot;", 'click A "https://example.com"'),
        ("&lt;b&gt; &amp;&amp; x", "<b> && x"),
        ("&amp;gt;", "&gt;"),
        ("&amp;amp;", "&amp;"),
        ("&&lt;", "&<"),
        # Not of the prompt's escape, or not escaped at all.
        ("&nbsp; &#39; &apos; --> &lt &LT; &gt;", "&nbsp; &#39; &apos; --> &lt &LT; >"),
        ("&gt; &g", "> &g"),
        ("&gt; &quot", "> &quot"),
        ("&gt; &", "> &"),
    ],
)
def test_fenced_code_is_decoded(code: str, expected: str) -> None:
    _assert_every_split(code, True, expected)


@pytest.mark.parametrize(
    ("prose", "expected"),
    [
        ("a &lt; b, R&amp;D, `a &lt; b`", "a &lt; b, R&amp;D, `a < b`"),
        ("`x` &lt; `&lt;` &lt;", "`x` &lt; `<` &lt;"),
        # A double-backtick span holds a single backtick.
        ("``a ` &lt; b`` &lt;", "``a ` < b`` &lt;"),
        ("`` `` &lt; ``&lt;``", "`` `` &lt; ``<``"),
        ("```a &gt; b``` &gt;", "```a > b``` &gt;"),
        # Never closed: up to the end of the line. A line break ends the span.
        ("`a &lt; b\n&lt; c", "`a < b\n&lt; c"),
        ("`&lt;\n` &lt;`", "`<\n` <`"),
        ("&lt; `&g", "&lt; `&g"),
        ("`&gt;` &g", "`>` &g"),
    ],
)
def test_only_inline_code_is_decoded_in_prose(prose: str, expected: str) -> None:
    _assert_every_split(prose, False, expected)


def test_only_the_entities_of_the_prompt_are_decoded() -> None:
    code = "&lt; &gt; &amp;gt; &quot;"
    assert _decode([code], True, frozenset({"&gt;"})) == "&lt; > &amp;gt; &quot;"
    # The prompt holds ``&amp;gt;`` only: that is no ``&gt;``.
    held = escaped_entities(prompt_mod._xml_escape("&gt;"))
    assert _decode(["&gt; &amp;gt;"], True, held) == "&gt; &gt;"


def test_without_entities_every_piece_passes_through() -> None:
    decoder = EntityDecoder(frozenset())
    assert decoder.feed("`&l", False) == "`&l"
    assert decoder.feed("t; &g", True) == "t; &g"
    assert decoder.flush() == ""


def test_only_a_possible_entity_is_held_back() -> None:
    decoder = EntityDecoder(ALL)
    assert decoder.feed("a --", True) == "a --"
    assert decoder.feed("&quo", True) == ""
    assert decoder.feed("t; R&", True) == '" R'
    assert decoder.feed("D &quox", True) == "&D &quox"
    assert decoder.feed("`&g", False) == "`"
    assert decoder.flush() == "&g"


def test_a_block_ends_the_inline_span_before_it() -> None:
    decoder = EntityDecoder(ALL)
    assert decoder.feed("`&lt;", False) == "`<"
    assert decoder.feed("```\n&lt;\n```\n", True) == "```\n<\n```\n"
    assert decoder.feed("&lt;`", False) == "&lt;`"


def test_decoding_an_escaped_text_in_a_block_gives_the_text() -> None:
    rng = random.Random(0)
    atoms = [*'&<>"', ";", "#", "`", "\n", " ", "a", "amp", "lt", "gt", "quot"]
    for _ in range(500):
        text = "".join(rng.choice(atoms) for _ in range(rng.randrange(30)))
        escaped = prompt_mod._xml_escape(text)
        cut = rng.randrange(len(escaped) + 1)
        assert _decode([escaped[:cut], escaped[cut:]], True, escaped_entities(escaped)) == text


def _decoding_time(n: int) -> float:
    texts = ("&" * n, "`" * n, "&lt;" * n, "`&am\n" * n)
    times: list[float] = []
    for _ in range(5):
        started = time.process_time()
        for text in texts:
            _decode([text], True)
            _decode([text], False)
            _decode([text[start : start + 7] for start in range(0, len(text), 7)], False)
        times.append(time.process_time() - started)
    return min(times)


def test_decoding_takes_linear_time() -> None:
    # Growth, not time, since CI runners can be many times slower: linear work grows 4x here and
    # quadratic work 16x.
    small = _decoding_time(5_000)
    large = _decoding_time(20_000)
    assert large < max(small, 0.02) * 8


# --- The service -------------------------------------------------------------------------------


def _payload(text: str) -> dict[str, Any]:
    return {
        "question": "How does the flow go?",
        "snippets": [
            {
                "id": "wiki-1",
                "source": "wiki",
                "title": "Flow",
                "url": "https://example.com/flow",
                "score": 0.5,
                "text": text,
                "metadata": {},
            }
        ],
    }


@pytest.mark.parametrize("mode", ["chat", "completion"])
def test_synthesize_decodes_the_code_of_the_answer(
    make_client: Callable[..., TestClient], stub_cls: type[Any], mode: str
) -> None:
    stub = stub_cls(
        text="The flow (wiki-1):\n\n```mermaid\nA(wiki-1) e1@--&gt; B\n"
        "click A &quot;https://example.com&quot;\n```\nSet `a &lt; b` for a &lt; b [wiki-1]."
    )
    with make_client(stub, inference_mode=mode) as client:
        resp = client.post("/synthesize", json=_payload('A --> B, click A "x", a < b'))

    body = resp.json()
    answer = body["answer"]
    assert answer == (
        "The flow [wiki-1]:\n\n```mermaid\nA(wiki-1) e1@--> B\n"
        'click A "https://example.com"\n```\nSet `a < b` for a &lt; b [wiki-1].'
    )
    assert body["citations"] == [
        {"snippetId": "wiki-1", "positions": [answer.index("[wiki-1]"), answer.rindex("[wiki-1]")]}
    ]


class _OverflowsOnce:
    """Refuses the first prompt as larger than the context, then answers ``answer``."""

    def __init__(self, answer: str) -> None:
        self.answer = answer
        self.sent: list[str] = []

    async def health(self) -> bool:
        return True

    def _next(self, messages: list[dict[str, str]]) -> None:
        self.sent.append(messages[-1]["content"])
        if len(self.sent) == 1:
            raise InferenceError(
                "inference 400",
                status=400,
                body='{"error":{"type":"exceed_context_size_error"}}',
            )

    async def chat_completion(self, messages: list[dict[str, str]], **_k: Any) -> str:
        self._next(messages)
        return self.answer

    async def chat_completion_stream(
        self, messages: list[dict[str, str]], **_k: Any
    ) -> AsyncIterator[str]:
        self._next(messages)
        yield self.answer

    async def aclose(self) -> None:
        return None


@pytest.mark.parametrize("endpoint", ["/synthesize", "/synthesize/stream"])
def test_the_entities_are_those_of_the_prompt_that_was_answered(
    make_client: Callable[..., TestClient], endpoint: str
) -> None:
    # The retry cuts the snippet, and the only ``>`` with it.
    filler = "the policy applies to every team and to every project " * 80
    server = _OverflowsOnce("```\nsay &quot;hi&quot; --&gt; end\n```")
    with make_client(server) as client:
        resp = client.post(endpoint, json=_payload(f'Say "hi".\n{filler}\nA --> B'))

    if endpoint == "/synthesize":
        answer = resp.json()["answer"]
    else:
        events = [json.loads(line[6:]) for line in resp.text.splitlines() if line[:6] == "data: "]
        assert events[-1]["type"] == "done"
        answer = "".join(event.get("text", "") for event in events)
    first, second = server.sent
    assert "&gt;" in first
    assert "&gt;" not in second
    assert "&quot;" in second
    assert answer == '```\nsay "hi" --&gt; end\n```'
