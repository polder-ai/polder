"""OllamaBackend tests: JSON extraction robustness + correction retry.

The Ollama client is mocked out (self._client.chat) so these tests exercise
only classify()'s parsing/retry logic without any network dependency.
"""

import sys
from types import SimpleNamespace

import pytest
import tenacity

from polder_agent_filesystem.classifier.ollama_backend import OllamaBackend
from polder_agent_filesystem.config import ClassifierConfig


def _response(content: str):
    return SimpleNamespace(message=SimpleNamespace(content=content))


@pytest.fixture
def backend(monkeypatch) -> OllamaBackend:
    # Stub out `ollama` before OllamaBackend imports it: the real import
    # constructs a Client whose User-Agent probes platform.machine(), which
    # on Windows is a WMI query that can hang if Winmgmt is wedged (see
    # ollama_backend.py's own docstring). Tests only need `.chat()`, which
    # each test monkeypatches individually.
    fake_ollama = SimpleNamespace(Client=lambda host, **_: SimpleNamespace(chat=None))
    monkeypatch.setitem(sys.modules, "ollama", fake_ollama)
    return OllamaBackend(ClassifierConfig())


def test_classify_parses_clean_json(backend, monkeypatch):
    monkeypatch.setattr(
        backend._client,
        "chat",
        lambda **kw: _response('{"domain": "LEGAL", "confidence": 0.9}'),
    )
    result = backend.classify("system", "user")
    assert result == {"domain": "LEGAL", "confidence": 0.9}


def test_classify_strips_markdown_fence(backend, monkeypatch):
    monkeypatch.setattr(
        backend._client,
        "chat",
        lambda **kw: _response('```json\n{"domain": "FINANCE", "confidence": 0.8}\n```'),
    )
    result = backend.classify("system", "user")
    assert result == {"domain": "FINANCE", "confidence": 0.8}


def test_classify_extracts_json_from_surrounding_prose(backend, monkeypatch):
    monkeypatch.setattr(
        backend._client,
        "chat",
        lambda **kw: _response(
            "Sure, here is the classification:\n"
            '{"domain": "FINANCE", "confidence": 0.7}\nHope that helps!'
        ),
    )
    result = backend.classify("system", "user")
    assert result == {"domain": "FINANCE", "confidence": 0.7}


def test_classify_retries_once_on_empty_content_then_succeeds(backend, monkeypatch):
    calls = []

    def fake_chat(**kw):
        calls.append(kw["messages"][-1]["content"])
        if len(calls) == 1:
            return _response("")  # e.g. thinking ate the whole budget
        return _response('{"domain": "LEGAL", "confidence": 0.9}')

    monkeypatch.setattr(backend._client, "chat", fake_chat)
    result = backend.classify("system", "user")
    assert result == {"domain": "LEGAL", "confidence": 0.9}
    assert len(calls) == 2
    assert "not valid JSON" in calls[1]  # second call used the corrective prompt


def test_classify_raises_after_correction_retry_also_fails(backend, monkeypatch):
    # Disable the outer tenacity backoff so a fully-exhausted retry (4
    # attempts, each with 2 internal chat calls) doesn't sleep in the test.
    monkeypatch.setattr(OllamaBackend.classify.retry, "wait", tenacity.wait_none())
    monkeypatch.setattr(
        backend._client,
        "chat",
        lambda **kw: _response("not json at all"),
    )
    with pytest.raises(ValueError, match="LLM returned invalid JSON"):
        backend.classify("system", "user")


def test_classify_passes_think_false(backend, monkeypatch):
    captured = {}

    def fake_chat(**kw):
        captured.update(kw)
        return _response('{"domain": "LEGAL", "confidence": 0.9}')

    monkeypatch.setattr(backend._client, "chat", fake_chat)
    backend.classify("system", "user")
    assert captured["think"] is False
    assert captured["format"] == "json"


def test_the_corrective_prompt_follows_the_catalog_language(monkeypatch):
    from polder_agent_filesystem.config import message_catalog

    monkeypatch.setitem(
        sys.modules, "ollama", SimpleNamespace(Client=lambda host, **_: SimpleNamespace(chat=None))
    )
    dutch = OllamaBackend(ClassifierConfig(), catalog=message_catalog("nl"))
    calls = []

    def fake_chat(**kw):
        calls.append(kw["messages"][-1]["content"])
        return _response("" if len(calls) == 1 else '{"domain": "LEGAL"}')

    monkeypatch.setattr(dutch._client, "chat", fake_chat)
    dutch.classify("system", "user")
    retry = message_catalog("nl").get("classifier.invalid_json_retry")
    assert retry != message_catalog("en").get("classifier.invalid_json_retry")
    assert calls[1] == f"user\n\n{retry}"
