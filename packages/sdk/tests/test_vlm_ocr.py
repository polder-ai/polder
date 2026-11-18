"""Unit tests for the shared VLM OCR client (polder_sdk.vlm_ocr).

All HTTP is mocked at the urlopen seam (``vlm_ocr._urlopen``) — no Ollama, no network.
"""

from __future__ import annotations

import base64
import io
import json
import urllib.error

import pytest

from polder_sdk import vlm_ocr
from polder_sdk.vlm_ocr import (
    DEFAULT_DESCRIPTION_LANGUAGE,
    VLM_OCR_PROMPT,
    VlmOcrClient,
    VlmOcrError,
    build_ocr_prompt,
)


class _FakeResponse:
    """Stand-in for the context manager urlopen returns."""

    def __init__(self, body: bytes) -> None:
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *exc) -> bool:
        return False


def _client() -> VlmOcrClient:
    # Trailing slash on purpose: the client must normalise it away.
    return VlmOcrClient("http://127.0.0.1:11434/", "qwen3-vl:8b", timeout_s=5)


def _patch_response(monkeypatch: pytest.MonkeyPatch, payload: dict) -> dict:
    """Route urlopen to a canned JSON response; returns the capture dict."""
    seen: dict = {}

    def fake_urlopen(request, timeout=None):
        seen["url"] = request.full_url
        seen["timeout"] = timeout
        seen["headers"] = dict(request.header_items())
        seen["body"] = json.loads(request.data.decode("utf-8"))
        return _FakeResponse(json.dumps(payload).encode("utf-8"))

    monkeypatch.setattr(vlm_ocr, "_urlopen", fake_urlopen)
    return seen


def test_extract_posts_the_documented_payload(monkeypatch) -> None:
    seen = _patch_response(monkeypatch, {"response": "text"})
    _client().extract(b"png-bytes", "png")

    assert seen["url"] == "http://127.0.0.1:11434/api/generate"
    assert seen["timeout"] == 5.0
    body = seen["body"]
    assert body["model"] == "qwen3-vl:8b"
    assert body["stream"] is False
    assert body["think"] is False
    assert body["options"] == {"temperature": 0}
    assert body["prompt"] == VLM_OCR_PROMPT
    assert body["images"] == [base64.b64encode(b"png-bytes").decode("ascii")]


def test_default_prompt_asks_for_an_english_description() -> None:
    assert DEFAULT_DESCRIPTION_LANGUAGE == "English"
    assert build_ocr_prompt() == VLM_OCR_PROMPT
    assert "ENGLISH" in VLM_OCR_PROMPT
    assert "Description: " in VLM_OCR_PROMPT
    assert "Extract all readable text" in VLM_OCR_PROMPT


def test_description_language_ends_up_in_the_request_prompt(monkeypatch) -> None:
    seen = _patch_response(monkeypatch, {"response": "texte"})
    client = VlmOcrClient("http://127.0.0.1:11434", "qwen3-vl:8b", description_language="French")

    client.extract(b"x", "png")

    prompt = seen["body"]["prompt"]
    assert prompt == build_ocr_prompt("French")
    assert "FRENCH" in prompt
    assert "ENGLISH" not in prompt
    # The marker stays stable whatever the description language.
    assert "Description: " in prompt


def test_each_client_keeps_its_own_description_language(monkeypatch) -> None:
    seen = _patch_response(monkeypatch, {"response": "x"})
    german = VlmOcrClient("http://127.0.0.1:11434", "m", description_language="German")
    default = VlmOcrClient("http://127.0.0.1:11434", "m")

    german.extract(b"x")
    assert "GERMAN" in seen["body"]["prompt"]
    default.extract(b"x")
    assert seen["body"]["prompt"] == VLM_OCR_PROMPT


def test_description_language_whitespace_is_normalised() -> None:
    assert build_ocr_prompt("  Brazilian \n Portuguese ") == build_ocr_prompt(
        "Brazilian Portuguese"
    )
    assert "BRAZILIAN PORTUGUESE" in build_ocr_prompt("Brazilian Portuguese")


@pytest.mark.parametrize("language", ["", "   ", "\n"])
def test_blank_description_language_is_rejected(language: str) -> None:
    with pytest.raises(ValueError, match="description_language"):
        build_ocr_prompt(language)
    with pytest.raises(ValueError, match="description_language"):
        VlmOcrClient("http://127.0.0.1:11434", "m", description_language=language)


def test_extract_returns_stripped_response_text(monkeypatch) -> None:
    _patch_response(monkeypatch, {"response": "  Emergency stop, left\n\nDescription: panel.  \n"})
    assert _client().extract(b"x") == "Emergency stop, left\n\nDescription: panel."


def test_extract_accepts_a_genuinely_empty_response(monkeypatch) -> None:
    _patch_response(monkeypatch, {"response": ""})
    assert _client().extract(b"x") == ""


def test_connection_error_raises_vlm_ocr_error(monkeypatch) -> None:
    def fake_urlopen(request, timeout=None):
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(vlm_ocr, "_urlopen", fake_urlopen)
    with pytest.raises(VlmOcrError, match="failed"):
        _client().extract(b"x", "png")


def test_http_error_raises_vlm_ocr_error(monkeypatch) -> None:
    def fake_urlopen(request, timeout=None):
        raise urllib.error.HTTPError(request.full_url, 500, "boom", None, io.BytesIO(b""))

    monkeypatch.setattr(vlm_ocr, "_urlopen", fake_urlopen)
    with pytest.raises(VlmOcrError):
        _client().extract(b"x", "png")


def test_timeout_raises_vlm_ocr_error(monkeypatch) -> None:
    def fake_urlopen(request, timeout=None):
        raise TimeoutError("timed out")

    monkeypatch.setattr(vlm_ocr, "_urlopen", fake_urlopen)
    with pytest.raises(VlmOcrError):
        _client().extract(b"x", "png")


def test_non_json_body_raises_vlm_ocr_error(monkeypatch) -> None:
    monkeypatch.setattr(
        vlm_ocr,
        "_urlopen",
        lambda request, timeout=None: _FakeResponse(b"<html>proxy error</html>"),
    )
    with pytest.raises(VlmOcrError, match="unparseable"):
        _client().extract(b"x", "png")


def test_missing_response_field_raises_vlm_ocr_error(monkeypatch) -> None:
    _patch_response(monkeypatch, {"done": True})
    with pytest.raises(VlmOcrError, match="response"):
        _client().extract(b"x", "png")


def test_ollama_error_payload_raises_vlm_ocr_error(monkeypatch) -> None:
    _patch_response(monkeypatch, {"error": "model 'qwen3-vl:8b' not found"})
    with pytest.raises(VlmOcrError, match="not found"):
        _client().extract(b"x", "png")
