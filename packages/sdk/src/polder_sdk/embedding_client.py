"""Shared HTTP client for a llama.cpp embedding server.

One shared embedding process (llama.cpp-server running an F16 bge-m3 GGUF) can
serve query encoding for several agents, instead of each agent loading its own
sentence-transformers copy (roughly 2.3 GB at fp32 each). That matters on
memory-constrained machines. Corpus embedding at ingest time can keep using
sentence-transformers.

Wire format
    OpenAI-compatible POST /v1/embeddings. llama.cpp-server implements this
    endpoint (plus GET /health) when started with `--embedding`. The
    OAI-compatible route returns L2-normalized vectors; normalization is fixed
    server-side. Consumers that need sentence-transformers
    `normalize_embeddings=True` semantics re-normalize defensively, which is
    idempotent on already-normalized vectors.

Truncation
    llama.cpp-server truncates nothing below its `--ctx-size`;
    sentence-transformers truncates at `model.max_seq_length` TOKENS. Callers
    that must reproduce a sentence-transformers vector for text longer than
    that window have to cut the text themselves; see TokenWindowTruncator.

Why stdlib-only
    This module may be imported by agents that run in their own virtual
    environments. Keeping it free of third-party imports (no httpx, no numpy,
    no transformers) means it can never break a consumer on a missing
    dependency. TokenWindowTruncator therefore duck-types the tokenizer it is
    handed instead of importing one.

Usage
    from polder_sdk.embedding_client import EmbeddingClient, EmbeddingServiceError

    client = EmbeddingClient("http://127.0.0.1:8010")
    if client.is_healthy():
        vectors = client.encode(["query one", "query two"])
"""

from __future__ import annotations

import contextlib
import json
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Any

from polder_sdk.net import direct_opener, is_loopback_url, llama_auth_headers

DEFAULT_TIMEOUT_S = 30.0
DEFAULT_HEALTH_TIMEOUT_S = 5.0
# How often TokenWindowTruncator may shave one more token off when a
# decode->encode round trip lands one token over the window (see below).
DEFAULT_TRUNCATE_PASSES = 4
# Informational only — llama.cpp-server serves whatever GGUF it was started
# with regardless of the requested model name.
DEFAULT_MODEL_NAME = "bge-m3"


class EmbeddingServiceError(RuntimeError):
    """Raised when the embedding-server is unreachable or returns a non-2xx,
    unparseable, or incomplete response. Wraps the HTTP status so callers can
    distinguish 5xx from 4xx if needed."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class EmbeddingClient:
    """Synchronous stdlib-only client for llama.cpp-server's /v1/embeddings.

    `opener` exists for unit tests: it replaces the default opener and
    must accept (request, timeout=...) and return a context manager whose
    value has .read() and .status. For a loopback base URL the default ignores
    proxy settings (polder_sdk.net.direct_opener): the texts to embed never go
    to a proxy. A remote server is reached through the environment's proxy.

    For a loopback base URL every request but /health (which needs none)
    carries the local llama-server's API key from POLDER_LLAMA_API_KEY, or else
    from the installed inference tiers' key file or run-all's owner-only run file
    (polder_sdk.net.llama_auth_headers, read once here), as an unredirected
    header: a redirect does not carry it on. A remote server never gets it.
    """

    def __init__(
        self,
        base_url: str,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        *,
        model: str = DEFAULT_MODEL_NAME,
        opener: Callable[..., Any] | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._timeout_s = timeout_s
        self._model = model
        if opener is None:
            opener = direct_opener().open if is_loopback_url(base_url) else urllib.request.urlopen
        self._opener = opener
        self._auth_headers = llama_auth_headers(self._base_url)

    @property
    def base_url(self) -> str:
        return self._base_url

    def _authorized(self, req: urllib.request.Request) -> urllib.request.Request:
        """``req`` with the local llama-server's API key, if any (never on a redirect)."""
        for name, value in self._auth_headers.items():
            req.add_unredirected_header(name, value)
        return req

    def is_healthy(self) -> bool:
        """True when GET /health returns 200. Never raises — used by
        consumers that decide once, at first use, whether to route query
        encoding over HTTP or fall back to the local model."""
        req = urllib.request.Request(f"{self._base_url}/health", method="GET")
        try:
            with self._opener(req, timeout=DEFAULT_HEALTH_TIMEOUT_S) as resp:
                return int(getattr(resp, "status", 0)) == 200
        except Exception:  # a health probe must never raise
            return False

    def encode(self, texts: list[str]) -> list[list[float]]:
        """Embed `texts` via POST /v1/embeddings and return one vector per
        input text, in input order.

        Raises EmbeddingServiceError on transport errors, non-2xx responses,
        unparseable JSON, or a response that does not contain exactly one
        embedding per input text.
        """
        if not texts:
            return []
        body = json.dumps({"model": self._model, "input": texts}).encode("utf-8")
        req = self._authorized(
            urllib.request.Request(
                f"{self._base_url}/v1/embeddings",
                data=body,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
        )
        try:
            with self._opener(req, timeout=self._timeout_s) as resp:
                status = int(getattr(resp, "status", 200))
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            detail = ""
            # Body already consumed or closed: keep the empty detail.
            with contextlib.suppress(OSError):  # pragma: no cover
                detail = exc.read().decode("utf-8", errors="replace")[:400]
            raise EmbeddingServiceError(
                f"embedding-server {exc.code}: {detail}",
                status=exc.code,
            ) from exc
        except OSError as exc:
            # URLError (incl. connection refused) and socket timeouts are all
            # OSError subclasses on Python 3.10+.
            raise EmbeddingServiceError(f"embedding-server unreachable: {exc}") from exc

        if status >= 400:
            raise EmbeddingServiceError(
                f"embedding-server {status}: {raw[:400]!r}",
                status=status,
            )
        try:
            payload = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise EmbeddingServiceError(f"invalid JSON from embedding-server: {exc}") from exc
        return _extract_vectors(payload, expected=len(texts))


class TokenWindowTruncator:
    """Cut text on the exact token boundary sentence-transformers would use.

    Why this exists
        The local path (``SentenceTransformer`` with ``model.max_seq_length =
        N``) truncates at N *tokens*, special tokens included. llama.cpp-server
        does not: it embeds everything that fits in its ``--ctx-size``.
        A short query is identical on both paths because neither truncates. A
        corpus chunk of ~600 tokens is not: the local model only ever saw the
        first N tokens while the server pooled over all 600, and the resulting
        vectors differ by far more than the f16-vs-f32 noise floor. Clipping on
        a character estimate (``max_seq_length * 4``) does not fix that — it
        just moves the boundary somewhere else.

    What it does
        Encode with the model's own tokenizer, keep the first ``max_tokens``
        tokens, decode back to text and let the caller send *that*. The server
        re-tokenizes it and re-adds its specials, landing on the same window.
        Text that already fits is returned unchanged (byte-identical), so short
        queries are never altered.

    Tokenizer contract
        Duck-typed on the HuggingFace signature so this module stays
        third-party-import-free and is testable with a fake:

            encode(text, add_special_tokens=bool, truncation=bool,
                   max_length=int | None) -> list[int]
            decode(ids, skip_special_tokens=bool) -> str
    """

    def __init__(
        self,
        tokenizer: Any,
        max_tokens: int,
        *,
        max_passes: int = DEFAULT_TRUNCATE_PASSES,
    ) -> None:
        if int(max_tokens) < 2:
            raise ValueError(f"max_tokens must leave room for the special tokens, got {max_tokens}")
        self._tokenizer = tokenizer
        self._max_tokens = int(max_tokens)
        self._max_passes = max(1, int(max_passes))

    @property
    def max_tokens(self) -> int:
        return self._max_tokens

    def _length(self, text: str) -> int:
        """Token count of `text` as the server will see it (specials included)."""
        return len(self._tokenizer.encode(text, add_special_tokens=True))

    def __call__(self, text: str) -> str:
        if not text or self._length(text) <= self._max_tokens:
            return text

        budget = self._max_tokens
        candidate: str = text
        for _ in range(self._max_passes):
            ids = self._tokenizer.encode(
                text,
                add_special_tokens=True,
                truncation=True,
                max_length=budget,
            )
            candidate = self._tokenizer.decode(ids, skip_special_tokens=True)
            if self._length(candidate) <= self._max_tokens:
                return candidate
            # A sentencepiece decode->encode round trip can gain a token where
            # the cut fell inside a word; hand one token back and retry.
            budget -= 1
            if budget < 2:
                break
        return candidate


def _extract_vectors(payload: Any, *, expected: int) -> list[list[float]]:
    """Pull the vectors out of an OpenAI-format embeddings response.

    The `data` items are re-ordered by their `index` field so the output
    always matches the input order, even if the server responds out of order.
    """
    if not isinstance(payload, dict):
        raise EmbeddingServiceError("embedding response is not a JSON object")
    data = payload.get("data")
    if not isinstance(data, list) or len(data) != expected:
        got = len(data) if isinstance(data, list) else "none"
        raise EmbeddingServiceError(f"embedding count mismatch: expected {expected}, got {got}")

    ordered: list[list[float] | None] = [None] * expected
    for fallback_pos, item in enumerate(data):
        if not isinstance(item, dict):
            raise EmbeddingServiceError("embedding item is not a JSON object")
        vector = item.get("embedding")
        if not isinstance(vector, list) or not vector:
            raise EmbeddingServiceError("embedding item misses a non-empty `embedding`")
        index = item.get("index", fallback_pos)
        if not isinstance(index, int) or not (0 <= index < expected):
            raise EmbeddingServiceError(f"embedding item has invalid index {index!r}")
        if ordered[index] is not None:
            raise EmbeddingServiceError(f"duplicate embedding index {index}")
        try:
            ordered[index] = [float(v) for v in vector]
        except (TypeError, ValueError) as exc:
            raise EmbeddingServiceError(f"non-numeric embedding value: {exc}") from exc

    # len(data) == expected and indices are unique+in-range, so no None left.
    return [vec for vec in ordered if vec is not None]
