"""Bridge to the OpenAI-compatible inference server.

The fusion service loads no model itself. It talks HTTP to an inference server on the same
machine (``fusion.inference_url``) through :mod:`polder_sdk.inference_client`.

Public API
    ``load_client(url, timeout=..., model=...) -> AsyncInferenceClient``
        Build the HTTP client. Cheap; no I/O at construction time.
    ``async generate_chat(client, messages, ...) -> str``
        Non-streaming chat completion via ``/v1/chat/completions`` (``inference_mode: chat``,
        the default).
    ``generate_chat_stream(client, messages, ...) -> AsyncGenerator[str, None]``
        Streaming counterpart. Closing it with ``aclose()`` closes the upstream connection; an
        ``asyncio.Event`` stops it between chunks.
    ``async generate(client, prompt, ...) -> str`` and
    ``generate_stream(client, prompt, ...) -> AsyncGenerator[str, None]``
        The same over raw ``/v1/completions`` (``inference_mode: completion``).

All four take ``temperature``, ``seed`` and ``on_finish``. The endpoints pass
``fusion.temperature`` and ``fusion.seed``; the defaults here are the SDK's, for other callers.
A ``seed`` of ``None`` is not sent. ``on_finish`` receives the server's finish reason (#447); the
endpoints pass a :class:`FinishRecorder`, which keeps it as a :data:`FinishReason`, so an
answer cut off at ``max_tokens`` can say so.

Every failure propagates: an ``InferenceError`` (a non-2xx or malformed reply), a timeout, or an
unreachable server. The endpoints turn it into an error, never into an empty answer the gateway
would store as the assistant's reply (#318). ``context_overflow`` tells a request the server
refused because the prompt does not fit its context, so the endpoint can retry with less text.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import AsyncGenerator, AsyncIterator
from dataclasses import dataclass
from typing import Literal

from polder_sdk.inference_client import (
    DEFAULT_TEMPERATURE,
    AsyncInferenceClient,
    FinishCallback,
    InferenceError,
)

logger = logging.getLogger(__name__)

__all__ = [
    "AsyncInferenceClient",
    "ContextOverflow",
    "FinishReason",
    "FinishRecorder",
    "InferenceError",
    "context_overflow",
    "generate",
    "generate_chat",
    "generate_chat_stream",
    "generate_stream",
    "load_client",
]


def load_client(
    inference_url: str, timeout: float = 120.0, model: str = ""
) -> AsyncInferenceClient:
    """Construct a client for the inference server. Constant-time; no network I/O.

    ``model`` is sent as the request's ``model`` field; when empty, the field is omitted and
    the server answers with the model it has loaded.
    """
    logger.info("loading_inference_client", extra={"url": inference_url, "model": model})
    return AsyncInferenceClient(inference_url, timeout=timeout, model=model or None)


async def generate(
    client: AsyncInferenceClient,
    prompt: str,
    max_tokens: int = 1024,
    stop: list[str] | None = None,
    temperature: float = DEFAULT_TEMPERATURE,
    seed: int | None = None,
    on_finish: FinishCallback | None = None,
) -> str:
    """Run a non-streaming raw completion (``inference_mode: completion``).

    Raises what the client raises: ``InferenceError`` for a failed or malformed completion,
    ``httpx.ReadTimeout`` for a generation that outruns ``inference_timeout_s``, another
    ``httpx.TransportError`` for a server that is gone.
    """
    return await client.completion(
        prompt,
        max_tokens=max_tokens,
        temperature=temperature,
        stop=stop or None,
        seed=seed,
        on_finish=on_finish,
    )


async def generate_chat(
    client: AsyncInferenceClient,
    messages: list[dict[str, str]],
    max_tokens: int = 1024,
    stop: list[str] | None = None,
    temperature: float = DEFAULT_TEMPERATURE,
    seed: int | None = None,
    on_finish: FinishCallback | None = None,
) -> str:
    """Chat counterpart of :func:`generate` (``inference_mode: chat``), with the same errors.

    Only ``message.content`` is returned, so a reasoning trace the server reports as
    ``reasoning_content`` never reaches the user or the citation parser.
    """
    return await client.chat_completion(
        messages,
        max_tokens=max_tokens,
        temperature=temperature,
        stop=stop or None,
        seed=seed,
        on_finish=on_finish,
    )


#: Why the model stopped (#447): ``length`` when the answer reached ``max_tokens`` (or the end of
#: the context) and is cut off, ``stop`` when it ended by itself or at a stop string. Mirrors
#: ``FusionFinishReason`` in ``@polder-ai/shared-types``.
FinishReason = Literal["stop", "length"]


class FinishRecorder:
    """``on_finish`` callback that keeps the last finish reason the server reported.

    ``reason`` is None until the server reports one (an older server, or a stream that was
    cancelled before its last chunk). Any reason other than ``length`` counts as ``stop``: only
    ``length`` means the answer is cut off.
    """

    def __init__(self) -> None:
        self.reason: FinishReason | None = None

    def __call__(self, raw: str) -> None:
        self.reason = "length" if raw == "length" else "stop"


@dataclass(frozen=True)
class ContextOverflow:
    """The server refused a prompt that does not fit its context.

    ``prompt_tokens`` and ``context_tokens`` are the server's own counts when it reports them
    (llama-server does), else None.
    """

    prompt_tokens: int | None = None
    context_tokens: int | None = None


# llama-server: HTTP 400, {"error": {"type": "exceed_context_size_error", "message": "request
# (9417 tokens) exceeds the available context size (8192 tokens), ...", "n_prompt_tokens": 9417,
# "n_ctx": 8192}}; older builds say "the request exceeds the available context size". The other
# phrases are those of OpenAI-compatible servers such as vLLM.
_OVERFLOW = re.compile(
    r"exceed_context_size_error|exceeds the available context size|maximum context length"
    r"|context_length_exceeded",
    re.IGNORECASE,
)
_PROMPT_TOKENS = (
    re.compile(r'"n_prompt_tokens"\s*:\s*(\d+)'),
    re.compile(r"request \((\d+) tokens\) exceeds"),
)
_CONTEXT_TOKENS = (
    re.compile(r'"n_ctx"\s*:\s*(\d+)'),
    re.compile(r"available context size \((\d+) tokens\)"),
)


def _first_int(patterns: tuple[re.Pattern[str], ...], text: str) -> int | None:
    for pattern in patterns:
        if match := pattern.search(text):
            return int(match.group(1))
    return None


def context_overflow(exc: BaseException) -> ContextOverflow | None:
    """The overflow ``exc`` reports, or None when it is any other error.

    Only an ``InferenceError`` with HTTP status 400 qualifies. The SDK keeps the start of the
    server's error body in ``exc.body``, out of the message; the counts are read from there.
    """
    if not isinstance(exc, InferenceError) or exc.status != 400:
        return None
    text = exc.body
    if not _OVERFLOW.search(text):
        return None
    return ContextOverflow(
        prompt_tokens=_first_int(_PROMPT_TOKENS, text),
        context_tokens=_first_int(_CONTEXT_TOKENS, text),
    )


def generate_stream(
    client: AsyncInferenceClient,
    prompt: str,
    max_tokens: int = 1024,
    stop: list[str] | None = None,
    temperature: float = DEFAULT_TEMPERATURE,
    seed: int | None = None,
    cancel_event: asyncio.Event | None = None,
    on_finish: FinishCallback | None = None,
) -> AsyncGenerator[str, None]:
    """Stream a raw completion (``inference_mode: completion``).

    See :func:`_relay_stream` for the cancellation and timeout contract.
    """
    return _relay_stream(
        client.completion_stream(
            prompt,
            max_tokens=max_tokens,
            temperature=temperature,
            stop=stop or None,
            seed=seed,
            return_progress=True,
            on_finish=on_finish,
        ),
        cancel_event,
    )


def generate_chat_stream(
    client: AsyncInferenceClient,
    messages: list[dict[str, str]],
    max_tokens: int = 1024,
    stop: list[str] | None = None,
    temperature: float = DEFAULT_TEMPERATURE,
    seed: int | None = None,
    cancel_event: asyncio.Event | None = None,
    on_finish: FinishCallback | None = None,
) -> AsyncGenerator[str, None]:
    """Stream a chat completion (``inference_mode: chat``).

    See :func:`_relay_stream` for the cancellation and timeout contract.
    """
    return _relay_stream(
        client.chat_completion_stream(
            messages,
            max_tokens=max_tokens,
            temperature=temperature,
            stop=stop or None,
            seed=seed,
            return_progress=True,
            on_finish=on_finish,
        ),
        cancel_event,
    )


async def _relay_stream(
    inner: AsyncIterator[str],
    cancel_event: asyncio.Event | None,
) -> AsyncGenerator[str, None]:
    """Yield token strings from one of the inference server's streams.

    The ``finally`` block calls ``aclose()`` on the inner async generator, which propagates
    ``GeneratorExit`` through the ``async with self._client.stream(...)`` in
    ``AsyncInferenceClient``; that closes the httpx response and the TCP connection, the signal
    llama.cpp-server uses to abort in-flight generation. When its client disconnects, the
    endpoint therefore closes THIS relay with ``aclose()`` while it still holds its place at the
    model (:mod:`polder_fusion.queue`). ``cancel_event`` covers a consumer that keeps iterating:
    the relay stops at the next chunk.

    The explicit ``aclose()`` is what makes cancellation effective upstream. Without it the
    inner generator is only finalized when it is garbage-collected, which can leave the server
    generating for a client that is gone. Both transports share this one relay so neither can
    lose that guarantee.

    Both streams are opened with ``return_progress=True``. llama-server otherwise sends no
    byte until the first generated token, so ``inference_timeout_s`` (a per-read timeout)
    would have to cover the whole prompt processing, which for a prompt of several thousand
    tokens on a CPU-only machine can exceed two minutes. With progress chunks the timeout
    bounds the silence between chunks, not the prefill.
    """
    try:
        async for token in inner:
            if cancel_event is not None and cancel_event.is_set():
                break
            if token:
                yield token
    except InferenceError as exc:
        # The status only: the message carries the server's error body.
        logger.error("inference_stream_failed", extra={"status": exc.status})
        raise
    finally:
        # Force-close the inner stream so the upstream connection closes right now, not
        # whenever the garbage collector gets around to it. The SDK's streams are async
        # generators, typed as plain iterators.
        aclose = getattr(inner, "aclose", None)
        if aclose is not None:
            await aclose()
