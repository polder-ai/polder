"""The OpenAI classifier backend sends the local llama-server API key (#53).

run-all starts its llama-servers with a random key and gives the agent that key in
``POLDER_LLAMA_API_KEY``. llama-server asks for it on every route but ``/health``, the
``GET /v1/models`` lookup the backend makes on start included. A remote server
(``192.0.2.10``, RFC 5737, with ``openai_allow_remote``) never gets it.

HTTP is mocked with pytest-httpx; no server, no model.
"""

from __future__ import annotations

from typing import Any

import pytest
from pytest_httpx import HTTPXMock

from polder_agent_filesystem.classifier.openai_backend import OpenAIBackend
from polder_agent_filesystem.config import ClassifierConfig
from polder_sdk.net import ENV_LLAMA_API_KEY

KEY = "test-key-not-a-secret"
LOCAL = "http://127.0.0.1:8005"
REMOTE = "http://192.0.2.10:8005"
GGUF = "Qwen3.5-4B-Q4_K_M.gguf"
KEYS = ["FINANCE", "LEGAL", "GENERAL"]


def _config(base_url: str) -> ClassifierConfig:
    return ClassifierConfig(
        backend="openai",
        model="test-model",
        structured_output=True,
        openai_base_url=base_url,
        openai_allow_remote=True,
    )


def _models() -> dict[str, Any]:
    return {"object": "list", "data": [{"id": GGUF, "object": "model"}]}


def _completion() -> dict[str, Any]:
    content = '{"domain": "LEGAL", "confidence": 0.9}'
    return {"choices": [{"index": 0, "message": {"role": "assistant", "content": content}}]}


@pytest.fixture(autouse=True)
def _key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV_LLAMA_API_KEY, KEY)


def test_the_models_lookup_and_the_classification_carry_the_key(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(url=f"{LOCAL}/v1/models", json=_models())
    httpx_mock.add_response(url=f"{LOCAL}/v1/chat/completions", json=_completion())

    backend = OpenAIBackend(_config(LOCAL), KEYS)
    backend.classify("synthetic system prompt", "synthetic excerpt")

    assert backend.model_name == GGUF
    requests = httpx_mock.get_requests()
    assert [r.url.path for r in requests] == ["/v1/models", "/v1/chat/completions"]
    assert [r.headers.get("Authorization") for r in requests] == [f"Bearer {KEY}"] * 2


def test_a_remote_server_never_gets_the_key(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(url=f"{REMOTE}/v1/models", json=_models())
    httpx_mock.add_response(url=f"{REMOTE}/v1/chat/completions", json=_completion())

    backend = OpenAIBackend(_config(REMOTE), KEYS)
    backend.classify("synthetic system prompt", "synthetic excerpt")

    requests = httpx_mock.get_requests()
    assert len(requests) == 2
    assert all("Authorization" not in r.headers for r in requests)
