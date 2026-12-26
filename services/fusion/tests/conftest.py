"""Shared pytest fixtures for the fusion service tests."""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator, Callable, Iterable, Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

import polder_fusion.app as fusion_app
from polder_fusion import queue as queue_mod


@pytest.fixture(autouse=True)
def _isolated_settings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Run every test against an empty platform config and no ``POLDER_FUSION_*`` variables.

    ``POLDER_LANGUAGE`` (the platform-wide language, which fusion follows) and the
    ``POLDER_ASSISTANT_*`` variables (the platform-wide persona) are removed too, and so is
    ``POLDER_PROFILE``: a machine's system profile can set fusion settings (#381).

    The startup probe retries are switched off: with them, every test of the unreachable path
    would sleep through the full backoff schedule. Tests of that setting delete the variable.
    """
    config = tmp_path / "polder.yaml"
    config.write_text("{}\n", encoding="utf-8")
    monkeypatch.setenv("POLDER_CONFIG", str(config))
    for name in list(os.environ):
        if name.startswith(("POLDER_FUSION_", "POLDER_ASSISTANT_")):
            monkeypatch.delenv(name)
    monkeypatch.delenv("POLDER_LANGUAGE", raising=False)
    monkeypatch.delenv("POLDER_PROFILE", raising=False)
    monkeypatch.setenv("POLDER_FUSION_STARTUP_PROBE_DELAYS_S", "[]")


@pytest.fixture(autouse=True)
def _no_local_llama_key(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """No llama-server key from this machine (#53).

    The inference client takes the key from ``POLDER_LLAMA_API_KEY``, else from the key file of
    the installed inference tiers, else from the run file of a Polder that runs on this machine.
    Every test starts without the variable, with a key file that does not exist, and with
    ``POLDER_DATA_DIR`` on a folder of its own (not created), so no test reads a real file. A test
    that sets one of these variables itself wins: this fixture runs first.
    """
    monkeypatch.delenv("POLDER_LLAMA_API_KEY", raising=False)
    monkeypatch.setenv("POLDER_LLAMA_API_KEY_FILE", str(tmp_path / "no-llama-key"))
    monkeypatch.setenv("POLDER_DATA_DIR", str(tmp_path / "polder-data"))


class StubInferenceClient:
    """In-process double for ``polder_sdk.inference_client.AsyncInferenceClient``.

    Mirrors the surface that ``llm.py`` and ``app.py`` rely on:

    * ``health()`` returns the configured boolean.
    * ``completion(prompt)`` / ``chat_completion(messages)`` return the configured text, or
      raise ``error`` when one is configured.
    * ``completion_stream`` / ``chat_completion_stream`` yield the configured tokens, with an
      optional ``await asyncio.sleep(per_token_delay_s)`` per token so cancellation tests can
      fire mid-stream. Each is a single generator level, so ``on_stream_close`` runs exactly
      when the caller closes the stream.
    * ``finish_reason``, when set, is reported to the ``on_finish`` callback the way the SDK
      reports the server's: after the text of a non-streaming reply, after the last token of a
      stream (#447).
    * ``aclose()`` is a no-op shutdown hook.

    ``calls`` records which transport method ran, so tests can assert the endpoint that
    ``fusion.inference_mode`` selects; ``call_kwargs`` records the keyword arguments of each call
    (``temperature``, ``seed``, ...).
    """

    def __init__(
        self,
        text: str = "According to [wiki-1] this is the policy.",
        *,
        healthy: bool = True,
        stream_tokens: Iterable[str] | None = None,
        per_token_delay_s: float = 0.0,
        error: Exception | None = None,
        on_stream_close: Callable[[], None] | None = None,
        finish_reason: str | None = None,
    ) -> None:
        self._text = text
        self._healthy = healthy
        self._stream_tokens = list(stream_tokens) if stream_tokens is not None else None
        self._per_token_delay_s = per_token_delay_s
        self._error = error
        self._on_stream_close = on_stream_close
        self._finish_reason = finish_reason
        self.calls: list[str] = []
        self.call_kwargs: list[dict[str, Any]] = []

    async def health(self) -> bool:
        return self._healthy

    async def completion(self, prompt: str, **kwargs: Any) -> str:
        self.calls.append("completion")
        self.call_kwargs.append(kwargs)
        if self._error is not None:
            raise self._error
        self._report_finish(kwargs)
        return self._text

    async def chat_completion(self, messages: list[dict[str, str]], **kwargs: Any) -> str:
        self.calls.append("chat_completion")
        self.call_kwargs.append(kwargs)
        if self._error is not None:
            raise self._error
        self._report_finish(kwargs)
        return self._text

    async def completion_stream(self, prompt: str, **kwargs: Any) -> AsyncIterator[str]:
        self.calls.append("completion_stream")
        self.call_kwargs.append(kwargs)
        try:
            for token in self._tokens():
                if self._per_token_delay_s > 0:
                    await asyncio.sleep(self._per_token_delay_s)
                yield token
            self._report_finish(kwargs)
        finally:
            if self._on_stream_close is not None:
                self._on_stream_close()

    async def chat_completion_stream(
        self, messages: list[dict[str, str]], **kwargs: Any
    ) -> AsyncIterator[str]:
        self.calls.append("chat_completion_stream")
        self.call_kwargs.append(kwargs)
        try:
            for token in self._tokens():
                if self._per_token_delay_s > 0:
                    await asyncio.sleep(self._per_token_delay_s)
                yield token
            self._report_finish(kwargs)
        finally:
            if self._on_stream_close is not None:
                self._on_stream_close()

    def _report_finish(self, kwargs: dict[str, Any]) -> None:
        on_finish = kwargs.get("on_finish")
        if self._finish_reason is not None and on_finish is not None:
            on_finish(self._finish_reason)

    def _tokens(self) -> list[str]:
        if self._stream_tokens is not None:
            return self._stream_tokens
        # Word-sized chunks of the canned text: enough for tests that just want > 1 token.
        return [t + " " for t in self._text.split()]

    async def aclose(self) -> None:
        return None


@pytest.fixture
def stub_cls() -> type[StubInferenceClient]:
    """The stub class, for tests that build their own instances."""
    return StubInferenceClient


@pytest.fixture
def make_client(monkeypatch: pytest.MonkeyPatch) -> Callable[..., TestClient]:
    """Factory: a ``TestClient`` whose inference client is ``stub``.

    Keyword arguments become ``POLDER_FUSION_<NAME>`` environment variables, for example
    ``make_client(stub, inference_mode="completion")``. Use the result as a context manager so
    the app's lifespan runs.
    """

    def _make(stub: Any, **env: str) -> TestClient:
        for name, value in env.items():
            monkeypatch.setenv(f"POLDER_FUSION_{name.upper()}", value)
        monkeypatch.setattr(fusion_app.llm_mod, "load_client", lambda *a, **k: stub)
        queue_mod.reset_for_tests()
        return TestClient(fusion_app.app)

    return _make


@pytest.fixture
def client_with_model(make_client: Callable[..., TestClient]) -> Iterator[TestClient]:
    """A ``TestClient`` whose inference server is healthy and returns a canned answer."""
    with make_client(StubInferenceClient()) as client:
        yield client
