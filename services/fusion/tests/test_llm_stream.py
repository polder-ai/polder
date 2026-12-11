"""Unit tests for ``polder_fusion.llm``: streaming relays, failure contract, model naming.

Cancelling a stream must close the upstream HTTP connection (via ``aclose()``), not only return
from the wrapping async generator. Without the explicit ``aclose()`` the inner generator lingers
until garbage collection, and the inference server keeps generating tokens for a client that
has already disconnected. Both transports share one relay; every guarantee is asserted for
both.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

from polder_fusion import llm as llm_mod
from polder_sdk.inference_client import DEFAULT_TEMPERATURE, AsyncInferenceClient, InferenceError

TRANSPORTS = ["completion", "chat"]


class _RecordingStreamClient:
    """Minimal stand-in for ``AsyncInferenceClient`` that exposes whether
    ``aclose()`` was called on the async-generator returned by
    ``completion_stream()`` / ``chat_completion_stream()``."""

    def __init__(self, tokens: list[str], per_token_delay_s: float = 0.0) -> None:
        self.tokens = tokens
        self.per_token_delay_s = per_token_delay_s
        self.aclose_called = False
        self.tokens_yielded = 0
        self.stream_kwargs: dict[str, Any] = {}

    def completion_stream(self, prompt: str, **kwargs: Any) -> AsyncIterator[str]:
        self.stream_kwargs = kwargs
        return self._gen()

    def chat_completion_stream(
        self, messages: list[dict[str, str]], **kwargs: Any
    ) -> AsyncIterator[str]:
        self.stream_kwargs = kwargs
        return self._gen()

    async def _gen(self) -> AsyncIterator[str]:
        try:
            for tok in self.tokens:
                if self.per_token_delay_s > 0:
                    await asyncio.sleep(self.per_token_delay_s)
                self.tokens_yielded += 1
                yield tok
        finally:
            self.aclose_called = True


def _open(transport: str, client: _RecordingStreamClient, **kwargs: Any) -> AsyncIterator[str]:
    if transport == "chat":
        return llm_mod.generate_chat_stream(
            client,  # type: ignore[arg-type]
            [{"role": "user", "content": "p"}],
            **kwargs,
        )
    return llm_mod.generate_stream(client, "p", **kwargs)  # type: ignore[arg-type]


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", TRANSPORTS)
async def test_generate_stream_calls_aclose_on_normal_completion(transport: str) -> None:
    client = _RecordingStreamClient(tokens=["a", "b", "c"])
    out: list[str] = []
    async for token in _open(transport, client):
        out.append(token)
    assert out == ["a", "b", "c"]
    assert client.aclose_called is True


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", TRANSPORTS)
async def test_generate_stream_calls_aclose_on_cancel_event(transport: str) -> None:
    """When cancel_event fires mid-stream, aclose must be called so the
    upstream HTTP connection closes — not just the wrapping async-gen."""
    client = _RecordingStreamClient(
        tokens=[f"tok{i}" for i in range(50)],
        per_token_delay_s=0.005,
    )
    cancel_event = asyncio.Event()

    async def _trip_cancel_after_two_tokens() -> list[str]:
        collected: list[str] = []
        async for token in _open(transport, client, cancel_event=cancel_event):
            collected.append(token)
            if len(collected) == 2:
                cancel_event.set()
        return collected

    collected = await _trip_cancel_after_two_tokens()

    # We stopped well before the full 50 tokens were yielded.
    assert len(collected) < len(client.tokens)
    # The upstream stream was explicitly closed.
    assert client.aclose_called is True


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", TRANSPORTS)
async def test_generate_stream_calls_aclose_when_consumer_breaks(transport: str) -> None:
    """The FastAPI handler may stop iterating without setting cancel_event
    (e.g. exception in the surrounding code). aclose must still fire."""
    client = _RecordingStreamClient(tokens=["a", "b", "c", "d", "e"])

    gen = _open(transport, client)
    out: list[str] = []
    async for token in gen:
        out.append(token)
        if len(out) == 1:
            break
    # Closing our wrapping generator must propagate to the inner one.
    await gen.aclose()  # type: ignore[attr-defined]
    assert client.aclose_called is True


@pytest.mark.parametrize("transport", TRANSPORTS)
def test_generate_stream_requests_prefill_progress(transport: str) -> None:
    """Without progress chunks llama-server sends nothing until the first token, so
    inference_timeout_s would have to cover the whole prompt processing, which a long prompt
    on a CPU-only machine can exceed."""
    client = _RecordingStreamClient(tokens=["a"])
    _open(transport, client)
    assert client.stream_kwargs.get("return_progress") is True


@pytest.mark.parametrize("transport", TRANSPORTS)
def test_generate_stream_passes_temperature_and_seed(transport: str) -> None:
    client = _RecordingStreamClient(tokens=["a"])
    _open(transport, client, temperature=0.2, seed=5)
    assert client.stream_kwargs["temperature"] == 0.2
    assert client.stream_kwargs["seed"] == 5


@pytest.mark.parametrize("transport", TRANSPORTS)
def test_generate_stream_defaults_to_the_sdk_temperature_and_no_seed(transport: str) -> None:
    client = _RecordingStreamClient(tokens=["a"])
    _open(transport, client)
    assert client.stream_kwargs["temperature"] == DEFAULT_TEMPERATURE
    assert client.stream_kwargs["seed"] is None


class _RecordingClient:
    """Records the keyword arguments of the non-streaming calls."""

    def __init__(self) -> None:
        self.kwargs: dict[str, Any] = {}

    async def completion(self, prompt: str, **kwargs: Any) -> str:
        self.kwargs = kwargs
        return "ok"

    async def chat_completion(self, messages: list[dict[str, str]], **kwargs: Any) -> str:
        self.kwargs = kwargs
        return "ok"


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", TRANSPORTS)
async def test_generate_passes_temperature_and_seed(transport: str) -> None:
    client = _RecordingClient()
    if transport == "chat":
        await llm_mod.generate_chat(
            client,  # type: ignore[arg-type]
            [{"role": "user", "content": "p"}],
            temperature=0.3,
            seed=11,
        )
    else:
        await llm_mod.generate(client, "p", temperature=0.3, seed=11)  # type: ignore[arg-type]
    assert client.kwargs["temperature"] == 0.3
    assert client.kwargs["seed"] == 11


class _FailingClient:
    """Raises the configured error from both non-streaming calls."""

    def __init__(self, error: Exception) -> None:
        self.error = error

    async def completion(self, *_a: Any, **_k: Any) -> str:
        raise self.error

    async def chat_completion(self, *_a: Any, **_k: Any) -> str:
        raise self.error


async def _generate(transport: str, client: _FailingClient) -> str:
    if transport == "chat":
        return await llm_mod.generate_chat(
            client,  # type: ignore[arg-type]
            [{"role": "user", "content": "p"}],
        )
    return await llm_mod.generate(client, "p")  # type: ignore[arg-type]


def _model_failures() -> list[Exception]:
    return [
        InferenceError("inference 500", status=500, body="boom"),
        # A generation that outruns inference_timeout_s: it must not surface as an HTTP 500.
        httpx.ReadTimeout("timed out"),
    ]


def _unreachable_failures() -> list[Exception]:
    return [
        httpx.ConnectError("connection refused"),
        httpx.RemoteProtocolError("server disconnected"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", TRANSPORTS)
@pytest.mark.parametrize("error", _model_failures(), ids=lambda e: type(e).__name__)
async def test_generate_raises_when_the_model_fails(transport: str, error: Exception) -> None:
    """#318: the model was there but produced nothing usable. The endpoint reports it; as an
    empty answer the gateway would store it as the assistant's reply."""
    with pytest.raises(type(error)):
        await _generate(transport, _FailingClient(error))


def _llama_overflow(prompt_tokens: int = 9417, n_ctx: int = 8192) -> InferenceError:
    """The error the SDK raises for llama-server's reply to a prompt larger than its context."""
    body = (
        f'{{"error":{{"code":400,"message":"request ({prompt_tokens} tokens) exceeds the '
        f'available context size ({n_ctx} tokens), try increasing it",'
        f'"type":"exceed_context_size_error","n_prompt_tokens":{prompt_tokens},"n_ctx":{n_ctx}}}}}'
    )
    return InferenceError("inference 400", status=400, body=body)


def test_context_overflow_reads_llama_servers_counts() -> None:
    overflow = llm_mod.context_overflow(_llama_overflow(13201, 8192))
    assert overflow == llm_mod.ContextOverflow(prompt_tokens=13201, context_tokens=8192)


def test_context_overflow_without_counts() -> None:
    old_build = InferenceError(
        "inference 400",
        status=400,
        body='{"error":{"code":400,"message":"the request exceeds the available '
        'context size, try increasing it","type":"exceed_context_size_error"}}',
    )
    assert llm_mod.context_overflow(old_build) == llm_mod.ContextOverflow()


@pytest.mark.parametrize(
    "error",
    [
        InferenceError("inference 500", status=500, body="boom"),
        InferenceError("inference 400", status=400, body='{"error":{"message":"invalid grammar"}}'),
        # The phrase alone, with another status, is not an overflow.
        InferenceError("inference 500", status=500, body="exceed_context_size_error"),
        httpx.ReadTimeout("timed out"),
    ],
    ids=["500", "other-400", "500-with-phrase", "timeout"],
)
def test_context_overflow_ignores_other_errors(error: Exception) -> None:
    assert llm_mod.context_overflow(error) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", TRANSPORTS)
@pytest.mark.parametrize("error", _unreachable_failures(), ids=lambda e: type(e).__name__)
async def test_generate_raises_when_the_server_is_unreachable(
    transport: str, error: Exception
) -> None:
    """An unreachable server must reach the endpoint, which answers 503; as
    an empty answer the gateway would store it as the assistant's reply."""
    with pytest.raises(type(error)):
        await _generate(transport, _FailingClient(error))


# --- inference_model ----------------------------------------------------------------------


def _chat_reply() -> dict[str, Any]:
    return {"choices": [{"message": {"role": "assistant", "content": "ok"}}]}


def _recording_transport(seen: list[httpx.Request]) -> httpx.MockTransport:
    def _handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=_chat_reply())

    return httpx.MockTransport(_handle)


@pytest.mark.asyncio
@pytest.mark.parametrize(("model", "expected"), [("example-model", "example-model"), ("", None)])
async def test_load_client_passes_the_model_name(model: str, expected: str | None) -> None:
    client = llm_mod.load_client("http://127.0.0.1:8005", timeout=5.0, model=model)
    try:
        assert type(client) is AsyncInferenceClient
        assert client._model == expected  # sent as the request's "model" field by the SDK
    finally:
        await client.aclose()
