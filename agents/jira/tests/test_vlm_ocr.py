"""Hybrid OCR tests: VLM second pass decision logic + fingerprint stability.

Tesseract and the VLM client are both faked — no binary, no Ollama, no
network; image bytes are synthetic. The crucial guarantee
under test: with ``media.vlm_enabled: false`` (the default) the OCR
fingerprint is byte-identical to the pre-VLM one, so merely shipping this
feature invalidates zero cached OCR results.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from polder_agent_jira.config import MediaConfig, Settings, StorageConfig
from polder_agent_jira.fetcher import zip_fetcher as zip_fetcher_module
from polder_agent_jira.fetcher.zip_fetcher import ZipFetcher, ocr_params_fingerprint
from polder_agent_jira.storage.database import Database
from polder_sdk.mediastore import MediaStore
from polder_sdk.vlm_ocr import VlmOcrError

MEDIA_ID = "a" * 64

# The exact fingerprint produced BEFORE the VLM seam existed (with the engine
# version pinned by the fixture below). If this assertion starts failing, the
# change is invalidating the whole OCR cache, which the default configuration
# must never do.
LEGACY_FINGERPRINT = "tesseract-5.0.0-test|eng|--psm 6"

_TESS_TEXT_LONG = "Plenty of text from tesseract, well above the threshold."
_TESS_TEXT_SHORT = "barely any"
_VLM_TEXT = "VLM reads: error 500\n\nDescription: screenshot."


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


@pytest.fixture(autouse=True)
def pinned_tesseract_version(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin the engine version so the fingerprint does not depend on the host."""
    monkeypatch.setattr("polder_agent_jira.fetcher.zip_fetcher._TESS_VERSION", "5.0.0-test")


@pytest.fixture
def db() -> Iterator[Database]:
    database = Database(":memory:")
    database.initialize()
    yield database
    database.close()


def _fetcher(tmp_path: Path, db: Database, **media_overrides) -> ZipFetcher:
    settings = Settings(
        storage=StorageConfig(database_path=":memory:"),
        media=MediaConfig(dir=str(tmp_path / "media"), **media_overrides),
    )
    return ZipFetcher(settings, db, exports_dir=tmp_path / "exports")


def _fake_tesseract(monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    monkeypatch.setattr(zip_fetcher_module, "_ocr_image_bytes", lambda data, lang: text)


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


def test_fetcher_params_with_vlm_disabled_match_the_legacy_fingerprint(
    tmp_path,
    db,
) -> None:
    fetcher = _fetcher(tmp_path, db)
    assert fetcher._ocr_params() == LEGACY_FINGERPRINT


def test_fetcher_params_with_vlm_enabled_append_the_vlm_part(
    tmp_path,
    db,
) -> None:
    fetcher = _fetcher(
        tmp_path, db, vlm_enabled=True, vlm_model="qwen3-vl:30b", vlm_min_tesseract_chars=48
    )
    assert fetcher._ocr_params() == LEGACY_FINGERPRINT + "|vlm|qwen3-vl:30b|48"


def test_media_config_default_leaves_the_vlm_disabled() -> None:
    assert MediaConfig().vlm_enabled is False


# --- Hybrid decision logic through _ocr_with_cache ---------------------------


def test_sufficient_tesseract_text_never_calls_the_vlm(
    tmp_path,
    db,
    monkeypatch,
) -> None:
    _fake_tesseract(monkeypatch, _TESS_TEXT_LONG)
    fetcher = _fetcher(tmp_path, db, vlm_enabled=True)
    fetcher._vlm = FakeVlmClient()
    store = MediaStore(tmp_path / "media")

    text = fetcher._ocr_with_cache(store, MEDIA_ID, b"synthetic", "png")

    assert text == _TESS_TEXT_LONG
    assert fetcher._vlm.calls == 0
    assert store.get_ocr(MEDIA_ID, params=fetcher._ocr_params()) == _TESS_TEXT_LONG


def test_short_tesseract_text_is_replaced_and_cached(
    tmp_path,
    db,
    monkeypatch,
) -> None:
    _fake_tesseract(monkeypatch, _TESS_TEXT_SHORT)
    fetcher = _fetcher(tmp_path, db, vlm_enabled=True)
    fetcher._vlm = FakeVlmClient()
    store = MediaStore(tmp_path / "media")

    text = fetcher._ocr_with_cache(store, MEDIA_ID, b"synthetic", "png")

    assert text == _VLM_TEXT
    assert fetcher._vlm.calls == 1
    assert store.get_ocr(MEDIA_ID, params=fetcher._ocr_params()) == _VLM_TEXT


def test_vlm_failure_keeps_tesseract_text_and_skips_the_cache(
    tmp_path,
    db,
    monkeypatch,
) -> None:
    """The next run must retry the VLM, so the poor result may not be pinned."""
    _fake_tesseract(monkeypatch, _TESS_TEXT_SHORT)
    fetcher = _fetcher(tmp_path, db, vlm_enabled=True)
    fetcher._vlm = FakeVlmClient(error=VlmOcrError("ollama is down"))
    store = MediaStore(tmp_path / "media")

    text = fetcher._ocr_with_cache(store, MEDIA_ID, b"synthetic", "png")

    assert text == _TESS_TEXT_SHORT
    assert store.get_ocr(MEDIA_ID, params=fetcher._ocr_params()) is None


def test_vlm_disabled_ignores_even_an_injected_client(
    tmp_path,
    db,
    monkeypatch,
) -> None:
    _fake_tesseract(monkeypatch, _TESS_TEXT_SHORT)
    fetcher = _fetcher(tmp_path, db)  # vlm_enabled defaults to False
    fetcher._vlm = FakeVlmClient()
    store = MediaStore(tmp_path / "media")

    text = fetcher._ocr_with_cache(store, MEDIA_ID, b"synthetic", "png")

    assert text == _TESS_TEXT_SHORT
    assert fetcher._vlm.calls == 0
    assert store.get_ocr(MEDIA_ID, params=LEGACY_FINGERPRINT) == _TESS_TEXT_SHORT


def test_tesseract_engine_failure_still_returns_empty_without_vlm(
    tmp_path,
    db,
    monkeypatch,
) -> None:
    """None from the engine means failure: no VLM, no cache (unchanged rule)."""
    monkeypatch.setattr(zip_fetcher_module, "_ocr_image_bytes", lambda data, lang: None)
    fetcher = _fetcher(tmp_path, db, vlm_enabled=True)
    fetcher._vlm = FakeVlmClient()
    store = MediaStore(tmp_path / "media")

    text = fetcher._ocr_with_cache(store, MEDIA_ID, b"synthetic", "png")

    assert text == ""
    assert fetcher._vlm.calls == 0
    assert store.get_ocr(MEDIA_ID, params=fetcher._ocr_params()) is None
