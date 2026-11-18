"""OOXML zip-bomb guards in the parser registry (#53).

Every fixture is a zip built in memory by the test: a few KB of deflate that inflate (or
declare that they inflate) far past the size cap. Nothing reads a real document.
"""

import io
import re
import struct
import zipfile
from pathlib import Path

import pytest

from polder_agent_filesystem.config import (
    MediaConfig,
    OcrConfig,
    ParserExtensionConfig,
    ParsersConfig,
)
from polder_agent_filesystem.processor import parser_registry
from polder_agent_filesystem.processor.parser_registry import OversizedError, extract_document
from polder_agent_filesystem.storage.models import MediaCounters

_CENTRAL_HEADER = b"PK\x01\x02"
_MB = 1024 * 1024


def _parsers(max_bytes_mb: int = 0) -> ParsersConfig:
    return ParsersConfig(
        extensions={
            "docx": ParserExtensionConfig(enabled=True, max_bytes_mb=max_bytes_mb),
            "xlsx": ParserExtensionConfig(enabled=True, max_bytes_mb=max_bytes_mb),
        }
    )


def _zip(members: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _declare_size(raw: bytes, member: str, size: int) -> bytes:
    """Rewrite the uncompressed size the central directory declares for ``member``."""
    data = bytearray(raw)
    at = data.find(_CENTRAL_HEADER)
    while at != -1:
        name_len = struct.unpack_from("<H", data, at + 28)[0]
        name = bytes(data[at + 46 : at + 46 + name_len]).decode("utf-8")
        if name == member:
            struct.pack_into("<I", data, at + 24, size)
            return bytes(data)
        at = data.find(_CENTRAL_HEADER, at + 4)
    raise AssertionError(f"{member} not in the central directory")


def _write(path: Path, raw: bytes) -> str:
    path.write_bytes(raw)
    return str(path)


@pytest.fixture
def no_ooxml_library(monkeypatch):
    """Fail loudly if python-docx or openpyxl is ever handed the file."""

    def refuse(*_args, **_kwargs):
        raise AssertionError("the OOXML library must not see a zip bomb")

    import docx
    import openpyxl

    monkeypatch.setattr(docx, "Document", refuse)
    monkeypatch.setattr(openpyxl, "load_workbook", refuse)


def test_a_docx_that_inflates_past_the_cap_is_oversized(tmp_path, no_ooxml_library):
    # 21 MB of zeros deflate to ~20 KB: small on disk, past 20 x max_bytes_mb=1.
    raw = _zip({"word/document.xml": b"<w:document/>", "word/filler.bin": bytes(21 * _MB)})
    assert len(raw) < _MB
    path = _write(tmp_path / "bomb.docx", raw)

    with pytest.raises(OversizedError, match="uncompressed"):
        extract_document(path, "docx", _parsers(max_bytes_mb=1))


def test_a_declared_size_alone_is_enough_to_refuse(tmp_path, no_ooxml_library):
    # The member is tiny; only its central-directory entry claims ~2 GB, which is past
    # 20 x the 100 MB fallback cap that applies without max_bytes_mb.
    raw = _zip({"xl/workbook.xml": b"<workbook/>", "xl/sheet.xml": b"<x/>"})
    raw = _declare_size(raw, "xl/sheet.xml", 0x7FFFFFFF)
    path = _write(tmp_path / "bomb.xlsx", raw)

    with pytest.raises(OversizedError, match="uncompressed"):
        extract_document(path, "xlsx", _parsers())


def test_a_package_with_absurdly_many_members_is_oversized(tmp_path, monkeypatch, no_ooxml_library):
    monkeypatch.setattr(parser_registry, "OOXML_MAX_MEMBERS", 5)
    members = {"word/document.xml": b"<w:document/>"}
    members.update({f"word/part{i}.xml": b"<x/>" for i in range(5)})
    path = _write(tmp_path / "many.docx", _zip(members))

    with pytest.raises(OversizedError, match="zip members"):
        extract_document(path, "docx", _parsers())


def test_the_harvest_checks_an_images_declared_size_before_reading_it(tmp_path, monkeypatch):
    raw = _zip({"word/document.xml": b"<w:document/>", "word/media/image1.png": b"\x89PNG"})
    raw = _declare_size(raw, "word/media/image1.png", 50 * _MB)
    path = tmp_path / "pictures.docx"
    path.write_bytes(raw)
    read = []
    original = zipfile.ZipFile.read

    def spy(self, name, *args, **kwargs):
        read.append(name)
        return original(self, name, *args, **kwargs)

    monkeypatch.setattr(zipfile.ZipFile, "read", spy)
    counters = MediaCounters()
    media = MediaConfig(dir=str(tmp_path / "media"), max_bytes=10 * _MB)

    harvested, _ = parser_registry._harvest_zip_images(
        path, "word/media/", "docx", media, None, counters
    )

    assert harvested == []
    assert counters.dropped == {"max_bytes": 1}
    assert read == []


def test_the_ocr_fallback_skips_an_image_whose_declared_size_is_too_big(tmp_path, monkeypatch):
    raw = _zip({"word/document.xml": b"<w:document/>", "word/media/image1.png": b"\x89PNG"})
    raw = _declare_size(raw, "word/media/image1.png", 50 * _MB)
    path = tmp_path / "scan.docx"
    path.write_bytes(raw)

    class Engine:
        def available(self) -> bool:
            return True

    seen = []
    monkeypatch.setattr(parser_registry, "get_ocr_engine", lambda _cfg: Engine())
    monkeypatch.setattr(
        parser_registry,
        "hybrid_image_bytes_to_text",
        lambda *args, **kwargs: (seen.append(args), ("text", True))[1],
    )

    text = parser_registry._ocr_zip_images(
        path, "word/media/", OcrConfig(enabled=True, min_chars=1), max_bytes=10 * _MB
    )

    assert text == ""
    assert seen == []


def test_an_oversized_drawing_is_not_parsed(tmp_path):
    drawing = (
        b'<xdr:wsDr xmlns:xdr="x" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
        b"<a:t>Boxed text</a:t></xdr:wsDr>"
    )
    raw = _zip({"xl/drawings/drawing1.xml": drawing})
    path = tmp_path / "boxes.xlsx"
    path.write_bytes(raw)

    assert parser_registry._read_xlsx_drawings_text(path) == "Boxed text"
    assert parser_registry._read_xlsx_drawings_text(path, max_member_bytes=10) == ""


# --- Non-media parts, the absolute ceiling, and the configured file-size cap ---------------


def test_a_document_xml_past_the_per_part_cap_is_oversized(tmp_path, no_ooxml_library):
    # A few hundred bytes on disk; the central directory says word/document.xml is 65 MB.
    # That passes 20 x the 100 MB fallback easily, but python-docx would parse it into an lxml
    # tree many times its size.
    raw = _zip({"word/document.xml": b"<w:document/>"})
    raw = _declare_size(raw, "word/document.xml", 65 * _MB)
    path = _write(tmp_path / "huge-body.docx", raw)

    with pytest.raises(OversizedError, match=re.escape("word/document.xml")):
        extract_document(path, "docx", _parsers())

    # The same 65 MB as an image is media: the per-part cap does not apply to it.
    raw = _zip({"word/document.xml": b"<w:document/>", "word/media/image1.png": b"\x89PNG"})
    raw = _declare_size(raw, "word/media/image1.png", 65 * _MB)
    picture = tmp_path / "big-picture.docx"
    picture.write_bytes(raw)
    parser_registry._check_ooxml_expansion(picture, ParserExtensionConfig(enabled=True))


def test_xml_parts_past_the_total_cap_are_oversized(tmp_path, no_ooxml_library):
    raw = _zip({f"word/part{i}.xml": b"<x/>" for i in range(3)})
    for i in range(3):
        raw = _declare_size(raw, f"word/part{i}.xml", 50 * _MB)  # 150 MB > 128 MB
    raw = _zip_with_marker(raw)
    path = _write(tmp_path / "many-parts.docx", raw)

    with pytest.raises(OversizedError, match="in total"):
        extract_document(path, "docx", _parsers())


def test_the_total_has_an_absolute_ceiling_whatever_max_bytes_mb_says(tmp_path, no_ooxml_library):
    # max_bytes_mb=1000 alone would allow 20 GB; the ceiling does not move with it.
    raw = _zip({"word/document.xml": b"<w:document/>", "word/media/image1.png": b"\x89PNG"})
    ceiling = parser_registry.OOXML_MAX_TOTAL_MB * _MB
    raw = _declare_size(raw, "word/media/image1.png", ceiling + _MB)
    path = _write(tmp_path / "ceiling.docx", raw)

    with pytest.raises(OversizedError, match="uncompressed"):
        extract_document(path, "docx", _parsers(max_bytes_mb=1000))


def test_the_configured_file_size_cap_replaces_the_fallback(tmp_path, no_ooxml_library):
    # 30 MB of media: fine under 20 x the 100 MB fallback, past 20 x a 1 MB file-size cap.
    raw = _zip({"word/document.xml": b"<w:document/>", "word/media/image1.png": b"\x89PNG"})
    raw = _declare_size(raw, "word/media/image1.png", 30 * _MB)
    path = _write(tmp_path / "pictures.docx", raw)

    parser_registry._check_ooxml_expansion(Path(path), ParserExtensionConfig(enabled=True))
    with pytest.raises(OversizedError, match="20 x the 1 MB size cap"):
        extract_document(path, "docx", _parsers(), max_file_size_mb=1)


def test_the_parse_worker_passes_sources_max_file_size_mb(tmp_path, no_ooxml_library):
    from polder_agent_filesystem.pipeline.orchestrator import _parse_worker

    raw = _zip({"word/document.xml": b"<w:document/>", "word/media/image1.png": b"\x89PNG"})
    raw = _declare_size(raw, "word/media/image1.png", 30 * _MB)
    path = _write(tmp_path / "pictures.docx", raw)

    _hash, _text, tag, message, _media, _counters = _parse_worker(
        (path, "docx", "0" * 64), _parsers(), None, max_file_size_mb=1
    )

    assert tag == "oversized", message


def test_the_drawings_fallback_uses_the_per_part_cap(tmp_path, monkeypatch):
    import openpyxl

    path = tmp_path / "empty.xlsx"
    openpyxl.Workbook().save(str(path))
    seen: list[int] = []
    monkeypatch.setattr(
        parser_registry,
        "_read_xlsx_drawings_text",
        lambda _path, max_member_bytes=0: seen.append(max_member_bytes) or "",
    )

    parser_registry.parse_xlsx(path, ParserExtensionConfig(enabled=True, max_bytes_mb=200))

    assert seen == [parser_registry.OOXML_MAX_PART_MB * _MB]


def _zip_with_marker(raw: bytes) -> bytes:
    """``raw`` plus a word/document.xml, so the docx sniff accepts it."""
    buf = io.BytesIO(raw)
    with zipfile.ZipFile(buf, "a", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("word/document.xml", b"<w:document/>")
    return buf.getvalue()


def test_a_big_worksheet_is_streamed_but_big_shared_strings_are_not(tmp_path, monkeypatch):
    # openpyxl reads worksheets in read_only mode as a stream, so a 65 MB-declared sheet passes
    # the XML caps; sharedStrings.xml is loaded whole, so the same size is oversized.
    sheet = _zip({"xl/workbook.xml": b"<workbook/>", "xl/worksheets/sheet1.xml": b"<x/>"})
    sheet = _declare_size(sheet, "xl/worksheets/sheet1.xml", 65 * _MB)
    strings = _zip({"xl/workbook.xml": b"<workbook/>", "xl/sharedStrings.xml": b"<x/>"})
    strings = _declare_size(strings, "xl/sharedStrings.xml", 65 * _MB)
    loaded: list[str] = []
    monkeypatch.setattr(
        parser_registry,
        "_read_xlsx_text",
        lambda path, _cfg, data_only: loaded.append(Path(path).name) or "cells",
    )

    text = extract_document(_write(tmp_path / "sheet.xlsx", sheet), "xlsx", _parsers()).text
    assert text == "cells"
    assert loaded == ["sheet.xlsx"]
    with pytest.raises(OversizedError, match=re.escape("xl/sharedStrings.xml")):
        extract_document(_write(tmp_path / "strings.xlsx", strings), "xlsx", _parsers())

    # The exemption follows openpyxl's read_only mode: a docx carrying the same part gets none.
    odd = _zip({"word/document.xml": b"<w:document/>", "xl/worksheets/sheet1.xml": b"<x/>"})
    odd = _declare_size(odd, "xl/worksheets/sheet1.xml", 65 * _MB)
    with pytest.raises(OversizedError, match="per part"):
        extract_document(_write(tmp_path / "odd.docx", odd), "docx", _parsers())


def test_worksheets_still_count_toward_the_absolute_ceiling(tmp_path, monkeypatch):
    monkeypatch.setattr(parser_registry, "_read_xlsx_text", lambda *_a, **_k: "cells")
    raw = _zip({"xl/workbook.xml": b"<workbook/>", "xl/worksheets/sheet1.xml": b"<x/>"})
    raw = _declare_size(raw, "xl/worksheets/sheet1.xml", 600 * _MB)

    with pytest.raises(OversizedError, match="OOXML_MAX_TOTAL_MB"):
        extract_document(_write(tmp_path / "huge.xlsx", raw), "xlsx", _parsers(max_bytes_mb=100))
