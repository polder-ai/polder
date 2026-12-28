"""Tests for the attachments-before-pages harvest flow in ZipFetcher.

The entities.xml snippet and the image bytes are generated inside the test;
no Confluence export is ever opened.
"""

from __future__ import annotations

import io
import shutil
import zipfile
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest

from polder_agent_confluence.config import Settings
from polder_agent_confluence.fetcher.zip_fetcher import ZipFetcher
from polder_agent_confluence.storage.database import Database, compute_text_hash

_OCR_TEXT = "File > Options > Signatures"
_PDF_TEXT = "Policy document about signatures"

_ENTITIES_XML = """<?xml version="1.0" encoding="UTF-8"?>
<hibernate-generic>
  <object class="BodyContent" package="com.atlassian.confluence.core">
    <id name="id">7001</id>
    <property name="body"><![CDATA[<p>Go to File.</p>
<p><ac:image ac:height="250"><ri:attachment ri:filename="signature.png" /></ac:image></p>
<p>Click Save.</p>]]></property>
  </object>
  <object class="Page" package="com.atlassian.confluence.pages">
    <id name="id">12345</id>
    <property name="title"><![CDATA[Configure signature]]></property>
    <collection name="bodyContents" class="java.util.Collection">
      <element class="BodyContent" package="com.atlassian.confluence.core">
        <id name="id">7001</id>
      </element>
    </collection>
  </object>
  <object class="Attachment" package="com.atlassian.confluence.pages">
    <id name="id">9001</id>
    <property name="fileName"><![CDATA[signature.png]]></property>
    <property name="contentType"><![CDATA[image/png]]></property>
    <property name="container" class="Page" package="com.atlassian.confluence.pages">
      <id name="id">12345</id>
    </property>
  </object>
  <object class="Attachment" package="com.atlassian.confluence.pages">
    <id name="id">9002</id>
    <property name="fileName"><![CDATA[policy.pdf]]></property>
    <property name="contentType"><![CDATA[application/pdf]]></property>
    <property name="container" class="Page" package="com.atlassian.confluence.pages">
      <id name="id">12345</id>
    </property>
  </object>
</hibernate-generic>
"""


def _noisy_png(width: int, height: int) -> bytes:
    """A PNG that does not compress away, so it clears the min_bytes filter."""
    from PIL import Image

    rng = np.random.default_rng(seed=42)
    pixels = rng.integers(0, 256, size=(height, width, 3), dtype=np.uint8)
    buf = io.BytesIO()
    Image.fromarray(pixels, mode="RGB").save(buf, format="PNG")
    return buf.getvalue()


def _fake_extract(
    path, content_type, file_name, ocr_cache=None, vlm=None, max_pixels=None, ocr_languages=None
):
    # ocr_cache is the read-through OCR cache, vlm the optional hybrid second
    # pass, max_pixels the guard in front of the Tesseract decode and
    # ocr_languages the Tesseract language set; the real extractor only consults
    # them on the Tesseract branch, so the stub can ignore them.
    if file_name.lower().endswith(".png"):
        return _OCR_TEXT
    if file_name.lower().endswith(".pdf"):
        return _PDF_TEXT
    return ""


@pytest.fixture
def export(tmp_path: Path):
    """Build a synthetic unzipped XML export plus a fetcher wired to tmp_path."""
    unzip_dir = tmp_path / "unzipped" / "HANDBOOK"
    (unzip_dir / "attachments").mkdir(parents=True)
    entities = unzip_dir / "entities.xml"
    entities.write_text(_ENTITIES_XML, encoding="utf-8")

    db = Database(":memory:")
    db.initialize()
    fetcher = ZipFetcher(
        Settings(),
        db,
        exports_dir=tmp_path,
        media_dir=tmp_path / "media",
    )
    return fetcher, db, unzip_dir, entities, tmp_path


def _run(export, png: bytes, pdf_size: int = 11 * 1024) -> None:
    fetcher, _, unzip_dir, entities, _ = export
    (unzip_dir / "attachments" / "signature.png").write_bytes(png)
    (unzip_dir / "attachments" / "policy.pdf").write_bytes(b"%PDF-1.4\n" + b"x" * pdf_size)
    with patch(
        "polder_agent_confluence.fetcher.zip_fetcher.extract_attachment_text", _fake_extract
    ):
        pages = fetcher._process_xml_export(str(entities), unzip_dir, "HANDBOOK", "HANDBOOK.zip")
    assert pages == 1


def test_page_text_gets_the_marker_with_ocr_excerpt(export) -> None:
    _run(export, _noisy_png(200, 150))
    _, db, _, _, _ = export

    row = db._get_conn().execute("SELECT full_text FROM pages").fetchone()
    assert f"[image: signature.png — {_OCR_TEXT}]" in row["full_text"]
    assert row["full_text"].index("File") < row["full_text"].index("[image:")
    assert row["full_text"].index("[image:") < row["full_text"].index("Save")


def test_image_bytes_and_rows_are_stored(export) -> None:
    png = _noisy_png(200, 150)
    _run(export, png)
    _, db, _, _, root = export

    media = db._get_conn().execute("SELECT * FROM media").fetchall()
    assert len(media) == 1
    assert media[0]["mime"] == "image/png"
    assert media[0]["ext"] == "png"
    assert (media[0]["width"], media[0]["height"]) == (200, 150)
    assert media[0]["ocr_text"] == _OCR_TEXT
    assert media[0]["byte_size"] == len(png)

    media_id = media[0]["media_id"]
    stored = root / "media" / media_id[:2] / f"{media_id}.png"
    assert stored.exists()
    assert stored.read_bytes() == png

    refs = db._get_conn().execute("SELECT * FROM media_refs").fetchall()
    assert len(refs) == 1
    assert (refs[0]["ref_kind"], refs[0]["ref_id"]) == ("page", "12345")
    assert refs[0]["file_name"] == "signature.png"


def test_media_is_reachable_through_get_media_for_page(export) -> None:
    _run(export, _noisy_png(200, 150))
    _, db, _, _, _ = export

    rows = db.get_media_for_page("HANDBOOK", "12345")
    assert len(rows) == 1
    assert rows[0]["file_name"] == "signature.png"
    assert rows[0]["mime"] == "image/png"


def test_attachments_are_linked_to_the_page_row(export) -> None:
    _run(export, _noisy_png(200, 150))
    _, db, _, _, _ = export

    page_db_id = db._get_conn().execute("SELECT id FROM pages").fetchone()["id"]
    rows = (
        db._get_conn()
        .execute("SELECT file_name, page_id_fk, full_text FROM attachments ORDER BY file_name")
        .fetchall()
    )
    assert [r["file_name"] for r in rows] == ["policy.pdf", "signature.png"]
    assert all(r["page_id_fk"] == page_db_id for r in rows)
    assert rows[0]["full_text"] == _PDF_TEXT


def test_image_below_min_bytes_is_not_harvested(export) -> None:
    # A 40x40 solid PNG stays well under media.min_bytes (5120).
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (40, 40), (255, 255, 255)).save(buf, format="PNG")
    _run(export, buf.getvalue())
    _, db, _, _, _ = export

    assert db._get_conn().execute("SELECT COUNT(*) c FROM media").fetchone()["c"] == 0
    row = db._get_conn().execute("SELECT full_text FROM pages").fetchone()
    assert "[image:" not in row["full_text"]


def test_image_below_min_dimensions_is_not_harvested(export) -> None:
    # 48x48 noise clears media.min_bytes (~7KB) but is below min_dimensions (64),
    # so only the pixel filter can reject it.
    png = _noisy_png(48, 48)
    assert len(png) > Settings().media.min_bytes
    _run(export, png)
    _, db, _, _, root = export

    assert db._get_conn().execute("SELECT COUNT(*) c FROM media").fetchone()["c"] == 0
    assert not list((root / "media").rglob("*.png"))


# --- attachments that change between two exports --------------------------------------------------


def _attachments(db: Database) -> set[str]:
    rows = db._get_conn().execute("SELECT file_name FROM attachments")
    return {row["file_name"] for row in rows}


def _mark_all_embedded(db: Database) -> None:
    for page in db.get_pages_with_text_for_space("HANDBOOK"):
        db.mark_embedded(page["id"], 4, compute_text_hash(page["full_text"]))
    for att in db.get_attachments_with_text_for_space("HANDBOOK"):
        db.mark_attachment_embedded(att["id"], 4, compute_text_hash(att["full_text"]))
    assert db.get_spaces_needing_embedding(4) == []


def _without(entities: Path, attachment_id: str) -> None:
    text = entities.read_text(encoding="utf-8")
    start = text.rindex("<object", 0, text.index(f'<id name="id">{attachment_id}</id>'))
    end = text.index("</object>", start) + len("</object>")
    entities.write_text(text[:start] + text[end:], encoding="utf-8")


def test_a_removed_attachment_leaves_the_database_and_the_index(export) -> None:
    _, db, _, entities, _ = export
    png = _noisy_png(200, 150)
    _run(export, png)
    _mark_all_embedded(db)
    assert _attachments(db) == {"signature.png", "policy.pdf"}

    _without(entities, "9002")
    _run(export, png)

    assert _attachments(db) == {"signature.png"}
    assert db.get_attachments_with_text_for_space("HANDBOOK") == []
    assert db.get_spaces_needing_embedding(4) == ["HANDBOOK"]


def test_an_attachment_replaced_by_one_without_text_leaves_too(export) -> None:
    _, db, *_ = export
    _run(export, _noisy_png(200, 150))
    _run(export, _noisy_png(200, 150), pdf_size=100)  # below the size that is read
    assert _attachments(db) == {"signature.png"}


def test_an_unchanged_export_leaves_attachments_and_index_alone(export) -> None:
    _, db, *_ = export
    _run(export, _noisy_png(200, 150))
    _mark_all_embedded(db)
    _run(export, _noisy_png(200, 150))
    assert db.get_spaces_needing_embedding(4) == []


def test_an_export_without_the_files_keeps_what_was_read_before(export) -> None:
    fetcher, db, unzip_dir, entities, _ = export
    _run(export, _noisy_png(200, 150))
    for path in (unzip_dir / "attachments").iterdir():
        path.unlink()
    fetcher._process_xml_export(str(entities), unzip_dir, "HANDBOOK", "HANDBOOK.zip")
    assert _attachments(db) == {"signature.png", "policy.pdf"}
    assert len(db.get_media_for_page("HANDBOOK", "12345")) == 1


def test_an_image_replaced_under_the_same_name_is_the_only_one_left(export) -> None:
    _, db, *_ = export
    _run(export, _noisy_png(200, 150))
    (old,) = db.get_media_for_page("HANDBOOK", "12345")
    _mark_all_embedded(db)

    _run(export, _noisy_png(220, 160))  # the text of the page stays the same

    (new,) = db.get_media_for_page("HANDBOOK", "12345")
    assert new["media_id"] != old["media_id"]
    assert db.get_spaces_needing_embedding(4) == ["HANDBOOK"]


def test_a_removed_image_store_is_filled_from_an_unchanged_export(tmp_path: Path) -> None:
    exports = tmp_path / "exports"
    exports.mkdir()
    with zipfile.ZipFile(exports / "HANDBOOK.zip", "w") as zf:
        zf.writestr("entities.xml", _ENTITIES_XML)
        zf.writestr("attachments/signature.png", _noisy_png(200, 150))
    db = Database(":memory:")
    db.initialize()

    def _harvested() -> int:
        fetcher = ZipFetcher(Settings(), db, exports_dir=exports, media_dir=tmp_path / "media")
        with patch(
            "polder_agent_confluence.fetcher.zip_fetcher.extract_attachment_text", _fake_extract
        ):
            assert fetcher.fetch().keys() == {"HANDBOOK"}
        return fetcher.counters.harvested

    assert [_harvested(), _harvested()] == [1, 0]
    shutil.rmtree(tmp_path / "media")
    assert _harvested() == 1


def test_an_export_is_read_again_until_its_images_have_been_read(tmp_path: Path) -> None:
    """Without Tesseract, or with a vision model that is down, the text is missing for now."""
    exports = tmp_path / "exports"
    exports.mkdir()
    with zipfile.ZipFile(exports / "HANDBOOK.zip", "w") as zf:
        zf.writestr("entities.xml", _ENTITIES_XML)
        zf.writestr("attachments/signature.png", _noisy_png(200, 150))
    db = Database(":memory:")
    db.initialize()

    def _run_once(ocr) -> int:
        fetcher = ZipFetcher(Settings(), db, exports_dir=exports, media_dir=tmp_path / "media")
        with patch("polder_agent_confluence.processor.content_extractor._run_tesseract", ocr):
            return fetcher.fetch()["HANDBOOK"]

    def _fails(*args, **kwargs):
        raise OSError("no tesseract")

    def _works(*args, **kwargs):
        return _OCR_TEXT

    assert [_run_once(_fails), _run_once(_works), _run_once(_works)] == [1, 1, 0]
    row = db._get_conn().execute("SELECT full_text FROM pages").fetchone()
    assert _OCR_TEXT in row["full_text"]
