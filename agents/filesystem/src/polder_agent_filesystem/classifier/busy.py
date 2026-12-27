"""Waiting for a classifier server that is busy (#300).

A 429 (too many requests) or 503 (Ollama's full queue, a llama-server that is still loading its
model) says nothing about the file: the server asks to come back later. Such an answer is not
counted as a failure on the file. The classifier waits as long as the server asks
(``Retry-After``) and tries again, a few times; the pipeline then leaves the file for its next run.
"""

from __future__ import annotations

import httpx

from polder_sdk.inference_client import InferenceError, parse_retry_after

#: HTTP statuses of a server that is there but cannot take the request now.
BUSY_STATUSES = frozenset({429, 503})

#: How often one file is sent to a busy server before the run gives up on the server.
MAX_BUSY_ATTEMPTS = 6

#: Longest wait a ``Retry-After`` gets, in seconds, whatever the server asks.
MAX_RETRY_AFTER_S = 120.0

#: Bounds of the wait without a ``Retry-After``, as the backends' own retries have.
_BACKOFF_MIN_S = 5.0
_BACKOFF_MAX_S = 60.0


def is_busy(error: BaseException) -> bool:
    """True when ``error`` is the answer of a server that is busy, for both backends."""
    if isinstance(error, InferenceError):
        return error.status in BUSY_STATUSES
    # ollama.ResponseError, by its attribute: importing ollama is deferred (see OllamaBackend).
    return getattr(error, "status_code", None) in BUSY_STATUSES


def is_retryable_at_once(error: BaseException) -> bool:
    """True when a backend may repeat the call itself: any error but a busy server."""
    return isinstance(error, Exception) and not is_busy(error)


def _asked_wait_s(error: BaseException) -> float | None:
    """The ``Retry-After`` of the answer behind ``error``, in seconds; None without one."""
    if isinstance(error, InferenceError):
        return error.retry_after_s
    # The Ollama client drops the headers, but raises its error while it handles httpx's.
    cause = error.__context__
    if isinstance(cause, httpx.HTTPStatusError):
        return parse_retry_after(cause.response.headers.get("Retry-After"))
    return None


def busy_wait_s(error: BaseException, attempt: int) -> float:
    """Seconds to wait after busy answer number ``attempt`` (from 1).

    What the server asked for, at most ``MAX_RETRY_AFTER_S``; without a usable value (none, or
    zero) an exponential backoff.
    """
    asked = _asked_wait_s(error)
    if asked:
        return min(asked, MAX_RETRY_AFTER_S)
    return min(max(2.0**attempt, _BACKOFF_MIN_S), _BACKOFF_MAX_S)
