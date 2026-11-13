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

All four take ``temperature`` and ``seed``. The endpoints pass ``fusion.temperature`` and
``fusion.seed``; the defaults here are the SDK's, for other callers. A ``seed`` of ``None`` is
not sent.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncGenerator, AsyncIterator

import httpx

from polder_sdk.inference_client import DEFAULT_TEMPERATURE, AsyncInferenceClient, InferenceError

logger = logging.getLogger(__name__)

__all__ = [
    "AsyncInferenceClient",
    "InferenceError",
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
) -> str:
    """Run a non-streaming raw completion (``inference_mode: completion``).

    When the model was reachable but produced nothing usable, return an empty string: the
    citation pipeline then produces an empty answer and the endpoint a normal 200 without
    citations. That covers a failed or malformed completion (``InferenceError``) and a
    generation that outruns ``inference_timeout_s`` (``httpx.ReadTimeout``). Any other
    transport error means the server is gone; it propagates, and the endpoint answers 503 as
    for a server that was unreachable at startup.
    """
    try:
        return await client.completion(
            prompt, max_tokens=max_tokens, temperature=temperature, stop=stop or None, seed=seed
        )
    except (InferenceError, httpx.ReadTimeout) as exc:
        logger.error(
            "inference_failed",
            extra={"error": str(exc), "error_type": type(exc).__name__},
        )
        return ""


async def generate_chat(
    client: AsyncInferenceClient,
    messages: list[dict[str, str]],
    max_tokens: int = 1024,
    stop: list[str] | None = None,
    temperature: float = DEFAULT_TEMPERATURE,
    seed: int | None = None,
) -> str:
    """Chat counterpart of :func:`generate` (``inference_mode: chat``).

    Same failure contract: a failed, malformed, or timed-out completion yields an empty
    answer; an unreachable server raises. Only ``message.content`` is returned, so a reasoning
    trace the server reports as ``reasoning_content`` never reaches the user or the citation
    parser.
    """
    try:
        return await client.chat_completion(
            messages,
            max_tokens=max_tokens,
            temperature=temperature,
            stop=stop or None,
            seed=seed,
        )
    except (InferenceError, httpx.ReadTimeout) as exc:
        logger.error(
            "inference_failed",
            extra={"error": str(exc), "error_type": type(exc).__name__},
        )
        return ""


def generate_stream(
    client: AsyncInferenceClient,
    prompt: str,
    max_tokens: int = 1024,
    stop: list[str] | None = None,
    temperature: float = DEFAULT_TEMPERATURE,
    seed: int | None = None,
    cancel_event: asyncio.Event | None = None,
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
    endpoint therefore closes THIS relay with ``aclose()`` while it still holds the synthesis
    lock. ``cancel_event`` covers a consumer that keeps iterating: the relay stops at the next
    chunk.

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
        logger.error("inference_stream_failed", extra={"error": str(exc)})
        raise
    finally:
        # Force-close the inner stream so the upstream connection closes right now, not
        # whenever the garbage collector gets around to it. The SDK's streams are async
        # generators, typed as plain iterators.
        aclose = getattr(inner, "aclose", None)
        if aclose is not None:
            await aclose()
