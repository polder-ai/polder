"""Model output stays out of logs, errors and stored rationales; no proxy for the model (#53).

Model output can quote the document it classifies. It may reach the debug log only: never an
INFO-or-higher log line, an exception message, the rationale stored with a fallback result, or
the evaluation report without ``--show-model-text``. The model clients ignore proxies from the
environment for a local server, so the excerpts never leave the machine; a remote server the
user opted in to is reached through the environment's proxy, as before.
"""

from __future__ import annotations

import importlib.util
import logging
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest
import tenacity

from polder_agent_filesystem.classifier.domain_classifier import DomainClassifier
from polder_agent_filesystem.classifier.ollama_backend import OllamaBackend
from polder_agent_filesystem.classifier.openai_backend import OpenAIBackend
from polder_agent_filesystem.config import (
    ClassifierConfig,
    DomainConfig,
    DomainsConfig,
    PotentialDomainsConfig,
    Settings,
)
from polder_agent_filesystem.storage.database import Database
from polder_agent_filesystem.storage.models import ClassificationResult

SECRET = "the vault code is 7319"
_SCRIPT = Path(__file__).resolve().parents[1] / "eval" / "classifier_eval.py"


def _response(content: str) -> SimpleNamespace:
    return SimpleNamespace(message=SimpleNamespace(content=content))


@pytest.fixture
def ollama_kwargs(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """A stand-in `ollama` module (the real import can hang on Windows); records Client kwargs."""
    seen: dict[str, Any] = {}

    def client(**kwargs: Any) -> SimpleNamespace:
        seen.update(kwargs)
        return SimpleNamespace(chat=None)

    monkeypatch.setitem(sys.modules, "ollama", SimpleNamespace(Client=client))
    return seen


# --- No proxy ------------------------------------------------------------------------------


def test_the_ollama_client_ignores_the_environment_proxy(ollama_kwargs: dict[str, Any]) -> None:
    OllamaBackend(ClassifierConfig())
    assert ollama_kwargs["trust_env"] is False
    assert ollama_kwargs["host"] == ClassifierConfig().ollama_host


def test_the_openai_compatible_client_ignores_the_environment_proxy(httpx_mock: Any) -> None:
    httpx_mock.add_response(url="http://127.0.0.1:8005/v1/models", json={"data": [{"id": "m"}]})
    backend = OpenAIBackend(ClassifierConfig(openai_base_url="http://127.0.0.1:8005"))
    assert backend._client._client.trust_env is False


@pytest.mark.parametrize(
    "host",
    [
        "",
        None,
        ":11434",
        "0.0.0.0:11434",
        "[::]:11434",
        "http://0.0.0.0:11434",
        "localhost",
        "127.0.0.1:11434",
        "http://[::1]:11434",
    ],
)
def test_every_form_of_the_local_ollama_host_bypasses_the_proxy(
    ollama_kwargs: dict[str, Any], monkeypatch: pytest.MonkeyPatch, host: str | None
) -> None:
    # The Ollama client reads these as this machine; a standalone indexer run must not send
    # the excerpts to HTTP_PROXY for them.
    monkeypatch.delenv("OLLAMA_HOST", raising=False)
    OllamaBackend(ClassifierConfig(ollama_host=host))  # type: ignore[arg-type]
    assert ollama_kwargs["trust_env"] is False


@pytest.mark.parametrize("host", ["http://192.0.2.10:11434", "192.0.2.10", "ollama.example.test"])
def test_a_remote_ollama_host_keeps_the_environment_proxy(
    ollama_kwargs: dict[str, Any], monkeypatch: pytest.MonkeyPatch, host: str
) -> None:
    monkeypatch.delenv("OLLAMA_HOST", raising=False)
    OllamaBackend(ClassifierConfig(ollama_host=host))
    assert ollama_kwargs["trust_env"] is True


@pytest.mark.parametrize(("env", "trust_env"), [("192.0.2.10:11434", True), (":11434", False)])
def test_an_empty_ollama_host_follows_the_ollama_host_variable(
    ollama_kwargs: dict[str, Any], monkeypatch: pytest.MonkeyPatch, env: str, trust_env: bool
) -> None:
    # Like the client: an empty host falls back to OLLAMA_HOST.
    monkeypatch.setenv("OLLAMA_HOST", env)
    OllamaBackend(ClassifierConfig(ollama_host=""))
    assert ollama_kwargs["trust_env"] is trust_env


def test_an_opted_in_remote_server_keeps_the_environment_proxy(httpx_mock: Any) -> None:
    httpx_mock.add_response(url="http://192.0.2.10:8005/v1/models", json={"data": [{"id": "m"}]})
    config = ClassifierConfig(openai_base_url="http://192.0.2.10:8005", openai_allow_remote=True)
    backend = OpenAIBackend(config)
    assert backend._client._client.trust_env is True


# --- Ollama backend: model text at debug level only ------------------------------------------


def test_an_invalid_answer_is_reported_by_length_only(
    ollama_kwargs: dict[str, Any], monkeypatch: pytest.MonkeyPatch, caplog: Any
) -> None:
    monkeypatch.setattr(OllamaBackend.classify.retry, "wait", tenacity.wait_none())
    backend = OllamaBackend(ClassifierConfig())
    answer = f"not json: {SECRET}"
    monkeypatch.setattr(backend._client, "chat", lambda **kw: _response(answer))

    with caplog.at_level(logging.INFO), pytest.raises(ValueError, match="invalid JSON") as excinfo:
        backend.classify("system", "user")

    assert SECRET not in str(excinfo.value)
    assert f"({len(answer)} characters)" in str(excinfo.value)
    assert SECRET not in caplog.text


def test_the_invalid_answer_is_still_in_the_debug_log(
    ollama_kwargs: dict[str, Any], monkeypatch: pytest.MonkeyPatch, caplog: Any
) -> None:
    monkeypatch.setattr(OllamaBackend.classify.retry, "wait", tenacity.wait_none())
    backend = OllamaBackend(ClassifierConfig())
    monkeypatch.setattr(backend._client, "chat", lambda **kw: _response(f"no json {SECRET}"))

    with caplog.at_level(logging.DEBUG), pytest.raises(ValueError, match="invalid JSON"):
        backend.classify("system", "user")

    assert SECRET in caplog.text
    assert all(r.levelno <= logging.DEBUG for r in caplog.records if SECRET in r.getMessage())


# --- Domain classifier: no model text in the fallback --------------------------------------


class _FailingBackend:
    def classify(self, system_prompt: str, user_message: str) -> dict[str, Any]:
        raise ValueError(f"LLM returned invalid JSON: {SECRET}")


def _settings(tmp_path: Path) -> Settings:
    s = Settings()
    s.domains = DomainsConfig(
        fallback_domain="GENERAL",
        known=[
            DomainConfig(key="LEGAL", name="Legal"),
            DomainConfig(key="GENERAL", name="General"),
        ],
    )
    s.classifier = ClassifierConfig(keyword_pre_pass=False)
    s.potential_domains = PotentialDomainsConfig(
        enabled=False, log_file=str(tmp_path / "p.log"), summary_file=str(tmp_path / "p.csv")
    )
    return s


def test_a_failed_classification_keeps_model_text_out_of_the_rationale_and_the_log(
    tmp_path: Path, caplog: Any
) -> None:
    db = Database(":memory:")
    db.initialize()
    try:
        clf = DomainClassifier(_settings(tmp_path), db, backend=_FailingBackend())
        with caplog.at_level(logging.INFO):
            result = clf.classify_file(1, "legal/a.docx", "a.docx", "Some contract text.")
    finally:
        db.close()

    assert result.method == "fallback"
    assert result.domain == "GENERAL"
    assert result.rationale == "error: ValueError"
    assert SECRET not in caplog.text
    assert "ValueError" in caplog.text


# --- Evaluation report ---------------------------------------------------------------------


@pytest.fixture(scope="module")
def ev() -> ModuleType:
    spec = importlib.util.spec_from_file_location("classifier_eval", _SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve their module through sys.modules
    spec.loader.exec_module(module)
    return module


class _FallbackClassifier:
    """classify_file as DomainClassifier answers an unusable answer: the fallback."""

    def classify_file(self, *args: Any) -> ClassificationResult:
        return ClassificationResult(
            domain="GENERAL", confidence=0.0, method="fallback", rationale=f"error: {SECRET}"
        )


@pytest.mark.parametrize("show", [False, True])
def test_the_evaluation_hides_an_unusable_answer_unless_asked(
    ev: ModuleType, tmp_path: Path, show: bool
) -> None:
    files = [ev.LabeledFile(path="a.md", abspath=tmp_path / "a.md", expected="LEGAL")]
    recorder = ev._RecordingBackend(inner=None)

    [result] = ev.run_backend(
        _FallbackClassifier(), recorder, files, {"a.md": "text"}, show_model_text=show
    )

    assert result.error_type == "UnusableAnswer"
    assert (SECRET in (result.error or "")) is show
    if not show:
        assert result.error == ev.HIDDEN_ANSWER
