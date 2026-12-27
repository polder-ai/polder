"""Tests for the OCR cache in the attachment harvest.

The MediaStore is content-addressed, so the same image bytes always land on
the same `media_id`. Re-parsing an unchanged backup must therefore reuse the
cached OCR text instead of paying for Tesseract a second time — and must
produce byte-identical `full_text`, which is what keeps this change free of an
`EXTRACTION_VERSION` bump.

Tesseract itself is never invoked: `pytesseract.image_to_string` is replaced by
a counting stub, so these tests pass with or without the binary installed. Only
synthetic bytes are used.
"""

from __future__ import annotations

import io
import os
import random
import zipfile
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest

from polder_agent_jira.config import MediaConfig, Settings, StorageConfig
from polder_agent_jira.fetcher.zip_fetcher import ZipFetcher, ocr_params_fingerprint
from polder_agent_jira.storage.database import Database
from polder_sdk.mediastore import OCR_SIDECAR_SUFFIX, MediaStore

OCR_TEXT = "ERROR 500"
PROJECT_ID = "10000"
ISSUE_ID = "20001"
ATTACHMENT_ID = "30001"

ENTITIES_XML = f"""<?xml version="1.0" encoding="UTF-8"?>
<entity-engine-xml>
  <Project id="{PROJECT_ID}" key="TEST" name="Test project" lead="alice"/>
  <IssueType id="1" name="Bug"/>
  <Status id="1" name="Open"/>
  <Priority id="3" name="Medium"/>
  <Issue id="{ISSUE_ID}" key="TEST-1" project="{PROJECT_ID}" type="1" status="1"
         priority="3" reporter="alice" assignee="bob"
         summary="Error" description="See !screen_shot_1.png|thumbnail!."
         created="2026-01-01 10:00:00.0" updated="2026-01-02 11:00:00.0"/>
  <FileAttachment id="{ATTACHMENT_ID}" issue="{ISSUE_ID}"
                  filename="screen_shot_1.png" mimetype="image/png"/>
</entity-engine-xml>
"""


class OcrSpy:
    """Counting stand-in for `pytesseract.image_to_string`."""

    def __init__(self, text: str = OCR_TEXT) -> None:
        self.text = text
        self.calls = 0
        self.langs: list[str] = []
        self.error: Exception | None = None

    def __call__(self, *args, **kwargs) -> str:
        self.calls += 1
        self.langs.append(kwargs.get("lang", ""))
        if self.error is not None:
            raise self.error
        return self.text


def _noise_png(width: int = 120, height: int = 120, seed: int = 5) -> bytes:
    from PIL import Image

    raw = random.Random(seed).randbytes(width * height * 3)
    buf = io.BytesIO()
    Image.frombytes("RGB", (width, height), raw).save(buf, format="PNG")
    return buf.getvalue()


def _build_backup_zip(target_dir: Path) -> Path:
    target_dir.mkdir(parents=True, exist_ok=True)
    zip_path = target_dir / "backup-test.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("entities.xml", ENTITIES_XML)
        zf.writestr(
            f"attachments/{PROJECT_ID}/{ISSUE_ID}/{ATTACHMENT_ID}",
            _noise_png(),
        )
    return zip_path


def _settings(media_root: Path, **overrides) -> Settings:
    return Settings(
        storage=StorageConfig(database_path=":memory:"),
        media=MediaConfig(dir=str(media_root), **overrides),
    )


@pytest.fixture(autouse=True)
def pinned_tesseract_version(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin the engine version so the fingerprint does not depend on the host."""
    monkeypatch.setattr("polder_agent_jira.fetcher.zip_fetcher._TESS_VERSION", "5.0.0-test")


@pytest.fixture
def spy(monkeypatch: pytest.MonkeyPatch) -> OcrSpy:
    import pytesseract

    stub = OcrSpy()
    monkeypatch.setattr(pytesseract, "image_to_string", stub)
    return stub


@pytest.fixture
def db() -> Iterator[Database]:
    database = Database(":memory:")
    database.initialize()
    yield database
    database.close()


def _full_text(database: Database) -> str:
    row = database._get_conn().execute("SELECT full_text FROM issues").fetchone()
    return row["full_text"]


def _media_id(database: Database) -> str:
    return database._get_conn().execute("SELECT media_id FROM media").fetchone()["media_id"]


def test_first_parse_runs_ocr_and_writes_the_sidecar(
    tmp_path: Path,
    db: Database,
    spy: OcrSpy,
) -> None:
    exports = tmp_path / "exports"
    _build_backup_zip(exports)
    media_root = tmp_path / "media"

    fetcher = ZipFetcher(_settings(media_root), db, exports_dir=exports)
    fetcher.fetch()

    assert spy.calls == 1
    assert fetcher.media_counters.ocr_ran == 1
    assert fetcher.media_counters.ocr_cache_hits == 0

    media_id = _media_id(db)
    sidecar = media_root / media_id[:2] / f"{media_id}{OCR_SIDECAR_SUFFIX}"
    assert sidecar.is_file()
    assert (
        MediaStore(media_root).get_ocr(
            media_id,
            params=ocr_params_fingerprint(),
        )
        == OCR_TEXT
    )


def test_second_parse_reuses_the_cache_and_keeps_full_text_identical(
    tmp_path: Path,
    db: Database,
    spy: OcrSpy,
) -> None:
    exports = tmp_path / "exports"
    _build_backup_zip(exports)
    settings = _settings(tmp_path / "media")

    first = ZipFetcher(settings, db, exports_dir=exports)
    first.fetch()
    text_before = _full_text(db)
    assert spy.calls == 1

    # Make the engine explode: a second parse may not reach it at all.
    spy.error = OSError("tesseract must not be called again")
    second = ZipFetcher(settings, db, exports_dir=exports)
    second.fetch()

    assert spy.calls == 1, "Tesseract ran zero times on the second parse"
    assert second.media_counters.ocr_cache_hits == 1
    assert second.media_counters.ocr_ran == 0
    assert _full_text(db) == text_before, "cached OCR must keep full_text identical"


def test_empty_ocr_result_is_cached_too(
    tmp_path: Path,
    db: Database,
    spy: OcrSpy,
) -> None:
    """An image without readable text must not be re-OCR'd every run."""
    spy.text = "   "
    exports = tmp_path / "exports"
    _build_backup_zip(exports)
    settings = _settings(tmp_path / "media")

    ZipFetcher(settings, db, exports_dir=exports).fetch()
    assert spy.calls == 1

    second = ZipFetcher(settings, db, exports_dir=exports)
    second.fetch()

    assert spy.calls == 1
    assert second.media_counters.ocr_cache_hits == 1
    assert _media_id(db)  # image itself is still stored


def test_engine_failure_is_not_cached(
    tmp_path: Path,
    db: Database,
    spy: OcrSpy,
) -> None:
    """A crashed Tesseract must not be recorded as 'this image has no text'."""
    spy.error = OSError("tesseract is not installed")
    exports = tmp_path / "exports"
    _build_backup_zip(exports)
    settings = _settings(tmp_path / "media")

    ZipFetcher(settings, db, exports_dir=exports).fetch()
    assert spy.calls == 1

    media_id = _media_id(db)
    assert (
        MediaStore(tmp_path / "media").get_ocr(
            media_id,
            params=ocr_params_fingerprint(),
        )
        is None
    )

    spy.error = None
    second = ZipFetcher(settings, db, exports_dir=exports)
    second.fetch()

    assert spy.calls == 2, "the failure must not have poisoned the cache"
    assert second.media_counters.ocr_ran == 1
    assert second.media_counters.ocr_cache_hits == 0


def test_changed_ocr_parameters_invalidate_the_cache(
    tmp_path: Path,
    db: Database,
    spy: OcrSpy,
) -> None:
    exports = tmp_path / "exports"
    _build_backup_zip(exports)
    settings = _settings(tmp_path / "media")

    ZipFetcher(settings, db, exports_dir=exports).fetch()
    assert spy.calls == 1
    assert spy.langs == ["eng"]

    # A different language set produces a different fingerprint.
    second = ZipFetcher(
        _settings(tmp_path / "media", ocr_languages=["eng", "deu"]), db, exports_dir=exports
    )
    second.fetch()

    assert spy.calls == 2
    assert spy.langs == ["eng", "eng+deu"]
    assert second.media_counters.ocr_cache_hits == 0
    assert second.media_counters.ocr_ran == 1


def test_fingerprint_names_engine_language_and_psm() -> None:
    fingerprint = ocr_params_fingerprint()
    assert fingerprint.startswith("tesseract-")
    assert "|eng|" in fingerprint
    assert "--psm 6" in fingerprint
    assert "|eng+deu|" in ocr_params_fingerprint(languages=["eng", "deu"])


def test_ocr_disabled_never_touches_the_cache(
    tmp_path: Path,
    db: Database,
    spy: OcrSpy,
) -> None:
    exports = tmp_path / "exports"
    _build_backup_zip(exports)
    media_root = tmp_path / "media"

    fetcher = ZipFetcher(
        _settings(media_root, ocr_enabled=False),
        db,
        exports_dir=exports,
    )
    fetcher.fetch()

    assert spy.calls == 0
    assert fetcher.media_counters.ocr_ran == 0
    assert fetcher.media_counters.ocr_cache_hits == 0
    media_id = _media_id(db)
    assert not (media_root / media_id[:2] / f"{media_id}{OCR_SIDECAR_SUFFIX}").exists()


def test_the_tesseract_binary_comes_from_the_configuration(
    tmp_path: Path, db: Database, spy: OcrSpy, monkeypatch: pytest.MonkeyPatch
) -> None:
    """media.tesseract_path selects the binary; empty means a PATH lookup."""
    import pytesseract

    from polder_agent_jira.fetcher import zip_fetcher

    # Restore both module globals afterwards, whichever pytesseract is in use.
    monkeypatch.setattr(zip_fetcher, "_tesseract", zip_fetcher._tesseract)
    monkeypatch.setattr(
        pytesseract.pytesseract, "tesseract_cmd", pytesseract.pytesseract.tesseract_cmd
    )
    exports = tmp_path / "exports"
    _build_backup_zip(exports)

    custom = "/opt/ocr/bin/tesseract"
    ZipFetcher(
        _settings(tmp_path / "media", tesseract_path=custom), db, exports_dir=exports
    ).fetch()
    assert spy.calls == 1
    assert pytesseract.pytesseract.tesseract_cmd == custom

    ZipFetcher(_settings(tmp_path / "other-media"), db, exports_dir=exports)
    assert zip_fetcher._tesseract.command == "tesseract"


def test_the_bundled_tesseract_reads_with_its_own_language_data(
    tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In a Polder bundle, not a Tesseract that happens to be on PATH (ADR 0029)."""
    import pytesseract

    from polder_agent_jira.fetcher import zip_fetcher
    from polder_sdk import tesseract

    program = tmp_path / "bundle" / "tesseract"
    program.parent.mkdir()
    program.write_bytes(b"")
    tessdata = program.parent / "tessdata"
    monkeypatch.setattr(
        tesseract,
        "current_bundle",
        lambda: SimpleNamespace(tesseract=program, tessdata_dir=tessdata),
    )
    monkeypatch.delenv("TESSDATA_PREFIX", raising=False)
    monkeypatch.setattr(zip_fetcher, "_tesseract", zip_fetcher._tesseract)
    monkeypatch.setattr(zip_fetcher, "_TESS_VERSION", None)
    monkeypatch.setattr(pytesseract.pytesseract, "tesseract_cmd", "tesseract")
    monkeypatch.setattr(zip_fetcher, "_timeout_s", zip_fetcher._timeout_s)
    calls: list[tuple[str, str, str | None, object]] = []

    def ask(found: tesseract.Tesseract, option: str, timeout_s: object) -> str:
        calls.append((option, found.command, str(found.tessdata), timeout_s))
        return "tesseract 5.5.6-12-gabc\n leptonica-1.87.0\n"

    def read(_image: object, timeout: object, **_options: object) -> str:
        inner = pytesseract.pytesseract
        calls.append(("read", inner.tesseract_cmd, inner.environ["TESSDATA_PREFIX"], timeout))
        return OCR_TEXT

    monkeypatch.setattr(tesseract.Tesseract, "_ask", ask)
    monkeypatch.setattr(pytesseract, "image_to_string", read)
    exports = tmp_path / "exports"
    _build_backup_zip(exports)

    ZipFetcher(_settings(tmp_path / "media", ocr_timeout_s=7), db, exports_dir=exports).fetch()

    assert calls == [
        ("--version", str(program), str(tessdata), 7),
        ("read", str(program), str(tessdata), 7),
    ]
    assert zip_fetcher.ocr_params_fingerprint().startswith("tesseract-5.5.6|")
    assert "TESSDATA_PREFIX" not in os.environ
