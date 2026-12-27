"""Shared HTTP clients for llama.cpp-server inference endpoints.

Consumers (agents and services) talk to a llama.cpp-server process over HTTP
instead of loading the model in-process through the ``llama_cpp`` Python
bindings. A deployment can run several servers, for example one tier reachable
from fully offline agents and another tier with its own KV cache, so that cache
state is never shared between unrelated consumers. Each consumer is simply
pointed at the right base URL (``http://127.0.0.1:8080`` in the example below).

Wire format
    OpenAI-compatible ``/v1/chat/completions`` and ``/v1/completions`` (POST).
    llama.cpp-server implements both endpoints plus a health route. Streaming
    uses SSE.

Prefill progress
    llama-server sends the headers of a streaming response only once the first
    token is generated, so the client's read timeout bounds the whole prompt
    processing. On a CPU-only machine a prompt of a few thousand tokens can take
    minutes. The stream methods accept ``return_progress=True`` (a llama-server
    extension): the server then answers at once with a ``prompt_progress`` chunk
    and sends another one per processed batch of prompt tokens (2048 by
    default). On a CPU-only machine those events can be tens of seconds apart.
    The chunks carry no text and the parsers skip them; they keep the connection
    alive, so the timeout measures silence instead of prefill time.

Finish reason
    Every completion method takes an optional ``on_finish`` callback. It is called with the
    server's finish reason when the reply reports one: ``"length"`` when generation stopped at
    ``max_tokens`` (or at the end of the context), ``"stop"`` at the end of the answer or at a
    stop string. llama-server sends it as ``choices[0].finish_reason``, on the last chunk of a
    stream; its native ``stop_type`` and ``stopped_limit`` fields are read as a fallback. The
    return values stay plain text, so callers that do not pass the callback see no change.

Extra request fields
    ``chat_completion`` (sync and async) takes ``extra_body``: fields added to the request
    body, such as ``response_format`` for a schema-constrained answer or
    ``chat_template_kwargs``. A field the client sets itself (``messages``, ``max_tokens``,
    ``temperature``, ``stream``, ...) always wins over the same key in ``extra_body``.

Why a shared module
    Every consumer talks to the inference server the same way: same wire
    format, same error mapping, same streaming behavior. Keeping that in one
    place means a change to the server contract is made once.

Sync vs async
    Services built on FastAPI are async, while agents are mostly synchronous.
    We expose both ``InferenceClient`` and ``AsyncInferenceClient`` so each
    consumer picks the right ergonomics without paying for an event loop it
    does not need.

No proxies for a local server
    For a loopback base URL the clients a consumer does not pass in are built
    with ``trust_env=False``: ``HTTP_PROXY``/``HTTPS_PROXY``/``ALL_PROXY`` (and
    the system proxy settings httpx reads through them) are ignored. Prompts
    carry document text, and a request to the local server must never be handed
    to a proxy. A remote server the user opted in to is reached through the
    environment's proxy, as before.

API key
    run-all starts its llama-servers with a random API key per run and gives
    the services it starts that key in ``POLDER_LLAMA_API_KEY``. For a
    loopback base URL every request carries ``Authorization: Bearer <key>``,
    on an injected ``client`` too. With the variable unset (a program run-all
    did not start) the key comes from the key file of the installed inference
    tiers, else from run-all's owner-only run file, read once when the client
    is built; without any (a server started by hand without a key) no header
    is sent. The key never goes to a remote server. See
    ``polder_sdk.net.llama_auth_headers``.
"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from types import TracebackType
from typing import Any

import httpx

from polder_sdk.net import is_loopback_url, llama_auth_headers

# Default generation caps. The server enforces its own limits too, but
# consumers should not rely on the server enforcing them silently.
DEFAULT_MAX_TOKENS = 2048
DEFAULT_TEMPERATURE = 0.7
DEFAULT_TIMEOUT_S = 120.0
DEFAULT_HEALTH_TIMEOUT_S = 5.0


_DELAY_SECONDS = re.compile(r"[0-9]{1,9}")


def parse_retry_after(value: str | None, now: datetime | None = None) -> float | None:
    """The wait a ``Retry-After`` header asks for, in seconds; None without a readable one.

    The header holds whole seconds or an HTTP date (RFC 9110); a date in the past is 0. The value
    comes from the server, so a caller that sleeps on it sets its own upper limit.
    """
    text = (value or "").strip()
    if _DELAY_SECONDS.fullmatch(text):
        return float(text)
    try:
        at = parsedate_to_datetime(text)
        if at.tzinfo is None:  # "-0000": UTC, by RFC 5322.
            at = at.replace(tzinfo=UTC)
        return max(0.0, (at - (now or datetime.now(UTC))).total_seconds())
    except (ValueError, TypeError, OverflowError):
        return None


#: How much of an error reply :class:`InferenceError` keeps in ``body``.
_ERROR_BODY_CHARS = 400


class InferenceError(RuntimeError):
    """Raised when the inference server returns a non-2xx or unparseable
    response. Wraps the HTTP status so callers can distinguish 5xx from
    4xx if needed.

    ``body`` holds the start of the server's error reply. It can quote the
    prompt, so it stays out of ``str()`` and ``repr()`` and therefore out of
    log lines and tracebacks; read the attribute where the reply matters,
    such as to detect a context overflow, and never log it.

    ``retry_after_s`` is the wait the reply's ``Retry-After`` header asked for (a busy server's
    429 or 503), or None without one; see :func:`parse_retry_after`.

    A 401 says in ``str()`` what to do: a client reads the key once, so after
    the key changed Polder has to restart, and an account that may not read
    the installed tiers' key file sends none.
    """

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        body: str = "",
        retry_after_s: float | None = None,
    ) -> None:
        if status == 401:
            message += (
                " (the server refused the API key; restart Polder if the key changed, and "
                "check that this account may read the key file)"
            )
        super().__init__(message)
        self.status = status
        self.body = body
        self.retry_after_s = retry_after_s


def _payload(
    messages: list[dict[str, str]],
    *,
    max_tokens: int,
    temperature: float,
    stop: list[str] | None,
    stream: bool,
    return_progress: bool = False,
    seed: int | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": temperature,
        "stream": stream,
    }
    if stop:
        body["stop"] = stop
    if seed is not None:
        body["seed"] = seed
    if return_progress:
        body["return_progress"] = True
    return body


def _with_extra(body: dict[str, Any], extra_body: dict[str, Any] | None) -> dict[str, Any]:
    """``body`` plus the fields of ``extra_body``; a field of ``body`` wins over the same key."""
    if not extra_body:
        return body
    return {**extra_body, **body}


def _parse_sse_line(line: str) -> dict[str, Any] | None:
    """Parse a single SSE line into the JSON payload or None for keep-alive
    / done frames. llama.cpp-server emits ``data: {...}\\n`` per chunk and
    ``data: [DONE]`` to signal completion."""
    line = line.strip()
    if not line.startswith("data:"):
        return None
    payload = line[len("data:") :].strip()
    if not payload or payload == "[DONE]":
        return None
    try:
        parsed = json.loads(payload)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _delta_text(chunk: dict[str, Any]) -> str | None:
    """Extract the incremental token text from an OpenAI-format chunk."""
    choices = chunk.get("choices")
    if not isinstance(choices, list) or not choices:
        return None
    delta = choices[0].get("delta", {}) if isinstance(choices[0], dict) else {}
    text = delta.get("content")
    return text if isinstance(text, str) else None


def _chat_message_text(data: Any) -> str:
    """Extract ``choices[0].message.content`` from a chat completion body.

    Any other shape raises InferenceError, so a malformed server reply fails
    like every other inference error instead of as an AttributeError.
    """
    choices = data.get("choices") if isinstance(data, dict) else None
    if not isinstance(choices, list) or not choices:
        raise InferenceError("no choices in response")
    message = choices[0].get("message") if isinstance(choices[0], dict) else None
    text = message.get("content") if isinstance(message, dict) else None
    if not isinstance(text, str):
        raise InferenceError("missing message.content")
    return text


def _completion_payload(
    prompt: str,
    *,
    max_tokens: int,
    temperature: float,
    stop: list[str] | None,
    stream: bool,
    return_progress: bool = False,
    seed: int | None = None,
) -> dict[str, Any]:
    """Build the body for /v1/completions (raw text completion). Used by
    callers that assemble a single prompt string themselves rather than
    splitting it into chat messages."""
    body: dict[str, Any] = {
        "prompt": prompt,
        "max_tokens": max_tokens,
        "temperature": temperature,
        "stream": stream,
    }
    if stop:
        body["stop"] = stop
    if seed is not None:
        body["seed"] = seed
    if return_progress:
        body["return_progress"] = True
    return body


def _completion_text(chunk: dict[str, Any]) -> str | None:
    """Extract the incremental token text from a /v1/completions chunk
    (`choices[0].text`, distinct from the chat /v1/chat/completions
    `choices[0].delta.content`)."""
    choices = chunk.get("choices")
    if not isinstance(choices, list) or not choices:
        return None
    first = choices[0] if isinstance(choices[0], dict) else {}
    text = first.get("text")
    return text if isinstance(text, str) else None


#: Callback that receives the server's finish reason (see "Finish reason").
FinishCallback = Callable[[str], None]


def _finish_reason(data: Any) -> str | None:
    """The finish reason of a completion body or stream chunk, or None when it has none.

    ``choices[0].finish_reason`` (OpenAI format, both endpoints); else llama-server's native
    ``stop_type`` (``limit`` is ``length``, ``eos`` and ``word`` are ``stop``) or
    ``stopped_limit``. ``truncated`` is not read: it reports a prompt that was cut, not an
    answer.
    """
    if not isinstance(data, dict):
        return None
    choices = data.get("choices")
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        reason = choices[0].get("finish_reason")
        if isinstance(reason, str) and reason:
            return reason
    stop_type = data.get("stop_type")
    if stop_type == "limit" or data.get("stopped_limit") is True:
        return "length"
    if stop_type in ("eos", "word"):
        return "stop"
    return None


def _report_finish(data: Any, on_finish: FinishCallback | None) -> None:
    """Call ``on_finish`` with the finish reason of ``data`` when both are there."""
    if on_finish is None:
        return
    reason = _finish_reason(data)
    if reason is not None:
        on_finish(reason)


# --- Sync client ------------------------------------------------------------


class InferenceClient:
    """Synchronous client for llama.cpp-server's OpenAI-compatible API."""

    def __init__(
        self,
        base_url: str,
        timeout: float = DEFAULT_TIMEOUT_S,
        client: httpx.Client | None = None,
        *,
        model: str | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        # Servers that host several models (Ollama, LM Studio, vLLM) select one by name;
        # llama.cpp-server ignores the field. None or "" omits it.
        self._model = model or None
        self._timeout = timeout
        self._owns_client = client is None
        # No proxy for a local server (see "No proxies for a local server" above).
        self._client = client or httpx.Client(
            timeout=timeout, trust_env=not is_loopback_url(self._base_url)
        )
        # The local llama-server's API key, for a loopback base URL only (see "API key").
        self._headers = llama_auth_headers(self._base_url)

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def _named(self, body: dict[str, Any]) -> dict[str, Any]:
        """Add the configured model name unless the body already names one."""
        if self._model and "model" not in body:
            return {**body, "model": self._model}
        return body

    def __enter__(self) -> InferenceClient:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def health(self) -> bool:
        """True when the server reports ready. Never raises — used by
        consumers that want to fall back gracefully on a degraded server."""
        try:
            r = self._client.get(
                f"{self._base_url}/health",
                timeout=DEFAULT_HEALTH_TIMEOUT_S,
                headers=self._headers,
            )
            return r.status_code == 200
        except httpx.HTTPError:
            return False

    def chat_completion(
        self,
        messages: list[dict[str, str]],
        *,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        temperature: float = DEFAULT_TEMPERATURE,
        stop: list[str] | None = None,
        seed: int | None = None,
        on_finish: FinishCallback | None = None,
        extra_body: dict[str, Any] | None = None,
    ) -> str:
        """Run a non-streaming completion and return the full assistant
        message text. Raises InferenceError on non-2xx."""
        body = _with_extra(
            _payload(
                messages,
                max_tokens=max_tokens,
                temperature=temperature,
                stop=stop,
                seed=seed,
                stream=False,
            ),
            extra_body,
        )
        r = self._client.post(
            f"{self._base_url}/v1/chat/completions", json=self._named(body), headers=self._headers
        )
        if r.status_code >= 400:
            raise InferenceError(
                f"inference {r.status_code}",
                status=r.status_code,
                body=r.text[:_ERROR_BODY_CHARS],
                retry_after_s=parse_retry_after(r.headers.get("Retry-After")),
            )
        try:
            data = r.json()
        except json.JSONDecodeError as exc:
            raise InferenceError(f"invalid JSON: {exc}") from exc
        text = _chat_message_text(data)
        _report_finish(data, on_finish)
        return text

    def chat_completion_stream(
        self,
        messages: list[dict[str, str]],
        *,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        temperature: float = DEFAULT_TEMPERATURE,
        stop: list[str] | None = None,
        seed: int | None = None,
        return_progress: bool = False,
        on_finish: FinishCallback | None = None,
    ) -> Iterator[str]:
        """Yield incremental token text as the server emits it. Raises
        InferenceError on non-2xx after the connection is opened.
        ``return_progress``: see "Prefill progress" in the module docstring."""
        body = _payload(
            messages,
            max_tokens=max_tokens,
            temperature=temperature,
            stop=stop,
            seed=seed,
            stream=True,
            return_progress=return_progress,
        )
        with self._client.stream(
            "POST",
            f"{self._base_url}/v1/chat/completions",
            json=self._named(body),
            headers=self._headers,
        ) as r:
            if r.status_code >= 400:
                detail = r.read().decode("utf-8", errors="replace")
                raise InferenceError(
                    f"inference {r.status_code}",
                    status=r.status_code,
                    body=detail[:_ERROR_BODY_CHARS],
                    retry_after_s=parse_retry_after(r.headers.get("Retry-After")),
                )
            for line in r.iter_lines():
                if not line:
                    continue
                chunk = _parse_sse_line(line)
                if chunk is None:
                    continue
                _report_finish(chunk, on_finish)
                text = _delta_text(chunk)
                if text:
                    yield text

    def completion(
        self,
        prompt: str,
        *,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        temperature: float = DEFAULT_TEMPERATURE,
        stop: list[str] | None = None,
        seed: int | None = None,
        on_finish: FinishCallback | None = None,
    ) -> str:
        """Raw /v1/completions (single prompt string). Used by callers
        that build their own structured prompt envelope and don't want
        the chat-messages overhead."""
        body = _completion_payload(
            prompt,
            max_tokens=max_tokens,
            temperature=temperature,
            stop=stop,
            seed=seed,
            stream=False,
        )
        r = self._client.post(
            f"{self._base_url}/v1/completions", json=self._named(body), headers=self._headers
        )
        if r.status_code >= 400:
            raise InferenceError(
                f"inference {r.status_code}",
                status=r.status_code,
                body=r.text[:_ERROR_BODY_CHARS],
                retry_after_s=parse_retry_after(r.headers.get("Retry-After")),
            )
        try:
            data = r.json()
        except json.JSONDecodeError as exc:
            raise InferenceError(f"invalid JSON: {exc}") from exc
        choices = data.get("choices") or []
        if not choices:
            raise InferenceError("no choices in response")
        text = choices[0].get("text") if isinstance(choices[0], dict) else None
        if not isinstance(text, str):
            raise InferenceError("missing choices[0].text")
        _report_finish(data, on_finish)
        return text

    def completion_stream(
        self,
        prompt: str,
        *,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        temperature: float = DEFAULT_TEMPERATURE,
        stop: list[str] | None = None,
        seed: int | None = None,
        return_progress: bool = False,
        on_finish: FinishCallback | None = None,
    ) -> Iterator[str]:
        """Streaming counterpart of completion()."""
        body = _completion_payload(
            prompt,
            max_tokens=max_tokens,
            temperature=temperature,
            stop=stop,
            seed=seed,
            stream=True,
            return_progress=return_progress,
        )
        with self._client.stream(
            "POST",
            f"{self._base_url}/v1/completions",
            json=self._named(body),
            headers=self._headers,
        ) as r:
            if r.status_code >= 400:
                detail = r.read().decode("utf-8", errors="replace")
                raise InferenceError(
                    f"inference {r.status_code}",
                    status=r.status_code,
                    body=detail[:_ERROR_BODY_CHARS],
                    retry_after_s=parse_retry_after(r.headers.get("Retry-After")),
                )
            for line in r.iter_lines():
                if not line:
                    continue
                chunk = _parse_sse_line(line)
                if chunk is None:
                    continue
                _report_finish(chunk, on_finish)
                text = _completion_text(chunk)
                if text:
                    yield text


# --- Async client -----------------------------------------------------------


class AsyncInferenceClient:
    """Async counterpart for asyncio consumers such as FastAPI services."""

    def __init__(
        self,
        base_url: str,
        timeout: float = DEFAULT_TIMEOUT_S,
        client: httpx.AsyncClient | None = None,
        *,
        model: str | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        # Servers that host several models (Ollama, LM Studio, vLLM) select one by name;
        # llama.cpp-server ignores the field. None or "" omits it.
        self._model = model or None
        self._timeout = timeout
        self._owns_client = client is None
        # No proxy for a local server (see "No proxies for a local server" above).
        self._client = client or httpx.AsyncClient(
            timeout=timeout, trust_env=not is_loopback_url(self._base_url)
        )
        # The local llama-server's API key, for a loopback base URL only (see "API key").
        self._headers = llama_auth_headers(self._base_url)

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    def _named(self, body: dict[str, Any]) -> dict[str, Any]:
        """Add the configured model name unless the body already names one."""
        if self._model and "model" not in body:
            return {**body, "model": self._model}
        return body

    async def __aenter__(self) -> AsyncInferenceClient:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def health(self) -> bool:
        try:
            r = await self._client.get(
                f"{self._base_url}/health",
                timeout=DEFAULT_HEALTH_TIMEOUT_S,
                headers=self._headers,
            )
            return r.status_code == 200
        except httpx.HTTPError:
            return False

    async def chat_completion(
        self,
        messages: list[dict[str, str]],
        *,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        temperature: float = DEFAULT_TEMPERATURE,
        stop: list[str] | None = None,
        seed: int | None = None,
        on_finish: FinishCallback | None = None,
        extra_body: dict[str, Any] | None = None,
    ) -> str:
        body = _with_extra(
            _payload(
                messages,
                max_tokens=max_tokens,
                temperature=temperature,
                stop=stop,
                seed=seed,
                stream=False,
            ),
            extra_body,
        )
        r = await self._client.post(
            f"{self._base_url}/v1/chat/completions", json=self._named(body), headers=self._headers
        )
        if r.status_code >= 400:
            raise InferenceError(
                f"inference {r.status_code}",
                status=r.status_code,
                body=r.text[:_ERROR_BODY_CHARS],
                retry_after_s=parse_retry_after(r.headers.get("Retry-After")),
            )
        try:
            data = r.json()
        except json.JSONDecodeError as exc:
            raise InferenceError(f"invalid JSON: {exc}") from exc
        text = _chat_message_text(data)
        _report_finish(data, on_finish)
        return text

    async def chat_completion_stream(
        self,
        messages: list[dict[str, str]],
        *,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        temperature: float = DEFAULT_TEMPERATURE,
        stop: list[str] | None = None,
        seed: int | None = None,
        return_progress: bool = False,
        on_finish: FinishCallback | None = None,
    ) -> AsyncIterator[str]:
        body = _payload(
            messages,
            max_tokens=max_tokens,
            temperature=temperature,
            stop=stop,
            seed=seed,
            stream=True,
            return_progress=return_progress,
        )
        async with self._client.stream(
            "POST",
            f"{self._base_url}/v1/chat/completions",
            json=self._named(body),
            headers=self._headers,
        ) as r:
            if r.status_code >= 400:
                detail = (await r.aread()).decode("utf-8", errors="replace")
                raise InferenceError(
                    f"inference {r.status_code}",
                    status=r.status_code,
                    body=detail[:_ERROR_BODY_CHARS],
                    retry_after_s=parse_retry_after(r.headers.get("Retry-After")),
                )
            async for line in r.aiter_lines():
                if not line:
                    continue
                chunk = _parse_sse_line(line)
                if chunk is None:
                    continue
                _report_finish(chunk, on_finish)
                text = _delta_text(chunk)
                if text:
                    yield text

    async def completion(
        self,
        prompt: str,
        *,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        temperature: float = DEFAULT_TEMPERATURE,
        stop: list[str] | None = None,
        seed: int | None = None,
        on_finish: FinishCallback | None = None,
    ) -> str:
        """Raw /v1/completions (single prompt string)."""
        body = _completion_payload(
            prompt,
            max_tokens=max_tokens,
            temperature=temperature,
            stop=stop,
            seed=seed,
            stream=False,
        )
        r = await self._client.post(
            f"{self._base_url}/v1/completions", json=self._named(body), headers=self._headers
        )
        if r.status_code >= 400:
            raise InferenceError(
                f"inference {r.status_code}",
                status=r.status_code,
                body=r.text[:_ERROR_BODY_CHARS],
                retry_after_s=parse_retry_after(r.headers.get("Retry-After")),
            )
        try:
            data = r.json()
        except json.JSONDecodeError as exc:
            raise InferenceError(f"invalid JSON: {exc}") from exc
        choices = data.get("choices") or []
        if not choices:
            raise InferenceError("no choices in response")
        text = choices[0].get("text") if isinstance(choices[0], dict) else None
        if not isinstance(text, str):
            raise InferenceError("missing choices[0].text")
        _report_finish(data, on_finish)
        return text

    async def completion_stream(
        self,
        prompt: str,
        *,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        temperature: float = DEFAULT_TEMPERATURE,
        stop: list[str] | None = None,
        seed: int | None = None,
        return_progress: bool = False,
        on_finish: FinishCallback | None = None,
    ) -> AsyncIterator[str]:
        """Streaming counterpart of completion()."""
        body = _completion_payload(
            prompt,
            max_tokens=max_tokens,
            temperature=temperature,
            stop=stop,
            seed=seed,
            stream=True,
            return_progress=return_progress,
        )
        async with self._client.stream(
            "POST",
            f"{self._base_url}/v1/completions",
            json=self._named(body),
            headers=self._headers,
        ) as r:
            if r.status_code >= 400:
                detail = (await r.aread()).decode("utf-8", errors="replace")
                raise InferenceError(
                    f"inference {r.status_code}",
                    status=r.status_code,
                    body=detail[:_ERROR_BODY_CHARS],
                    retry_after_s=parse_retry_after(r.headers.get("Retry-After")),
                )
            async for line in r.aiter_lines():
                if not line:
                    continue
                chunk = _parse_sse_line(line)
                if chunk is None:
                    continue
                _report_finish(chunk, on_finish)
                text = _completion_text(chunk)
                if text:
                    yield text


@contextmanager
def open_client(base_url: str, timeout: float = DEFAULT_TIMEOUT_S) -> Iterator[InferenceClient]:
    """Convenience CM for the sync client. Use with::

    with open_client("http://127.0.0.1:8080") as client:
        answer = client.chat_completion(messages)
    """
    client = InferenceClient(base_url, timeout=timeout)
    try:
        yield client
    finally:
        client.close()
