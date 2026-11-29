"""Tests for the media counters and the OCR reuse through the MediaStore.

Every image is generated in-process; no export, database or media store from
the machine is touched.
"""

from __future__ import annotations

import io
import logging
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest

from polder_agent_confluence.config import Settings
from polder_agent_confluence.fetcher.zip_fetcher import MediaCounters, ZipFetcher
from polder_agent_confluence.processor import content_extractor
from polder_agent_confluence.processor.content_extractor import (
    extract_attachment_text,
    ocr_params_fingerprint,
)
from polder_agent_confluence.storage.database import Database

_OCR_TEXT = "File > Options > Signatures"


def _noisy_png(width: int, height: int) -> bytes:
    """A PNG that does not compress away, so it can clear the min_bytes filter."""
    from PIL import Image

    rng = np.random.default_rng(seed=7)
    pixels = rng.integers(0, 256, size=(height, width, 3), dtype=np.uint8)
    buf = io.BytesIO()
    Image.fromarray(pixels, mode="RGB").save(buf, format="PNG")
    return buf.getvalue()


def _tiny_png() -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (40, 40), (255, 255, 255)).save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture
def fetcher(tmp_path: Path):
    db = Database(":memory:")
    db.initialize()
    return ZipFetcher(
        Settings(),
        db,
        exports_dir=tmp_path,
        media_dir=tmp_path / "media",
    )


def _write(tmp_path: Path, name: str, data: bytes) -> str:
    path = tmp_path / name
    path.write_bytes(data)
    return str(path)


# --- harvest counters ------------------------------------------------------


def test_harvested_images_are_counted(fetcher, tmp_path: Path) -> None:
    data = _noisy_png(200, 150)
    path = _write(tmp_path, "screenshot.png", data)

    assert fetcher._harvest_image(path, "screenshot.png", len(data)) is not None
    assert fetcher.counters.harvested == 1
    assert fetcher.counters.dropped_total == 0


def test_every_filter_reason_is_counted_separately(fetcher, tmp_path: Path) -> None:
    cfg = fetcher.settings.media

    small = _tiny_png()
    fetcher._harvest_image(_write(tmp_path, "icon.png", small), "icon.png", len(small))

    narrow = _noisy_png(48, 48)
    assert len(narrow) > cfg.min_bytes  # only the pixel filter can reject it
    fetcher._harvest_image(_write(tmp_path, "thumb.png", narrow), "thumb.png", len(narrow))

    big = _noisy_png(200, 150)
    fetcher._harvest_image(_write(tmp_path, "huge.png", big), "huge.png", cfg.max_bytes + 1)

    fetcher._harvest_image(_write(tmp_path, "old.bmp", big), "old.bmp", len(big))

    garbage = b"not an image" + b"\x00" * cfg.min_bytes
    fetcher._harvest_image(_write(tmp_path, "broken.png", garbage), "broken.png", len(garbage))

    cfg.max_pixels = 1000  # 200x150 is 30_000 pixels
    fetcher._harvest_image(_write(tmp_path, "wide.png", big), "wide.png", len(big))

    assert fetcher.counters.harvested == 0
    assert fetcher.counters.dropped == {
        "allowed_ext": 1,
        "min_bytes": 1,
        "max_bytes": 1,
        "max_pixels": 1,
        "undecodable": 1,
        "min_dimensions": 1,
    }


def test_undecodable_image_is_refused_instead_of_stored(fetcher, tmp_path: Path) -> None:
    """Fail closed: no dimensions means no harvest.

    This branch used to fall through to the store because the min_dimensions
    filter sat behind an `is not None` check — so a truncated header or a
    decompression bomb, the two cases that most deserve refusing, were exactly
    the ones that got in and went on to Tesseract.
    """
    data = b"\x89PNG\r\n\x1a\n" + b"\x00" * 20_000  # PNG magic, no valid IHDR

    assert (
        fetcher._harvest_image(_write(tmp_path, "trunc.png", data), "trunc.png", len(data)) is None
    )
    assert fetcher.counters.dropped["undecodable"] == 1
    assert fetcher.counters.harvested == 0


def test_vector_images_keep_their_pass_through(fetcher, tmp_path: Path) -> None:
    """SVG has no raster dimensions; refusing it as undecodable would be wrong."""
    svg = (
        b'<svg xmlns="http://www.w3.org/2000/svg" width="200" height="150">'
        + b"<!--"
        + b"x" * 20_000
        + b"--></svg>"
    )

    assert (
        fetcher._harvest_image(_write(tmp_path, "logo.svg", svg), "logo.svg", len(svg)) is not None
    )
    assert fetcher.counters.harvested == 1
    assert fetcher.counters.dropped_total == 0


def test_oversized_image_is_not_ocred_although_max_bytes_allows_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """media.max_bytes never governed OCR — this is the gap it left open.

    extract_attachment_text dispatches on attachment size and extension alone,
    alongside the harvest filter rather than behind it, so an image the harvest
    rejected still reached Tesseract. And _run_tesseract converts to RGBA,
    composites onto a white background and converts back: three full buffers,
    which for a flat 10000x7000 diagram (a few MB on disk) is ~750 MB peak.
    """
    calls: list[str] = []
    monkeypatch.setattr(
        content_extractor, "_run_tesseract", lambda path, lang: calls.append(path) or _OCR_TEXT
    )

    image = tmp_path / "diagram.png"
    image.write_bytes(_noisy_png(200, 150))  # 30_000 pixels

    refused = extract_attachment_text(str(image), "image/png", "diagram.png", max_pixels=1000)
    assert refused == ""
    assert calls == [], "the decode must not happen at all"

    allowed = extract_attachment_text(str(image), "image/png", "diagram.png", max_pixels=50_000)
    assert allowed == _OCR_TEXT
    assert len(calls) == 1


def test_document_attachments_are_not_counted_as_extension_drops(fetcher, tmp_path: Path) -> None:
    # A PDF is not an image candidate at all; counting it would drown out a
    # genuinely too-strict allowed_ext setting.
    data = b"%PDF-1.4\n" + b"x" * 20_000
    fetcher._harvest_image(_write(tmp_path, "beleid.pdf", data), "beleid.pdf", len(data))

    assert fetcher.counters.dropped["allowed_ext"] == 0
    assert fetcher.counters.dropped_total == 0


def test_summary_line_shows_every_reason_including_the_zeroes() -> None:
    counters = MediaCounters()
    counters.harvested = 3
    counters.ocr_run = 2
    counters.ocr_cached = 1
    counters.drop("min_bytes")

    summary = counters.summary()
    assert "harvested=3" in summary
    assert "ocr=2" in summary
    assert "ocr_cached=1" in summary
    assert "dropped=1" in summary
    for reason in (
        "allowed_ext=0",
        "min_bytes=1",
        "max_bytes=0",
        "max_pixels=0",
        "undecodable=0",
        "min_dimensions=0",
    ):
        assert reason in summary


def test_orchestrator_logs_one_media_summary_per_run(tmp_path: Path, caplog) -> None:
    from polder_agent_confluence.pipeline.orchestrator import Orchestrator

    exports = tmp_path / "exports"
    exports.mkdir()
    db = Database(":memory:")
    db.initialize()

    settings = Settings()
    settings.media.dir = str(tmp_path / "media")
    settings.loose_files.enabled = False

    with caplog.at_level(logging.INFO, logger="confluence.pipeline.orchestrator"):
        result = Orchestrator(settings, db, project_root=tmp_path).run(exports_dir=exports)

    lines = [r.getMessage() for r in caplog.records if "Media summary" in r.getMessage()]
    assert len(lines) == 1
    assert "harvested=0" in lines[0]
    assert "min_dimensions=0" in lines[0]
    assert result.media_summary == lines[0].split("| ", 1)[1]


# --- OCR cache -------------------------------------------------------------


class _FakeStore:
    """MediaStore stand-in implementing the OCR sidecar contract."""

    def __init__(self) -> None:
        self.entries: dict[tuple[str, str], str] = {}
        self.reads = 0
        self.writes = 0

    def get_ocr(self, media_id: str, *, params: str = "") -> str | None:
        self.reads += 1
        return self.entries.get((media_id, params))

    def put_ocr(self, media_id: str, text: str, *, params: str = "") -> None:
        self.writes += 1
        self.entries[(media_id, params)] = text


class _LegacyStore:
    """MediaStore without the OCR sidecar methods (an older store)."""


def _cache(store, counters: MediaCounters | None = None, media_id: str = "a" * 64):
    from polder_agent_confluence.fetcher.zip_fetcher import _MediaStoreOcrCache

    return _MediaStoreOcrCache(
        store=store,
        media_id=media_id,
        params=ocr_params_fingerprint(),
        counters=counters,
    )


@pytest.fixture
def image(tmp_path: Path) -> str:
    return _write(tmp_path, "signature.png", _noisy_png(200, 150))


def test_first_pass_ocrs_and_stores_the_result(image) -> None:
    store, counters = _FakeStore(), MediaCounters()
    calls: list[str] = []

    def _fake_ocr(path: str, lang: str) -> str:
        calls.append(path)
        return _OCR_TEXT

    with patch.object(content_extractor, "_run_tesseract", _fake_ocr):
        text = extract_attachment_text(
            image, "image/png", "signature.png", ocr_cache=_cache(store, counters)
        )

    assert text == _OCR_TEXT
    assert len(calls) == 1
    assert store.writes == 1
    assert counters.ocr_run == 1
    assert counters.ocr_cached == 0


def test_second_pass_never_reaches_tesseract(image) -> None:
    store, counters = _FakeStore(), MediaCounters()

    def _fake_ocr(path: str, lang: str) -> str:
        return _OCR_TEXT

    with patch.object(content_extractor, "_run_tesseract", _fake_ocr):
        first = extract_attachment_text(
            image, "image/png", "signature.png", ocr_cache=_cache(store, counters)
        )

    def _explode(path: str, lang: str) -> str:
        raise AssertionError("Tesseract must not run for cached bytes")

    with patch.object(content_extractor, "_run_tesseract", _explode):
        second = extract_attachment_text(
            image, "image/png", "signature.png", ocr_cache=_cache(store, counters)
        )

    # Byte-identical text, so full_text (and its markers) cannot shift.
    assert second == first == _OCR_TEXT
    assert store.writes == 1
    assert counters.ocr_run == 1
    assert counters.ocr_cached == 1


def test_a_cached_empty_result_is_honored(image) -> None:
    """An image without text is cached as '' and must not be OCR'd again."""
    store, counters = _FakeStore(), MediaCounters()

    with patch.object(content_extractor, "_run_tesseract", lambda path, lang: ""):
        assert (
            extract_attachment_text(
                image, "image/png", "signature.png", ocr_cache=_cache(store, counters)
            )
            == ""
        )

    def _explode(path: str, lang: str) -> str:
        raise AssertionError("an empty cached result still counts as cached")

    with patch.object(content_extractor, "_run_tesseract", _explode):
        assert (
            extract_attachment_text(
                image, "image/png", "signature.png", ocr_cache=_cache(store, counters)
            )
            == ""
        )
    assert counters.ocr_cached == 1


def test_changed_ocr_parameters_invalidate_the_cache(image) -> None:
    store = _FakeStore()
    store.entries[("a" * 64, "tesseract|lang=fra|psm=6")] = "vieux texte"

    with patch.object(content_extractor, "_run_tesseract", lambda path, lang: _OCR_TEXT):
        text = extract_attachment_text(image, "image/png", "signature.png", ocr_cache=_cache(store))

    assert text == _OCR_TEXT
    assert store.entries[("a" * 64, ocr_params_fingerprint())] == _OCR_TEXT


def test_a_failed_ocr_run_is_not_cached(image) -> None:
    """A missing Tesseract binary must not pin an empty text to these bytes."""
    store, counters = _FakeStore(), MediaCounters()

    def _broken(path: str, lang: str) -> str:
        raise RuntimeError("tesseract is not installed")

    with patch.object(content_extractor, "_run_tesseract", _broken):
        assert (
            extract_attachment_text(
                image, "image/png", "signature.png", ocr_cache=_cache(store, counters)
            )
            == ""
        )

    assert store.writes == 0
    assert counters.ocr_run == 1


def test_a_store_without_the_ocr_sidecar_api_still_ocrs(image) -> None:
    counters = MediaCounters()
    with patch.object(content_extractor, "_run_tesseract", lambda path, lang: _OCR_TEXT):
        assert (
            extract_attachment_text(
                image, "image/png", "signature.png", ocr_cache=_cache(_LegacyStore(), counters)
            )
            == _OCR_TEXT
        )
    assert counters.ocr_run == 1
    assert counters.ocr_cached == 0


def test_without_a_cache_the_old_path_is_used(image) -> None:
    with patch.object(content_extractor, "_run_tesseract", lambda path, lang: _OCR_TEXT):
        assert extract_attachment_text(image, "image/png", "signature.png") == _OCR_TEXT


def test_the_fingerprint_names_engine_lang_and_psm() -> None:
    fingerprint = ocr_params_fingerprint()
    assert fingerprint == "tesseract|lang=eng|psm=6"


def test_a_second_parse_of_the_same_attachment_skips_tesseract(tmp_path: Path) -> None:
    """OCR cache acceptance: same bytes, zero OCR runs, byte-identical full_text."""
    from polder_sdk.mediastore import MediaStore

    class _CachingStore(MediaStore):
        """Real store plus the OCR sidecar, kept in memory."""

        def __init__(self, root):
            super().__init__(root)
            self.sidecars: dict[tuple[str, str], str] = {}

        def get_ocr(self, media_id: str, *, params: str = "") -> str | None:
            return self.sidecars.get((media_id, params))

        def put_ocr(self, media_id: str, text: str, *, params: str = "") -> None:
            self.sidecars[(media_id, params)] = text

    attachments = tmp_path / "unzipped" / "attachments"
    attachments.mkdir(parents=True)
    image_path = attachments / "signature.png"
    image_path.write_bytes(_noisy_png(200, 150))

    store = _CachingStore(tmp_path / "media")
    calls: list[str] = []

    def _counting_ocr(path: str, lang: str) -> str:
        calls.append(path)
        return _OCR_TEXT

    def _parse() -> tuple[str, MediaCounters]:
        db = Database(":memory:")
        db.initialize()
        fetcher = ZipFetcher(Settings(), db, exports_dir=tmp_path, media_dir=tmp_path / "media")
        fetcher._media_store = store
        with patch.object(content_extractor, "_run_tesseract", _counting_ocr):
            item = fetcher._prepare_attachment(
                {
                    "attachment_id": "9001",
                    "file_name": "signature.png",
                    "content_type": "image/png",
                },
                attachments.parent,
                {"signature.png": [str(image_path)]},
                "12345",
                0,
                {},
                "HANDBOOK.zip",
            )
        db.close()
        return item.full_text, fetcher.counters

    first_text, first_counters = _parse()
    second_text, second_counters = _parse()

    assert len(calls) == 1  # only the first pass OCR'd
    assert second_text == first_text == _OCR_TEXT  # identical -> full_text stable
    assert (first_counters.ocr_run, first_counters.ocr_cached) == (1, 0)
    assert (second_counters.ocr_run, second_counters.ocr_cached) == (0, 1)
    assert first_counters.harvested == second_counters.harvested == 1


def test_the_real_mediastore_satisfies_the_cache_contract(tmp_path: Path) -> None:
    """End-to-end against polder_sdk.mediastore itself."""
    from polder_sdk.mediastore import MediaStore

    store = MediaStore(tmp_path / "media")
    if not hasattr(store, "get_ocr"):
        pytest.skip("polder_sdk.mediastore predates the OCR sidecar")

    record = store.put(_noisy_png(200, 150), ext="png")
    path = _write(tmp_path, "signature.png", _noisy_png(200, 150))
    counters = MediaCounters()

    from polder_agent_confluence.fetcher.zip_fetcher import _MediaStoreOcrCache

    def _cache_for() -> _MediaStoreOcrCache:
        return _MediaStoreOcrCache(
            store=store,
            media_id=record.media_id,
            params=ocr_params_fingerprint(),
            counters=counters,
        )

    with patch.object(content_extractor, "_run_tesseract", lambda p, lang: _OCR_TEXT):
        first = extract_attachment_text(path, "image/png", "signature.png", ocr_cache=_cache_for())

    def _explode(p: str, lang: str) -> str:
        raise AssertionError("the sidecar should have satisfied this call")

    with patch.object(content_extractor, "_run_tesseract", _explode):
        second = extract_attachment_text(path, "image/png", "signature.png", ocr_cache=_cache_for())

    assert second == first == _OCR_TEXT
    assert (counters.ocr_run, counters.ocr_cached) == (1, 1)


def test_the_fetcher_builds_a_cache_only_for_harvested_images(fetcher, tmp_path: Path) -> None:
    data = _noisy_png(200, 150)
    record = fetcher._harvest_image(_write(tmp_path, "a.png", data), "a.png", len(data))

    cache = fetcher._ocr_cache_for(record)
    assert cache is not None
    assert cache.media_id == record.media_id
    assert cache.params == ocr_params_fingerprint()
    assert cache.counters is fetcher.counters
    assert fetcher._ocr_cache_for(None) is None
