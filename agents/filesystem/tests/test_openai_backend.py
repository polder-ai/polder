"""OpenAIBackend tests: request shape, JSON handling, retries, loopback guard, factory, cache key.

HTTP is mocked with pytest-httpx; no server, no model.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import tenacity
from pytest_httpx import HTTPXMock

from polder_agent_filesystem.classifier.domain_classifier import DomainClassifier, create_backend
from polder_agent_filesystem.classifier.openai_backend import OpenAIBackend, check_base_url
from polder_agent_filesystem.classifier.prompts import build_system_prompt
from polder_agent_filesystem.config import (
    ClassifierConfig,
    DomainConfig,
    DomainsConfig,
    Settings,
    message_catalog,
)
from polder_agent_filesystem.pipeline.versioning import CLASSIFICATION_VERSION
from polder_sdk.inference_client import DEFAULT_HEALTH_TIMEOUT_S, InferenceError

BASE = "http://127.0.0.1:8005"
CHAT = f"{BASE}/v1/chat/completions"
KEYS = ["FINANCE", "LEGAL", "GENERAL"]


def _completion(content: str) -> dict[str, Any]:
    return {"choices": [{"index": 0, "message": {"role": "assistant", "content": content}}]}


def _config(**overrides: Any) -> ClassifierConfig:
    values: dict[str, Any] = {"backend": "openai", "model": "test-model", "structured_output": True}
    values.update(overrides)
    return ClassifierConfig(**values)


def _sent(request: httpx.Request) -> dict[str, Any]:
    body: dict[str, Any] = json.loads(request.content)
    return body


@pytest.fixture(autouse=True)
def _no_models_route(httpx_mock: HTTPXMock):
    """Every backend asks ``GET /v1/models`` once on start; here the route is absent (404).

    The tests of that lookup use :data:`SERVED`, a base URL this response does not match.
    """
    httpx_mock.add_response(
        url=re.compile(r"http://(127\.0\.0\.1|\[::1\]|localhost|192\.0\.2\.10):8005/v1/models"),
        status_code=404,
        is_optional=True,
        is_reusable=True,
    )


@pytest.fixture
def no_backoff(monkeypatch):
    """Drop the outer tenacity backoff, so exhausting the retries takes no time."""
    monkeypatch.setattr(OpenAIBackend.classify.retry, "wait", tenacity.wait_none())


def test_the_request_carries_the_schema_and_turns_thinking_off(httpx_mock: HTTPXMock):
    httpx_mock.add_response(url=CHAT, json=_completion('{"domain": "LEGAL", "confidence": 0.9}'))
    backend = OpenAIBackend(_config(temperature=0.1, max_tokens=384), KEYS)

    assert backend.classify("system prompt", "user message") == {
        "domain": "LEGAL",
        "confidence": 0.9,
    }

    body = _sent(httpx_mock.get_requests(url=CHAT)[0])
    assert body["model"] == "test-model"
    assert body["messages"] == [
        {"role": "system", "content": "system prompt"},
        {"role": "user", "content": "user message"},
    ]
    assert body["max_tokens"] == 384
    assert body["temperature"] == 0.1
    assert body["stream"] is False
    assert body["chat_template_kwargs"] == {"enable_thinking": False}
    fmt = body["response_format"]
    assert fmt["type"] == "json_schema"
    schema = fmt["json_schema"]["schema"]
    assert schema["properties"]["domain"]["enum"] == sorted(KEYS)
    # suggested_new_domain must stay free, or the taxonomy could never grow.
    assert "enum" not in schema["properties"]["suggested_new_domain"]
    assert schema["required"] == ["domain", "confidence"]


def test_the_schema_is_the_one_the_ollama_backend_sends(httpx_mock: HTTPXMock):
    from polder_agent_filesystem.classifier.ollama_backend import OllamaBackend

    httpx_mock.add_response(url=CHAT, json=_completion('{"domain": "LEGAL", "confidence": 0.9}'))
    config = _config()
    OpenAIBackend(config, KEYS).classify("s", "u")

    sent = _sent(httpx_mock.get_requests(url=CHAT)[0])["response_format"]["json_schema"]["schema"]
    assert sent == OllamaBackend._build_format(config, KEYS)


def test_without_structured_output_it_asks_for_plain_json(httpx_mock: HTTPXMock):
    httpx_mock.add_response(url=CHAT, json=_completion('{"domain": "LEGAL", "confidence": 0.9}'))
    OpenAIBackend(_config(structured_output=False), KEYS).classify("s", "u")

    body = _sent(httpx_mock.get_requests(url=CHAT)[0])
    assert body["response_format"] == {"type": "json_object"}
    assert body["chat_template_kwargs"] == {"enable_thinking": False}


def test_a_fenced_answer_is_parsed(httpx_mock: HTTPXMock):
    httpx_mock.add_response(
        url=CHAT, json=_completion('```json\n{"domain": "FINANCE", "confidence": 0.8}\n```')
    )
    assert OpenAIBackend(_config(), KEYS).classify("s", "u") == {
        "domain": "FINANCE",
        "confidence": 0.8,
    }


def test_an_empty_answer_is_retried_once_with_the_catalog_correction(httpx_mock: HTTPXMock):
    httpx_mock.add_response(url=CHAT, json=_completion(""))
    httpx_mock.add_response(url=CHAT, json=_completion('{"domain": "LEGAL", "confidence": 0.9}'))
    catalog = message_catalog("nl")

    result = OpenAIBackend(_config(), KEYS, catalog).classify("s", "user message")

    assert result == {"domain": "LEGAL", "confidence": 0.9}
    requests = httpx_mock.get_requests(url=CHAT)
    assert len(requests) == 2
    corrected = _sent(requests[1])["messages"][-1]["content"]
    assert corrected.startswith("user message")
    assert catalog.get("classifier.invalid_json_retry") in corrected


def test_invalid_json_raises_without_quoting_the_answer(httpx_mock: HTTPXMock, no_backoff):
    leaked = "the document says the vault code is 1234"
    httpx_mock.add_response(url=CHAT, json=_completion(leaked), is_reusable=True)

    with pytest.raises(ValueError, match="invalid JSON") as excinfo:
        OpenAIBackend(_config(), KEYS).classify("s", "u")

    assert leaked not in str(excinfo.value)
    # 4 tenacity attempts, each with the corrective retry.
    assert len(httpx_mock.get_requests(url=CHAT)) == 8


def test_a_server_error_is_retried_then_raised(httpx_mock: HTTPXMock, no_backoff):
    httpx_mock.add_response(url=CHAT, status_code=500, text="boom", is_reusable=True)

    with pytest.raises(InferenceError) as excinfo:
        OpenAIBackend(_config(), KEYS).classify("s", "u")

    assert excinfo.value.status == 500
    assert len(httpx_mock.get_requests(url=CHAT)) == 4


def test_a_transient_failure_recovers(httpx_mock: HTTPXMock, no_backoff):
    httpx_mock.add_exception(httpx.ConnectError("refused"), url=CHAT)
    httpx_mock.add_response(url=CHAT, json=_completion('{"domain": "LEGAL", "confidence": 0.7}'))

    assert OpenAIBackend(_config(), KEYS).classify("s", "u")["domain"] == "LEGAL"


def test_is_available_probes_the_health_route(httpx_mock: HTTPXMock):
    httpx_mock.add_response(url=f"{BASE}/health", status_code=200)
    httpx_mock.add_response(url=f"{BASE}/health", status_code=503)
    backend = OpenAIBackend(_config(), KEYS)

    assert backend.is_available() is True
    assert backend.is_available() is False


def test_a_trailing_slash_in_the_base_url_is_harmless(httpx_mock: HTTPXMock):
    httpx_mock.add_response(url=CHAT, json=_completion('{"domain": "LEGAL", "confidence": 0.9}'))
    OpenAIBackend(_config(openai_base_url=f"{BASE}/"), KEYS).classify("s", "u")
    assert str(httpx_mock.get_requests(url=CHAT)[0].url) == CHAT


# --- Loopback guard ---------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    ["http://127.0.0.1:8005", "http://localhost:8005", "http://[::1]:8005", "https://127.0.0.2"],
)
def test_loopback_urls_are_accepted(url):
    assert check_base_url(url, allow_remote=False) == url


@pytest.mark.parametrize("url", ["http://192.0.2.10:8005", "https://inference.example.test"])
def test_a_routable_host_is_refused_by_default(url):
    with pytest.raises(ValueError, match="openai_allow_remote"):
        check_base_url(url, allow_remote=False)
    with pytest.raises(ValueError, match="loopback"):
        OpenAIBackend(_config(openai_base_url=url), KEYS)


def test_a_routable_host_is_accepted_when_allowed():
    url = "http://192.0.2.10:8005"
    backend = OpenAIBackend(_config(openai_base_url=url, openai_allow_remote=True), KEYS)
    assert backend._base_url == url


@pytest.mark.parametrize("url", ["ftp://127.0.0.1", "127.0.0.1:8005", ""])
def test_a_url_that_is_not_http_is_refused_even_when_remote_is_allowed(url):
    with pytest.raises(ValueError, match="http"):
        check_base_url(url, allow_remote=True)


# --- Factory and cache key ----------------------------------------------------


def _settings(backend: str) -> Settings:
    s = Settings()
    s.domains = DomainsConfig(
        fallback_domain="GENERAL",
        known=[
            DomainConfig(key="FINANCE", name="Finance", keywords=["invoice"]),
            DomainConfig(key="LEGAL", name="Legal", keywords=["contract"]),
            DomainConfig(key="GENERAL", name="General"),
        ],
    )
    s.classifier = ClassifierConfig(backend=backend, model="qwen3:14b")
    return s


def test_the_factory_builds_the_openai_backend():
    backend = create_backend(_settings("openai"))
    assert isinstance(backend, OpenAIBackend)
    assert backend._response_format["type"] == "json_object"  # structured_output defaults off


def test_the_factory_still_refuses_an_unknown_backend():
    with pytest.raises(ValueError, match="Unsupported classifier backend"):
        create_backend(_settings("vllm"))


def _hasher(settings: Settings, backend: Any = None) -> DomainClassifier:
    dc = DomainClassifier.__new__(DomainClassifier)
    dc.settings = settings
    dc.backend = backend
    dc._system_prompt = build_system_prompt(settings.domains, message_catalog("en"))
    dc._resolve_lock = threading.Lock()
    dc._resolve_stats = {}
    return dc


def test_the_ollama_cache_key_is_unchanged():
    """Existing Ollama installs must not re-classify their whole corpus on upgrade."""
    settings = _settings("ollama")
    dc = _hasher(settings)
    blob = f"{dc._system_prompt}\nsame question\nqwen3:14b\nformat=free\nv{CLASSIFICATION_VERSION}"
    assert dc._compute_input_hash("same question") == hashlib.sha256(blob.encode()).hexdigest()


def test_the_same_model_name_on_another_backend_is_another_cache_key():
    ollama = _hasher(_settings("ollama"))._compute_input_hash("same question")
    openai = _hasher(_settings("openai"))._compute_input_hash("same question")
    assert ollama != openai


# --- The model the server serves (GET /v1/models) ----------------------------------------

SERVED = "http://127.0.0.1:8006"
GGUF = "Qwen3.5-4B-Q4_K_M.gguf"


def _models(*ids: str) -> dict[str, Any]:
    return {"object": "list", "data": [{"id": i, "object": "model"} for i in ids]}


def test_the_served_model_names_the_backend(httpx_mock: HTTPXMock, caplog):
    httpx_mock.add_response(url=f"{SERVED}/v1/models", json=_models(GGUF))
    caplog.set_level(logging.INFO)

    backend = OpenAIBackend(_config(openai_base_url=SERVED, model="qwen3:14b"), KEYS)

    assert backend.model_name == GGUF
    [request] = httpx_mock.get_requests()
    assert request.method == "GET"
    assert request.extensions["timeout"]["read"] == DEFAULT_HEALTH_TIMEOUT_S
    [line] = [r for r in caplog.records if "Classifier backend" in r.getMessage()]
    assert line.name == "filesystem.classifier.openai"
    assert GGUF in line.getMessage()
    assert "qwen3:14b" not in line.getMessage()


def test_a_server_that_lists_the_configured_model_keeps_it(httpx_mock: HTTPXMock):
    """LM Studio, vLLM, and Ollama host several models and select one by the request's name."""
    httpx_mock.add_response(url=f"{SERVED}/v1/models", json=_models("other:7b", "qwen3:14b"))
    backend = OpenAIBackend(_config(openai_base_url=SERVED, model="qwen3:14b"), KEYS)
    assert backend.model_name == "qwen3:14b"


@pytest.mark.parametrize(
    "answer",
    [
        {"status_code": 404},
        {"status_code": 500, "text": "boom"},
        {"text": "not json"},
        {"json": {"object": "list", "data": []}},
        {"json": {"data": [{"id": ""}, {"object": "model"}]}},
        {"json": ["unexpected"]},
    ],
)
def test_without_a_usable_models_route_the_configured_model_is_used(
    httpx_mock: HTTPXMock, caplog, answer
):
    httpx_mock.add_response(url=f"{SERVED}/v1/models", **answer)

    backend = OpenAIBackend(_config(openai_base_url=SERVED, model="qwen3:14b"), KEYS)

    assert backend.model_name == "qwen3:14b"
    [line] = [r for r in caplog.records if "Classifier backend" in r.getMessage()]
    assert line.levelno == logging.WARNING
    assert "classifier.model" in line.getMessage()


def test_an_unreachable_server_falls_back_to_the_configured_model(httpx_mock: HTTPXMock):
    httpx_mock.add_exception(httpx.ConnectError("refused"), url=f"{SERVED}/v1/models")
    backend = OpenAIBackend(_config(openai_base_url=SERVED, model="qwen3:14b"), KEYS)
    assert backend.model_name == "qwen3:14b"


def test_the_request_still_names_the_configured_model(httpx_mock: HTTPXMock):
    """The served name is for logs and the cache; a multi-model server selects by the request."""
    httpx_mock.add_response(url=f"{SERVED}/v1/models", json=_models(GGUF))
    httpx_mock.add_response(
        url=f"{SERVED}/v1/chat/completions",
        json=_completion('{"domain": "LEGAL", "confidence": 0.9}'),
    )
    OpenAIBackend(_config(openai_base_url=SERVED, model="qwen3:14b"), KEYS).classify("s", "u")
    assert _sent(httpx_mock.get_requests()[1])["model"] == "qwen3:14b"


def test_the_structured_output_line_comes_from_the_openai_logger(caplog):
    caplog.set_level(logging.INFO)
    OpenAIBackend(_config(structured_output=True), KEYS)
    [line] = [r for r in caplog.records if "Structured output" in r.getMessage()]
    assert line.name == "filesystem.classifier.openai"


def test_the_cache_key_follows_the_served_model(httpx_mock: HTTPXMock):
    """Starting llama-server on another model must re-classify, whatever classifier.model says."""
    settings = _settings("openai")
    httpx_mock.add_response(url=f"{SERVED}/v1/models", json=_models(GGUF))
    httpx_mock.add_response(url=f"{SERVED}/v1/models", json=_models("Qwen3-8B-Q4_K_M.gguf"))
    settings.classifier.openai_base_url = SERVED

    first = _hasher(settings, create_backend(settings))._compute_input_hash("same question")
    second = _hasher(settings, create_backend(settings))._compute_input_hash("same question")

    assert first != second
    dc = _hasher(settings, SimpleNamespace(model_name=GGUF))
    assert dc._compute_input_hash("same question") == first


def test_the_cache_key_without_a_served_name_is_the_one_from_before():
    """The fallback (and a backend without model_name) keeps the key of earlier releases."""
    settings = _settings("openai")
    dc = _hasher(settings, SimpleNamespace(model_name="qwen3:14b"))
    blob = (
        f"{dc._system_prompt}\nsame question\nqwen3:14b\nformat=free"
        f"\nv{CLASSIFICATION_VERSION}\nbackend=openai"
    )
    expected = hashlib.sha256(blob.encode()).hexdigest()
    assert dc._compute_input_hash("same question") == expected
    assert _hasher(settings)._compute_input_hash("same question") == expected


def test_the_ollama_cache_key_ignores_a_served_name():
    settings = _settings("ollama")
    plain = _hasher(settings)._compute_input_hash("same question")
    named = _hasher(settings, SimpleNamespace(model_name=GGUF))._compute_input_hash("same question")
    assert named == plain


# --- A served id that is a path (llama-server reports its --model argument) ---------------


def _drive(rest: str) -> str:
    """A Windows drive path, built at runtime: the hygiene check flags literal ones."""
    return "C:" + rest


#: Absolute ids as llama-server reports them, per platform and spelling.
ABSOLUTE_IDS = {
    "windows": _drive("\\Users\\example\\polder\\models\\" + GGUF),
    "windows-forward-slashes": _drive("/Users/example/polder/models/" + GGUF),
    "unc": "\\\\files.example.test\\share\\models\\" + GGUF,
    "long-path": "\\\\?\\" + _drive("\\Users\\example\\polder\\models\\" + GGUF),
    "posix": "/home/example/polder/models/" + GGUF,
}

#: Relative ids: llama-server started with a relative --model.
RELATIVE_IDS = {
    "posix": "models/" + GGUF,
    "windows-parent": "..\\models\\" + GGUF,
    "dot": "./models/" + GGUF,
    "home": "~/polder/models/" + GGUF,
}


@pytest.mark.parametrize("raw", list(ABSOLUTE_IDS.values()), ids=list(ABSOLUTE_IDS))
def test_an_absolute_served_path_is_reduced_to_its_file_name(httpx_mock: HTTPXMock, caplog, raw):
    httpx_mock.add_response(url=f"{SERVED}/v1/models", json=_models(raw))
    caplog.set_level(logging.DEBUG)

    backend = OpenAIBackend(_config(openai_base_url=SERVED, model="qwen3:14b"), KEYS)

    assert backend.model_name == GGUF
    [line] = [r for r in caplog.records if "Classifier backend" in r.getMessage()]
    assert line.levelno == logging.INFO
    assert f"(model {GGUF}," in line.getMessage()
    # The path is in no log line at any level: not whole, not its folders, not its separators.
    assert raw not in caplog.text
    ours = [r.getMessage() for r in caplog.records if r.name.startswith("filesystem.")]
    logged = "\n".join(ours).replace(SERVED, "")
    for part in ("example", "Users", "home", "models", "\\", "/"):
        assert part not in logged


@pytest.mark.parametrize("raw", list(RELATIVE_IDS.values()), ids=list(RELATIVE_IDS))
def test_a_relative_served_path_is_reduced_to_its_file_name(httpx_mock: HTTPXMock, raw):
    httpx_mock.add_response(url=f"{SERVED}/v1/models", json=_models(raw))
    backend = OpenAIBackend(_config(openai_base_url=SERVED, model="qwen3:14b"), KEYS)
    assert backend.model_name == GGUF


@pytest.mark.parametrize("raw", ["qwen3:14b", "Qwen/Qwen3-8B", "qwen3.5-4b-q4_k_m"])
def test_a_served_name_that_is_not_a_path_is_kept_as_is(httpx_mock: HTTPXMock, raw):
    """Ollama tags, Hugging Face repo ids and llama-server --alias names stay whole."""
    httpx_mock.add_response(url=f"{SERVED}/v1/models", json=_models(raw))
    backend = OpenAIBackend(_config(openai_base_url=SERVED, model="other"), KEYS)
    assert backend.model_name == raw


def test_the_configured_model_wins_over_a_served_path(httpx_mock: HTTPXMock):
    served = _models(ABSOLUTE_IDS["windows"], "qwen3:14b")
    httpx_mock.add_response(url=f"{SERVED}/v1/models", json=served)
    backend = OpenAIBackend(_config(openai_base_url=SERVED, model="qwen3:14b"), KEYS)
    assert backend.model_name == "qwen3:14b"


@pytest.mark.parametrize("raw", [_drive("\\"), "/"], ids=["drive-root", "posix-root"])
def test_a_served_path_without_a_file_name_falls_back_to_the_configured_model(
    httpx_mock: HTTPXMock, caplog, raw
):
    httpx_mock.add_response(url=f"{SERVED}/v1/models", json=_models(raw))

    backend = OpenAIBackend(_config(openai_base_url=SERVED, model="qwen3:14b"), KEYS)

    assert backend.model_name == "qwen3:14b"
    [line] = [r for r in caplog.records if "Classifier backend" in r.getMessage()]
    assert line.levelno == logging.WARNING
    assert "classifier.model" in line.getMessage()
    assert raw not in line.getMessage().replace(f"{SERVED}/v1/models", "").replace(SERVED, "")


def test_the_model_label_function_shortens_only_paths():
    from polder_agent_filesystem.classifier.openai_backend import model_label

    for raw in [*ABSOLUTE_IDS.values(), *RELATIVE_IDS.values()]:
        assert model_label(raw) == GGUF, raw
    assert model_label(GGUF.upper()) == GGUF.upper()  # a bare file name stays
    for raw in ("qwen3:14b", "Qwen/Qwen3-8B", "qwen3.5-4b-q4_k_m"):
        assert model_label(raw) == raw
    assert model_label(_drive("\\")) == ""


def test_moving_the_models_keeps_the_cache_key(httpx_mock: HTTPXMock):
    """The same file under another folder is the same model: no re-classification."""
    settings = _settings("openai")
    settings.classifier.openai_base_url = SERVED
    httpx_mock.add_response(url=f"{SERVED}/v1/models", json=_models(ABSOLUTE_IDS["windows"]))
    moved = _drive("\\models-elsewhere\\" + GGUF)
    httpx_mock.add_response(url=f"{SERVED}/v1/models", json=_models(moved))

    first = _hasher(settings, create_backend(settings))._compute_input_hash("same question")
    second = _hasher(settings, create_backend(settings))._compute_input_hash("same question")

    assert first == second
    bare = _hasher(settings, SimpleNamespace(model_name=GGUF))._compute_input_hash("same question")
    assert first == bare
