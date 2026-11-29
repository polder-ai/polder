"""Hybrid OCR tests: VLM second pass decision logic + fingerprint stability.

Tesseract and the VLM client are both faked — no binary, no Ollama, no
network; image bytes are synthetic. The crucial guarantee
under test: with ``ocr.vlm_enabled: false`` (the default) the OCR fingerprint
is byte-identical to the pre-VLM one, so merely shipping this feature
invalidates zero cached OCR results.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from polder_agent_confluence.config import OcrConfig, Settings
from polder_agent_confluence.processor import content_extractor
from polder_agent_confluence.processor.content_extractor import (
    VlmSecondPass,
    _ocr_cached,
    ocr_params_fingerprint,
)
from polder_sdk.vlm_ocr import VlmOcrError

# The fingerprint of the default configuration (ocr.languages ["eng"]), in the
# format from BEFORE the VLM seam existed. A disabled VLM pass must never change
# it: that would invalidate the whole OCR cache.
LEGACY_FINGERPRINT = "tesseract|lang=eng|psm=6"

_TESS_TEXT_LONG = "Plenty of text from tesseract, well above the threshold."
_TESS_TEXT_SHORT = "barely any"
_VLM_TEXT = "VLM reads: emergency stop procedure\n\nDescription: screenshot."


class FakeVlmClient:
    """VLM client stand-in; optionally raises VlmOcrError."""

    def __init__(self, text: str = _VLM_TEXT, error: Exception | None = None) -> None:
        self.text = text
        self.error = error
        self.calls = 0

    def extract(self, data: bytes, ext: str = "") -> str:
        self.calls += 1
        if self.error is not None:
            raise self.error
        return self.text


class FakeCache:
    """OcrCache stand-in recording what got stored."""

    def __init__(self) -> None:
        self.stored: str | None = None
        self.put_calls = 0

    def get(self) -> str | None:
        return None

    def put(self, text: str) -> None:
        self.put_calls += 1
        self.stored = text


@pytest.fixture
def image_file(tmp_path: Path) -> Path:
    path = tmp_path / "screenshot.png"
    path.write_bytes(b"synthetic-image-bytes")
    return path


def _vlm(client: FakeVlmClient, min_chars: int = 32) -> VlmSecondPass:
    return VlmSecondPass(client=client, min_tesseract_chars=min_chars)


def _fake_tesseract(monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    monkeypatch.setattr(content_extractor, "_run_tesseract", lambda p, lang: text)


# --- Fingerprint stability (the no-bump guarantee) ---------------------------


def test_fingerprint_defaults_are_byte_identical_to_legacy() -> None:
    assert ocr_params_fingerprint() == LEGACY_FINGERPRINT


def test_disabled_vlm_settings_do_not_leak_into_the_fingerprint() -> None:
    assert (
        ocr_params_fingerprint(
            vlm_enabled=False,
            vlm_model="qwen3-vl:30b",
            vlm_min_chars=99,
        )
        == LEGACY_FINGERPRINT
    )


def test_fingerprint_with_vlm_enabled_appends_model_and_threshold() -> None:
    assert (
        ocr_params_fingerprint(
            vlm_enabled=True,
            vlm_model="qwen3-vl:8b",
            vlm_min_chars=32,
        )
        == LEGACY_FINGERPRINT + "|vlm|qwen3-vl:8b|32"
    )


def test_settings_default_leaves_the_vlm_disabled() -> None:
    settings = Settings()
    assert settings.ocr.vlm_enabled is False
    assert isinstance(settings.ocr, OcrConfig)


# --- Hybrid decision logic ---------------------------------------------------


def test_sufficient_tesseract_text_never_calls_the_vlm(
    monkeypatch,
    image_file,
) -> None:
    _fake_tesseract(monkeypatch, _TESS_TEXT_LONG)
    client = FakeVlmClient()
    cache = FakeCache()

    text = _ocr_cached(str(image_file), cache, _vlm(client))

    assert text == _TESS_TEXT_LONG
    assert client.calls == 0
    assert cache.stored == _TESS_TEXT_LONG


def test_short_tesseract_text_is_replaced_and_cached(
    monkeypatch,
    image_file,
) -> None:
    _fake_tesseract(monkeypatch, _TESS_TEXT_SHORT)
    client = FakeVlmClient()
    cache = FakeCache()

    text = _ocr_cached(str(image_file), cache, _vlm(client))

    assert text == _VLM_TEXT
    assert client.calls == 1
    assert cache.stored == _VLM_TEXT


def test_vlm_failure_keeps_tesseract_text_and_skips_the_cache(
    monkeypatch,
    image_file,
) -> None:
    """The next run must retry the VLM, so the poor result may not be pinned."""
    _fake_tesseract(monkeypatch, _TESS_TEXT_SHORT)
    client = FakeVlmClient(error=VlmOcrError("ollama is down"))
    cache = FakeCache()

    text = _ocr_cached(str(image_file), cache, _vlm(client))

    assert text == _TESS_TEXT_SHORT
    assert cache.put_calls == 0


def test_no_vlm_keeps_the_old_behavior_exactly(
    monkeypatch,
    image_file,
) -> None:
    _fake_tesseract(monkeypatch, _TESS_TEXT_SHORT)
    cache = FakeCache()

    text = _ocr_cached(str(image_file), cache, None)

    assert text == _TESS_TEXT_SHORT
    assert cache.stored == _TESS_TEXT_SHORT


def test_uncached_path_also_gets_the_second_pass(
    monkeypatch,
    image_file,
) -> None:
    _fake_tesseract(monkeypatch, _TESS_TEXT_SHORT)
    client = FakeVlmClient()

    text = _ocr_cached(str(image_file), None, _vlm(client))

    assert text == _VLM_TEXT
    assert client.calls == 1


def test_extract_attachment_text_threads_the_vlm_through(
    monkeypatch,
    tmp_path,
) -> None:
    """End-to-end over a real PNG: the raster branch consults the VLM."""
    from PIL import Image

    path = tmp_path / "screen.png"
    Image.new("RGB", (80, 40), (255, 255, 255)).save(path, format="PNG")
    _fake_tesseract(monkeypatch, _TESS_TEXT_SHORT)
    client = FakeVlmClient()

    text = content_extractor.extract_attachment_text(
        path, "image/png", "screen.png", vlm=_vlm(client)
    )

    assert text == _VLM_TEXT
    assert client.calls == 1
