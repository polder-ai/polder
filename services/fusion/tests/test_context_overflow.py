"""#318: a prompt that does not fit the model's context, and a model that gives no answer.

Three layers: the budget keeps a prompt of 16 digit tables within an 8192-token context, a
prompt the server still refuses is sent again with shorter snippets, and a model that does not
answer is an error on both endpoints, never a 2xx with an empty answer. The inference server is
an in-process stub that raises what the SDK raises for llama-server's replies.
"""

from __future__ import annotations

import json
import logging
import random
import re
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any, get_args

import httpx
import pytest
from fastapi.testclient import TestClient

import polder_fusion.app as fusion_app
from polder_fusion import llm as llm_mod
from polder_fusion import prompt as prompt_mod
from polder_fusion.schema import FusionErrorCode
from polder_sdk.inference_client import InferenceError

CTX_SIZE = 8192
MAX_TOKENS = 1024  # the fusion.maxTokens default


def _llama_overflow(prompt_tokens: int = 13201, n_ctx: int = CTX_SIZE) -> InferenceError:
    """What the SDK raises for llama-server's HTTP 400 to a prompt larger than its context."""
    body = json.dumps(
        {
            "error": {
                "code": 400,
                "message": f"request ({prompt_tokens} tokens) exceeds the available context "
                f"size ({n_ctx} tokens), try increasing it",
                "type": "exceed_context_size_error",
                "n_prompt_tokens": prompt_tokens,
                "n_ctx": n_ctx,
            }
        }
    )
    return InferenceError("inference 400", status=400, body=body)


class _Server:
    """Stand-in for ``AsyncInferenceClient``: raises ``errors`` in turn, then answers.

    Records what each call was sent (the messages or the raw prompt).
    """

    def __init__(self, *errors: Exception, answer: str = "According to [wiki-1] it is so.") -> None:
        self.errors = list(errors)
        self.answer = answer
        self.sent: list[str | list[dict[str, str]]] = []

    async def health(self) -> bool:
        return True

    def _next(self, content: str | list[dict[str, str]]) -> None:
        self.sent.append(content)
        if self.errors:
            raise self.errors.pop(0)

    async def chat_completion(self, messages: list[dict[str, str]], **_k: Any) -> str:
        self._next(messages)
        return self.answer

    async def completion(self, prompt: str, **_k: Any) -> str:
        self._next(prompt)
        return self.answer

    async def chat_completion_stream(
        self, messages: list[dict[str, str]], **_k: Any
    ) -> AsyncIterator[str]:
        # Raised on the first read, before any token: as the SDK does for an HTTP error.
        self._next(messages)
        for word in self.answer.split(" "):
            yield word + " "

    async def completion_stream(self, prompt: str, **_k: Any) -> AsyncIterator[str]:
        self._next(prompt)
        for word in self.answer.split(" "):
            yield word + " "

    async def aclose(self) -> None:
        return None


def _snippet(snip_id: str, text: str) -> dict[str, Any]:
    return {
        "id": snip_id,
        "source": "wiki",
        "title": snip_id,
        "url": f"https://example.invalid/projects/7/{snip_id}.txt",
        "score": 0.5,
        "text": text,
        "metadata": {},
    }


def _digit_table(seed: int, size: int = 1200) -> str:
    """A price table of about ``size`` characters, digits, separators and newlines only."""
    rng = random.Random(seed)
    rows: list[str] = []
    while sum(len(row) + 1 for row in rows) < size:
        rows.append(
            "\t".join(f"{rng.randint(0, 99999)}.{rng.randint(0, 99):02d}" for _ in range(6))
        )
    return "\n".join(rows)[:size]


_SENTENCE = (
    "the leave policy states that employees accrue paid leave each month and request it "
    "through the portal at least two weeks before the first day they plan to be away"
)


def _prose(seed: int, size: int = 2000) -> str:
    words = _SENTENCE.split()
    rng = random.Random(seed)
    text = ""
    while len(text) < size:
        text += " ".join(rng.choice(words) for _ in range(12)) + ". "
    return text[:size]


def _payload(texts: list[str]) -> dict[str, Any]:
    return {
        "question": "What does item 4711 cost in each list?",
        "snippets": [_snippet(f"wiki-{i}", text) for i, text in enumerate(texts, start=1)],
    }


def _text(content: str | list[dict[str, str]]) -> str:
    return content if isinstance(content, str) else "\n".join(m["content"] for m in content)


def _pessimistic_tokens(text: str) -> int:
    """More tokens than llama-server counts: every character a token, but 2 letters per token.

    llama-server counted 1.2 characters per token for digit tables (#318); this counts 1.0.
    """
    letters = sum(len(run) for run in re.findall(r"[^\W\d_]+", text))
    return len(text) - letters + -(-letters // 2)


def _snippet_chars(content: str | list[dict[str, str]]) -> int:
    bodies = re.findall(r"<snippet [^>]*>\n(.*?)\n</snippet>", _text(content), re.DOTALL)
    return sum(len(body) for body in bodies)


# --- the budget ------------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["chat", "completion"])
def test_sixteen_digit_tables_fit_an_8192_token_context(
    make_client: Callable[..., TestClient], mode: str
) -> None:
    """The case that overflowed: 16 project documents of digit tables, default settings."""
    server = _Server()
    with make_client(server, inference_mode=mode) as client:
        resp = client.post("/synthesize", json=_payload([_digit_table(i) for i in range(16)]))
    assert resp.status_code == 200
    (sent,) = server.sent
    assert _text(sent).count("<snippet id=") == 16
    assert _pessimistic_tokens(_text(sent)) + MAX_TOKENS <= CTX_SIZE


def test_prose_keeps_about_as_much_context_as_before(
    make_client: Callable[..., TestClient],
) -> None:
    """Guard: digits weigh more, prose does not. 16 prose snippets kept about 15,000 characters
    before #318 at the default budget; they must not drop far below that."""
    server = _Server()
    with make_client(server) as client:
        resp = client.post("/synthesize", json=_payload([_prose(i) for i in range(16)]))
    assert resp.status_code == 200
    assert _snippet_chars(server.sent[0]) >= 12_000


# --- the retry after an overflow -------------------------------------------------------------


@pytest.mark.parametrize("mode", ["chat", "completion"])
def test_an_overflow_is_retried_with_shorter_snippets(
    make_client: Callable[..., TestClient], mode: str
) -> None:
    server = _Server(_llama_overflow(prompt_tokens=13201))
    with make_client(server, inference_mode=mode) as client:
        resp = client.post("/synthesize", json=_payload([_prose(i) for i in range(16)]))
    assert resp.status_code == 200
    assert resp.json()["answer"] == "According to [wiki-1] it is so."
    first, second = server.sent
    assert _text(second).count("<snippet id=") == 16
    # Only the snippet texts shrink; the system prompt, envelopes and question stay.
    assert len(_text(first)) - _snippet_chars(first) == len(_text(second)) - _snippet_chars(second)
    # The server counted 13201 tokens. The snippets are scaled so the prompt fits 90% of the
    # context minus the answer: (room - fixed) / (13201 - fixed) of what they were.
    before, after = _estimated_snippets(first), _estimated_snippets(second)
    fixed = prompt_mod.estimate_prompt_tokens(first) - before
    room = int((CTX_SIZE - MAX_TOKENS) * 0.9)
    assert after <= before * (room - fixed) / (13201 - fixed) * 1.05


def _estimated_snippets(content: str | list[dict[str, str]]) -> int:
    """The estimate of the snippet texts alone (without the template allowance)."""
    bodies = re.findall(r"<snippet [^>]*>\n(.*?)\n</snippet>", _text(content), re.DOTALL)
    empty = prompt_mod.estimate_prompt_tokens("")
    return sum(prompt_mod.estimate_prompt_tokens(body) - empty for body in bodies)


def test_an_overflow_is_retried_on_the_stream(make_client: Callable[..., TestClient]) -> None:
    server = _Server(_llama_overflow())
    with make_client(server) as client:
        resp = client.post("/synthesize/stream", json=_payload([_prose(i) for i in range(16)]))
    events = _events(resp.text)
    assert [e["type"] for e in events][-1] == "done"
    assert "".join(e.get("text", "") for e in events).strip() == "According to [wiki-1] it is so."
    first, second = server.sent
    assert _snippet_chars(second) < _snippet_chars(first)


def test_an_overflow_without_counts_halves_the_snippets(
    make_client: Callable[..., TestClient],
) -> None:
    old_build = InferenceError(
        "inference 400",
        status=400,
        body='{"error":{"code":400,"message":"the request exceeds the available '
        'context size, try increasing it","type":"exceed_context_size_error"}}',
    )
    server = _Server(old_build)
    with make_client(server) as client:
        resp = client.post("/synthesize", json=_payload([_prose(i) for i in range(16)]))
    assert resp.status_code == 200
    first, second = server.sent
    assert _snippet_chars(second) <= _snippet_chars(first) * 0.55


def test_another_400_is_not_retried(make_client: Callable[..., TestClient]) -> None:
    server = _Server(InferenceError("inference 400", status=400, body='{"error":"bad grammar"}'))
    with make_client(server) as client:
        resp = client.post("/synthesize", json=_payload([_prose(1)]))
    assert len(server.sent) == 1
    assert resp.status_code == 502
    assert resp.json()["detail"]["code"] == "inference_failed"


# --- no empty answer -------------------------------------------------------------------------


def _events(body: str) -> list[dict[str, Any]]:
    return [json.loads(line[6:]) for line in body.splitlines() if line.startswith("data: ")]


def _failures() -> list[tuple[list[Exception], str]]:
    return [
        ([_llama_overflow()] * 3, "context_overflow"),
        (
            [InferenceError("inference 500", status=500, body='{"error":"slot unavailable"}')],
            "inference_failed",
        ),
        ([httpx.ReadTimeout("timed out")], "inference_failed"),
    ]


@pytest.mark.parametrize(("errors", "code"), _failures(), ids=["overflow", "500", "timeout"])
@pytest.mark.parametrize("mode", ["chat", "completion"])
def test_a_model_that_does_not_answer_is_an_error_not_an_empty_answer(
    make_client: Callable[..., TestClient],
    caplog: pytest.LogCaptureFixture,
    errors: list[Exception],
    code: str,
    mode: str,
) -> None:
    server = _Server(*errors)
    caplog.set_level(logging.DEBUG)
    with make_client(server, inference_mode=mode) as client:
        resp = client.post("/synthesize", json=_payload([_digit_table(i) for i in range(16)]))
    assert resp.status_code == 502
    detail = resp.json()["detail"]
    assert detail["code"] == code
    # Fixed text: no backend reply, no prompt content.
    assert "{" not in detail["message"]
    assert "4711" not in detail["message"]
    # Two retries after an overflow, none after another error.
    assert len(server.sent) == (3 if code == "context_overflow" else 1)
    _assert_no_backend_reply_logged(caplog)


@pytest.mark.parametrize(("errors", "code"), _failures(), ids=["overflow", "500", "timeout"])
def test_a_stream_without_answer_ends_in_an_error_event(
    make_client: Callable[..., TestClient],
    caplog: pytest.LogCaptureFixture,
    errors: list[Exception],
    code: str,
) -> None:
    server = _Server(*errors)
    caplog.set_level(logging.DEBUG)
    with make_client(server) as client:
        resp = client.post(
            "/synthesize/stream", json=_payload([_digit_table(i) for i in range(16)])
        )
    events = _events(resp.text)
    assert [e["type"] for e in events] == ["error"]
    assert events[0]["code"] == code
    assert "{" not in events[0]["message"]
    assert len(server.sent) == (3 if code == "context_overflow" else 1)
    _assert_no_backend_reply_logged(caplog)


def _assert_no_backend_reply_logged(caplog: pytest.LogCaptureFixture) -> None:
    for record in caplog.records:
        logged = " ".join(str(value) for value in vars(record).values())
        assert "exceed_context_size_error" not in logged
        assert "slot unavailable" not in logged
        # The words of the question: a bare number can turn up in a request id or a timestamp.
        assert "item 4711" not in logged


def test_the_error_codes_match_the_typescript_contract() -> None:
    """``FusionErrorCode`` here and ``FUSION_ERROR_CODES`` in shared-types name the same codes."""
    index = Path(__file__).resolve().parents[3] / "packages/shared-types/src/index.ts"
    match = re.search(
        r"export const FUSION_ERROR_CODES = \[(.*?)\] as const;",
        index.read_text(encoding="utf-8"),
        re.DOTALL,
    )
    assert match is not None
    assert re.findall(r"'([a-z_]+)'", match.group(1)) == list(get_args(FusionErrorCode))


# --- the retry size --------------------------------------------------------------------------


def _rendered(fixed: int, snippets: int) -> Any:
    return fusion_app._Rendered(content="", fixed_tokens=fixed, snippet_tokens=snippets)


@pytest.mark.parametrize(
    "overflow",
    [
        # Counts that give no usable size: a prompt count far above anything sent ...
        llm_mod.ContextOverflow(prompt_tokens=10**9, context_tokens=CTX_SIZE),
        # ... or below the fixed part.
        llm_mod.ContextOverflow(prompt_tokens=10, context_tokens=CTX_SIZE),
        llm_mod.ContextOverflow(),
    ],
    ids=["huge-count", "tiny-count", "no-counts"],
)
def test_unusable_counts_halve_the_snippets(overflow: Any) -> None:
    assert fusion_app._smaller_snippet_tokens(_rendered(1500, 4000), overflow, MAX_TOKENS) == 2000


def test_no_retry_when_the_rest_of_the_prompt_alone_does_not_fit() -> None:
    overflow = llm_mod.ContextOverflow(prompt_tokens=3000, context_tokens=1024)
    # Room: 90% of half of 1024 (maxTokens 1024 leaves less), far below a fixed part of 1500.
    assert fusion_app._smaller_snippet_tokens(_rendered(1500, 1400), overflow, MAX_TOKENS) is None


def test_a_context_too_small_for_the_question_fails_at_once(
    make_client: Callable[..., TestClient],
) -> None:
    server = _Server(*[_llama_overflow(prompt_tokens=3000, n_ctx=1024)] * 3)
    with make_client(server) as client:
        resp = client.post("/synthesize", json=_payload([_prose(i) for i in range(4)]))
    assert resp.status_code == 502
    assert resp.json()["detail"]["code"] == "context_overflow"
    assert len(server.sent) == 1
