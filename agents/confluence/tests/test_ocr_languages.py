"""Tesseract languages come from ``ocr.languages`` and join the OCR cache fingerprint.

No Tesseract binary is needed: ``_run_tesseract`` is replaced by a fake that records the
``lang`` argument, and the image is a blank PNG made by the test.
"""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from polder_agent_confluence.config import Settings, load_config
from polder_agent_confluence.fetcher.zip_fetcher import ZipFetcher
from polder_agent_confluence.processor import content_extractor
from polder_agent_confluence.processor.content_extractor import (
    extract_attachment_text,
    ocr_params_fingerprint,
)
from polder_agent_confluence.storage.database import Database


@pytest.fixture
def png(tmp_path: Path) -> Path:
    from PIL import Image

    path = tmp_path / "screen.png"
    Image.new("RGB", (80, 40), (255, 255, 255)).save(path, format="PNG")
    return path


@pytest.fixture
def seen_langs(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    seen: list[str] = []

    def _fake(path: str, lang: str) -> str:
        seen.append(lang)
        return "text"

    monkeypatch.setattr(content_extractor, "_run_tesseract", _fake)
    return seen


def test_the_default_is_english_only() -> None:
    assert Settings().ocr.languages == ["eng"]
    assert ocr_params_fingerprint() == "tesseract|lang=eng|psm=6"


def test_languages_are_read_from_the_configuration(tmp_path: Path) -> None:
    config = tmp_path / "config.yaml"
    config.write_text(
        textwrap.dedent(
            """
            ocr:
              languages: ["eng", "deu"]
            """
        ),
        encoding="utf-8",
    )
    assert load_config(config).ocr.languages == ["eng", "deu"]


def test_languages_join_the_fingerprint() -> None:
    assert ocr_params_fingerprint(languages=["eng", "deu"]) == "tesseract|lang=eng+deu|psm=6"
    assert (
        ocr_params_fingerprint(
            vlm_enabled=True, vlm_model="qwen3-vl:8b", vlm_min_chars=32, languages=["fra"]
        )
        == "tesseract|lang=fra|psm=6|vlm|qwen3-vl:8b|32"
    )


def test_attachment_ocr_runs_with_the_configured_languages(
    png: Path, seen_langs: list[str]
) -> None:
    extract_attachment_text(png, "image/png", "screen.png", ocr_languages=["eng", "deu"])
    extract_attachment_text(png, "image/png", "screen.png")
    assert seen_langs == ["eng+deu", "eng"]


def test_the_fetcher_fingerprints_the_configured_languages(tmp_path: Path) -> None:
    settings = Settings()
    settings.ocr.languages = ["eng", "deu"]
    db = Database(":memory:")
    db.initialize()
    fetcher = ZipFetcher(settings, db, exports_dir=tmp_path, media_dir=tmp_path / "media")
    assert fetcher._ocr_params() == "tesseract|lang=eng+deu|psm=6"
