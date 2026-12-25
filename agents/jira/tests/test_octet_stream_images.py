"""Tests for the octet-stream attachment fallback.

Older Jira versions record a pasted screenshot with a missing, empty or
generic binary mimetype. Selecting attachments on `image/*` alone therefore
skipped exactly the inline screenshots that explain an issue. The fallback
qualifies such an attachment on its file-name extension and then lets a
magic-byte check on the leading bytes decide — the name is a claim, the
bytes are the evidence.

Everything runs on a synthetic mini backup ZIP built inside the test, never
on a real export, and Tesseract is monkeypatched away.
"""

from __future__ import annotations

import io
import random
import zipfile
import zlib
from collections.abc import Iterator
from pathlib import Path

import pytest

from polder_agent_jira.config import MediaConfig, Settings, StorageConfig
from polder_agent_jira.fetcher import zip_fetcher
from polder_agent_jira.fetcher.zip_fetcher import ZipFetcher, sniff_image_ext
from polder_agent_jira.processor.content_extractor import IMAGE_MARKER_LABEL as MARKER
from polder_agent_jira.storage.database import Database
from polder_sdk.mediastore import MediaStore

OCR_TEXT = "ERROR 500\nclick Save"
OCR_EXCERPT = "ERROR 500 click Save"

PROJECT_ID = "10000"
ISSUE_ID = "20001"

OCTET = "application/octet-stream"

# id, file name, mimetype (None = attribute absent from the XML entirely)
PASTED_PNG = ("30001", "pasted-image-1.png", OCTET)
NO_MIME_JPG = ("30002", "screen-capture.jpg", None)
EMPTY_MIME_JPEG = ("30003", "empty-mime.jpeg", "")
GARBAGE_PNG = ("30004", "fake-screenshot.png", OCTET)
REAL_PDF = ("30005", "manual.pdf", "binary/octet-stream")
PDF_NAMED_PNG = ("30006", "report.png", OCTET)
TIFF_NAME = ("30007", "scan.tiff", OCTET)
DECLARED_IMAGE = ("30008", "pasted-image-2", "image/png")

_ATTACHMENTS = [
    PASTED_PNG,
    NO_MIME_JPG,
    EMPTY_MIME_JPEG,
    GARBAGE_PNG,
    REAL_PDF,
    PDF_NAMED_PNG,
    TIFF_NAME,
    DECLARED_IMAGE,
]


def _noise_png(width: int, height: int, seed: int = 7) -> bytes:
    """Deterministic incompressible PNG — large enough to clear min_bytes."""
    from PIL import Image

    raw = random.Random(seed).randbytes(width * height * 3)
    buf = io.BytesIO()
    Image.frombytes("RGB", (width, height), raw).save(buf, format="PNG")
    return buf.getvalue()


def _noise_jpeg(width: int, height: int, seed: int = 11) -> bytes:
    """Deterministic JPEG; noise at quality 95 stays well above min_bytes."""
    from PIL import Image

    raw = random.Random(seed).randbytes(width * height * 3)
    buf = io.BytesIO()
    Image.frombytes("RGB", (width, height), raw).save(buf, format="JPEG", quality=95)
    return buf.getvalue()


def _garbage(seed: int = 3) -> bytes:
    """Bytes that are big enough to pass every size filter but are no image."""
    return b"NOT-AN-IMAGE" + random.Random(seed).randbytes(9000)


def _pdf_bytes() -> bytes:
    return b"%PDF-1.4\n" + b"x" * 20000


def _attachment_xml(attachment_id: str, file_name: str, mime: str | None) -> str:
    mimetype = "" if mime is None else f' mimetype="{mime}"'
    return (
        f'  <FileAttachment id="{attachment_id}" issue="{ISSUE_ID}" '
        f'filename="{file_name}"{mimetype}/>\n'
    )


_ENTITIES_XML = (
    f"""<?xml version="1.0" encoding="UTF-8"?>
<entity-engine-xml>
  <Project id="{PROJECT_ID}" key="TEST" name="Test project" lead="alice"/>
  <IssueType id="1" name="Bug"/>
  <Status id="1" name="Open"/>
  <Priority id="3" name="Medium"/>
  <Issue id="{ISSUE_ID}" key="TEST-1" project="{PROJECT_ID}" type="1" status="1"
         priority="3" reporter="alice" assignee="bob"
         summary="Error when saving"
         description="See !pasted-image-1.png! and !screen-capture.jpg|thumbnail!."
         created="2026-01-01 10:00:00.0" updated="2026-01-02 11:00:00.0"/>
"""
    + "".join(_attachment_xml(aid, name, mime) for aid, name, mime in _ATTACHMENTS)
    + "</entity-engine-xml>\n"
)

_PAYLOADS: dict[str, bytes] = {
    PASTED_PNG[0]: _noise_png(200, 140, seed=1),
    NO_MIME_JPG[0]: _noise_jpeg(200, 160, seed=2),
    EMPTY_MIME_JPEG[0]: _noise_jpeg(180, 150, seed=3),
    GARBAGE_PNG[0]: _garbage(),
    REAL_PDF[0]: _pdf_bytes(),
    PDF_NAMED_PNG[0]: _pdf_bytes(),
    TIFF_NAME[0]: _noise_png(120, 120, seed=6),  # valid PNG bytes, wrong name
    DECLARED_IMAGE[0]: _noise_png(160, 120, seed=8),
}


def _build_backup_zip(target_dir: Path) -> Path:
    """Synthetic Jira system-backup ZIP exercising the whole octet-stream fallback."""
    target_dir.mkdir(parents=True, exist_ok=True)
    zip_path = target_dir / "backup-test.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("entities.xml", _ENTITIES_XML)
        for attachment_id, data in _PAYLOADS.items():
            zf.writestr(
                f"attachments/{PROJECT_ID}/{ISSUE_ID}/{attachment_id}",
                data,
            )
    return zip_path


def _settings(media_root: Path, **media_overrides) -> Settings:
    return Settings(
        storage=StorageConfig(database_path=":memory:"),
        media=MediaConfig(dir=str(media_root), **media_overrides),
    )


@pytest.fixture
def db() -> Iterator[Database]:
    database = Database(":memory:")
    database.initialize()
    yield database
    database.close()


@pytest.fixture
def fake_ocr(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replace Tesseract with a stub — no binary required."""
    import pytesseract

    monkeypatch.setattr(pytesseract, "image_to_string", lambda *a, **k: OCR_TEXT)
    monkeypatch.setattr("polder_agent_jira.fetcher.zip_fetcher._TESS_VERSION", "5.0.0-test")


@pytest.fixture
def sniffed(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record the attachment ids whose magic bytes were actually read."""
    seen: list[str] = []
    original = zip_fetcher._read_member_head

    def _spy(zf: zipfile.ZipFile, member: str) -> bytes:
        seen.append(member.rsplit("/", 1)[-1])
        return original(zf, member)

    monkeypatch.setattr(zip_fetcher, "_read_member_head", _spy)
    return seen


def _rows(database: Database, sql: str, params: tuple = ()) -> list[dict]:
    return [dict(r) for r in database._get_conn().execute(sql, params).fetchall()]


def _harvest(tmp_path: Path, database: Database, **media_overrides) -> ZipFetcher:
    exports = tmp_path / "exports"
    _build_backup_zip(exports)
    fetcher = ZipFetcher(
        _settings(tmp_path / "media", **media_overrides),
        database,
        exports_dir=exports,
    )
    fetcher.fetch()
    return fetcher


# --------------------------------------------------------------------------
# The magic-byte sniffer in isolation
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("head", "expected"),
    [
        (b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR", "png"),
        (b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01", "jpg"),
        (b"\xff\xd8\xff\xdb rest of a jpeg", "jpg"),
        (b"GIF87a\x10\x00\x10\x00", "gif"),
        (b"GIF89a\x10\x00\x10\x00", "gif"),
        (b"RIFF\x24\x00\x00\x00WEBPVP8 ", "webp"),
        (b"%PDF-1.7\n%\xe2\xe3\xcf\xd3", None),
        (b"PK\x03\x04 docx or xlsx", None),
        (b'<?xml version="1.0"?><svg', None),
        (b"II*\x00 tiff little endian", None),
        (b"", None),
        (b"\x89PN", None),  # truncated PNG signature
        (b"RIFF\x24\x00\x00\x00WAVEfmt ", None),  # RIFF, but audio
    ],
)
def test_sniff_image_ext(head: bytes, expected: str | None) -> None:
    assert sniff_image_ext(head) == expected


# --------------------------------------------------------------------------
# The fallback end to end
# --------------------------------------------------------------------------


def test_a_damaged_attachment_does_not_refuse_the_backup(
    tmp_path: Path, db: Database, fake_ocr, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A broken deflate stream raises zlib.error, not BadZipFile."""
    original = zipfile.ZipFile.read

    def _read(self: zipfile.ZipFile, name: str, pwd: bytes | None = None) -> bytes:
        if name.endswith(f"/{DECLARED_IMAGE[0]}"):
            raise zlib.error("Error -3 while decompressing data")
        return original(self, name, pwd)

    monkeypatch.setattr(zipfile.ZipFile, "read", _read)

    fetcher = _harvest(tmp_path, db)

    assert fetcher.failed_sources == []
    names = {r["file_name"] for r in db.get_media_for_issue("TEST-1")}
    assert PASTED_PNG[1] in names
    assert DECLARED_IMAGE[1] not in names


def test_octet_stream_png_is_harvested(
    tmp_path: Path,
    db: Database,
    fake_ocr,
) -> None:
    """The whole point of the fallback: a pasted screenshot with a useless mimetype."""
    _harvest(tmp_path, db)

    stored = {r["file_name"]: r for r in db.get_media_for_issue("TEST-1")}
    assert PASTED_PNG[1] in stored

    media = _rows(
        db,
        "SELECT * FROM media WHERE media_id = ?",
        (stored[PASTED_PNG[1]]["media_id"],),
    )[0]
    assert media["ext"] == "png"
    # Not "application/octet-stream": GET /media/{id} has to serve a type the
    # browser will actually render, and the bytes say PNG.
    assert media["mime"] == "image/png"
    assert (media["width"], media["height"]) == (200, 140)
    assert media["ocr_text"] == OCR_TEXT

    assert MediaStore(tmp_path / "media").find(media["media_id"]) is not None

    # The marker (with OCR text) is what makes this an EXTRACTION_VERSION bump.
    full_text = _rows(db, "SELECT full_text FROM issues")[0]["full_text"]
    assert f"[{MARKER}: {PASTED_PNG[1]} — {OCR_EXCERPT}]" in full_text
    assert f"!{PASTED_PNG[1]}!" not in full_text
    attachments = {r["attachment_id"]: r for r in _rows(db, "SELECT * FROM attachments")}
    assert attachments[PASTED_PNG[0]]["extracted_text"] == OCR_TEXT


def test_missing_and_empty_mimetype_with_jpeg_bytes_are_harvested(
    tmp_path: Path,
    db: Database,
    fake_ocr,
) -> None:
    """No mimetype attribute at all, and an empty one, both fall back."""
    _harvest(tmp_path, db)

    stored = {r["file_name"]: r for r in db.get_media_for_issue("TEST-1")}
    assert NO_MIME_JPG[1] in stored, "a missing mimetype must not skip an image"
    assert EMPTY_MIME_JPEG[1] in stored, "an empty mimetype must not skip an image"

    for file_name in (NO_MIME_JPG[1], EMPTY_MIME_JPEG[1]):
        media = _rows(
            db,
            "SELECT * FROM media WHERE media_id = ?",
            (stored[file_name]["media_id"],),
        )[0]
        # ".jpeg" and ".jpg" are the same format; the store keeps one spelling.
        assert media["ext"] == "jpg"
        assert media["mime"] == "image/jpeg"

    full_text = _rows(db, "SELECT full_text FROM issues")[0]["full_text"]
    assert f"[{MARKER}: {NO_MIME_JPG[1]} — {OCR_EXCERPT}]" in full_text


def test_image_name_with_garbage_bytes_is_a_magic_mismatch(
    tmp_path: Path,
    db: Database,
    fake_ocr,
) -> None:
    """An extension is a claim — bytes that are not an image end the story."""
    fetcher = _harvest(tmp_path, db)

    harvested = {r["file_name"] for r in db.get_media_for_issue("TEST-1")}
    assert GARBAGE_PNG[1] not in harvested
    # Both the noise blob and the PDF that lies about being a .png land here.
    assert fetcher.media_counters.dropped["magic_mismatch"] == 2


def test_pdf_under_octet_stream_is_skipped(
    tmp_path: Path,
    db: Database,
    fake_ocr,
) -> None:
    """A genuine non-image never reaches the store, whatever it is named."""
    fetcher = _harvest(tmp_path, db)

    harvested = {r["file_name"] for r in db.get_media_for_issue("TEST-1")}
    assert REAL_PDF[1] not in harvested, "a .pdf name is not an image candidate"
    assert PDF_NAMED_PNG[1] not in harvested, "%PDF- bytes are not an image"
    # Named .pdf: rejected on the name, so its bytes were never even read.
    assert fetcher.media_counters.dropped["non_image_mime"] == 1


def test_extension_outside_allowed_ext_is_skipped(
    tmp_path: Path,
    db: Database,
    fake_ocr,
) -> None:
    """.tiff holds valid PNG bytes here, yet the name gate still rejects it.

    Counted as `allowed_ext` and not as `non_image_mime`: it is an image
    candidate the store has no place for, which is what an operator needs to
    see when wondering whether the extension filter is too strict.
    """
    fetcher = _harvest(tmp_path, db)

    harvested = {r["file_name"] for r in db.get_media_for_issue("TEST-1")}
    assert TIFF_NAME[1] not in harvested
    assert fetcher.media_counters.dropped["allowed_ext"] == 1


def test_declared_image_mime_keeps_the_original_path(
    tmp_path: Path,
    db: Database,
    fake_ocr,
    sniffed: list[str],
) -> None:
    """An `image/*` attachment is harvested on its mimetype, unsniffed.

    Its file name has no extension at all, so surviving proves it never went
    through the fallback name gate; the sniff spy proves its bytes were not read
    for a magic check either.
    """
    _harvest(tmp_path, db)

    stored = {r["file_name"]: r for r in db.get_media_for_issue("TEST-1")}
    assert DECLARED_IMAGE[1] in stored

    media = _rows(
        db,
        "SELECT * FROM media WHERE media_id = ?",
        (stored[DECLARED_IMAGE[1]]["media_id"],),
    )[0]
    assert media["ext"] == "png"
    assert media["mime"] == "image/png"

    assert DECLARED_IMAGE[0] not in sniffed, "image/* must not be sniffed"
    assert PASTED_PNG[0] in sniffed, "octet-stream must be sniffed"


def test_counters_add_up_over_the_whole_fallback(
    tmp_path: Path,
    db: Database,
    fake_ocr,
) -> None:
    fetcher = _harvest(tmp_path, db)
    counters = fetcher.media_counters

    assert counters.harvested == 4  # 3 via the fallback + 1 declared image
    assert counters.members_missing == 0
    assert counters.store_errors == 0
    assert counters.dropped == {
        "min_bytes": 0,
        "min_dimensions": 0,
        "max_bytes": 0,
        "max_pixels": 0,
        "undecodable": 0,
        "allowed_ext": 1,
        "non_image_mime": 1,
        "magic_mismatch": 2,
    }
    assert "magic_mismatch=2" in counters.format_summary()


# --------------------------------------------------------------------------
# media.allowed_ext drives the gate
# --------------------------------------------------------------------------


def test_allowed_ext_narrowed_to_gif_rejects_the_png(
    tmp_path: Path,
    db: Database,
    fake_ocr,
) -> None:
    fetcher = _harvest(tmp_path, db, allowed_ext=["gif"])

    harvested = {r["file_name"] for r in db.get_media_for_issue("TEST-1")}
    assert harvested == {DECLARED_IMAGE[1]}, "only the image/* path survives"
    assert fetcher.media_counters.dropped["magic_mismatch"] == 0, (
        "nothing is sniffed once the name gate rejects every candidate"
    )
    # Every image-looking name is now out of bounds; only the .pdf keeps
    # counting as "not an image at all".
    assert fetcher.media_counters.dropped["allowed_ext"] == 6
    assert fetcher.media_counters.dropped["non_image_mime"] == 1


def test_allowed_ext_spelled_jpeg_still_accepts_a_jpg(
    tmp_path: Path,
    db: Database,
    fake_ocr,
) -> None:
    """The sniffer reports "jpg"; a config that says "jpeg" means the same."""
    _harvest(tmp_path, db, allowed_ext=["jpeg"])

    harvested = {r["file_name"] for r in db.get_media_for_issue("TEST-1")}
    assert NO_MIME_JPG[1] in harvested
    assert EMPTY_MIME_JPEG[1] in harvested
    assert PASTED_PNG[1] not in harvested
