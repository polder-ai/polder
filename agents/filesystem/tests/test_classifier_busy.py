"""Telling a busy classifier server from a failing one, for both backends (#300).

The Ollama backend runs on the real ollama client, or without that extra (as in CI) on a stand-in
that raises as it does; the other on the shared inference client. Only HTTP is mocked.
What a run does with a busy server is in test_classifier_outage.
"""

from __future__ import annotations

import importlib.util
import re
import sys
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from pytest_httpx import HTTPXMock

from polder_agent_filesystem.classifier.busy import busy_wait_s, is_busy
from polder_agent_filesystem.classifier.ollama_backend import OllamaBackend
from polder_agent_filesystem.classifier.openai_backend import OpenAIBackend
from polder_agent_filesystem.config import ClassifierConfig
from polder_sdk.inference_client import InferenceError

OLLAMA = "http://127.0.0.1:11434"
OPENAI = "http://127.0.0.1:8005"


class _ResponseError(Exception):
    """``ollama.ResponseError``: the text and the status, without the headers."""

    def __init__(self, error: str, status_code: int) -> None:
        super().__init__(error)
        self.status_code = status_code


class _OllamaClient:
    """``ollama.Client`` as far as a failing chat goes: it raises while it handles httpx's error."""

    def __init__(self, host: str, trust_env: bool = True) -> None:
        self._client = httpx.Client(base_url=host, trust_env=trust_env)

    def chat(self, **body: Any) -> None:
        try:
            self._client.post("/api/chat", json=body).raise_for_status()
        except httpx.HTTPStatusError as e:
            raise _ResponseError(e.response.text, e.response.status_code) from None


@pytest.fixture(autouse=True)
def _ollama_client(monkeypatch: pytest.MonkeyPatch) -> None:
    if importlib.util.find_spec("ollama") is None:
        monkeypatch.setitem(sys.modules, "ollama", SimpleNamespace(Client=_OllamaClient))


def _failure(httpx_mock: HTTPXMock, backend: str, **response: Any) -> Exception:
    """What ``classify`` raises for this answer; one request only, so no wait of its own."""
    if backend == "ollama":
        url = f"{OLLAMA}/api/chat"
        classifier: Any = OllamaBackend(ClassifierConfig(ollama_host=OLLAMA))
    else:
        url = f"{OPENAI}/v1/chat/completions"
        httpx_mock.add_response(url=re.compile(r".*/v1/models"), status_code=404)
        classifier = OpenAIBackend(ClassifierConfig(backend="openai", openai_base_url=OPENAI))
    httpx_mock.add_response(url=url, **response)
    with pytest.raises(Exception) as excinfo:  # noqa: PT011 - the type differs per backend
        classifier.classify("system", "user")
    assert len(httpx_mock.get_requests(url=url)) == 1
    return excinfo.value


@pytest.mark.parametrize("backend", ["ollama", "openai"])
@pytest.mark.parametrize("status", [429, 503])
def test_a_busy_answer_is_raised_at_once_with_its_retry_after(
    httpx_mock: HTTPXMock, backend: str, status: int
) -> None:
    error = _failure(
        httpx_mock, backend, status_code=status, headers={"Retry-After": "45"}, text="busy"
    )
    assert is_busy(error)
    assert busy_wait_s(error, 1) == 45.0


@pytest.mark.parametrize("backend", ["ollama", "openai"])
def test_without_a_retry_after_the_wait_grows(httpx_mock: HTTPXMock, backend: str) -> None:
    error = _failure(httpx_mock, backend, status_code=503, json={"error": "server busy"})
    assert [busy_wait_s(error, n) for n in range(1, 8)] == [5, 5, 8, 16, 32, 60, 60]


@pytest.mark.parametrize(("asked", "wait"), [(3600.0, 120.0), (1.0, 1.0), (0.0, 5.0)])
def test_the_wait_is_capped_and_never_zero(asked: float, wait: float) -> None:
    assert busy_wait_s(InferenceError("busy", status=429, retry_after_s=asked), 1) == wait


@pytest.mark.parametrize(
    "error",
    [
        InferenceError("inference 500", status=500),
        InferenceError("no choices in response"),
        httpx.ConnectError("refused"),
        ValueError("LLM returned invalid JSON (3 characters)"),
    ],
)
def test_other_failures_are_not_busy(error: Exception) -> None:
    assert not is_busy(error)


def test_an_empty_taxonomy_keeps_the_schema_without_the_enum() -> None:
    config = ClassifierConfig(structured_output=True)
    full: Any = OllamaBackend._build_format(config, ["LEGAL"])
    empty: Any = OllamaBackend._build_format(config, [])

    assert empty["properties"]["domain"] == {"type": "string"}
    assert full["properties"].pop("domain") == {"type": "string", "enum": ["LEGAL"]}
    empty["properties"].pop("domain")
    assert empty == full
