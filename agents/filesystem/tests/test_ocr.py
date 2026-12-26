"""OCR fallback tests: engine gating + parser integration.

The OCR engine is faked (monkeypatched via parser_registry.get_ocr_engine)
so no Tesseract binary is needed; fixture files are generated with Pillow,
python-docx and openpyxl.

OCR of scanned PDFs renders the pages through PyMuPDF, an optional AGPL extra.
Tests that depend on it carry ``@pytest.mark.agpl`` and skip when it is not
installed; the "PyMuPDF is missing" behavior is tested without it.
"""

import io
import sys
from pathlib import Path

import pytest

from polder_agent_filesystem.config import (
    MediaConfig,
    OcrConfig,
    ParserExtensionConfig,
    ParsersConfig,
)
from polder_agent_filesystem.processor import parser_registry
from polder_agent_filesystem.processor.ocr import get_ocr_engine, reset_ocr_engine
from polder_agent_filesystem.processor.parser_registry import EmptyContentError, extract_text


class FakeOcr:
    """Scripted OCR engine: returns a fixed string per image."""

    def __init__(self, text="SCANNED TEXT about the billing system", is_available=True):
        self.text = text
        self.is_available = is_available
        self.calls = 0

    def available(self) -> bool:
        return self.is_available

    def image_to_text(self, image) -> str:
        self.calls += 1
        return self.text

    def image_bytes_to_text(self, data: bytes) -> str:
        self.calls += 1
        return self.text


@pytest.fixture
def parsers() -> ParsersConfig:
    return ParsersConfig(
        extensions={
            "pdf": ParserExtensionConfig(enabled=True, max_pages=10),
            "docx": ParserExtensionConfig(enabled=True),
            "xlsx": ParserExtensionConfig(enabled=True, max_rows_per_sheet=100),
        },
        ocr=OcrConfig(enabled=True, min_chars=5),
    )


@pytest.fixture(autouse=True)
def _reset_engine_cache():
    reset_ocr_engine()
    yield
    reset_ocr_engine()


@pytest.fixture
def require_fitz():
    """Skip the test unless PyMuPDF (optional AGPL extra) is installed."""
    return pytest.importorskip("fitz")


def _png_bytes(width=80, height=40) -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (width, height), "white").save(buf, format="PNG")
    return buf.getvalue()


def _make_scanned_pdf(path: Path) -> None:
    """A PDF whose only content is an embedded image — like a scanner output."""
    from PIL import Image

    Image.open(io.BytesIO(_png_bytes(400, 300))).save(path, format="PDF", resolution=72.0)


def _make_image_only_docx(path: Path) -> None:
    import docx

    d = docx.Document()
    d.add_picture(io.BytesIO(_png_bytes()))
    d.save(str(path))


def _make_image_only_xlsx(path: Path) -> None:
    from openpyxl import Workbook
    from openpyxl.drawing.image import Image as XlImage
    from PIL import Image as PilImage

    wb = Workbook()
    ws = wb.active
    ws.add_image(XlImage(PilImage.open(io.BytesIO(_png_bytes()))), "A1")
    wb.save(str(path))


@pytest.mark.agpl
@pytest.mark.usefixtures("require_fitz")
def test_scanned_pdf_recovered_via_ocr(tmp_path, parsers, monkeypatch):
    f = tmp_path / "scan.pdf"
    _make_scanned_pdf(f)
    fake = FakeOcr()
    monkeypatch.setattr(parser_registry, "get_ocr_engine", lambda cfg: fake)
    text = extract_text(str(f), "pdf", parsers)
    assert "SCANNED TEXT about the billing system" in text
    assert "[page 1 (OCR)]" in text
    assert fake.calls == 1


def test_image_only_docx_recovered_via_ocr(tmp_path, parsers, monkeypatch):
    f = tmp_path / "screenshots.docx"
    _make_image_only_docx(f)
    fake = FakeOcr()
    monkeypatch.setattr(parser_registry, "get_ocr_engine", lambda cfg: fake)
    text = extract_text(str(f), "docx", parsers)
    assert "SCANNED TEXT about the billing system" in text
    assert "[image 1 (OCR)]" in text


def test_image_only_xlsx_recovered_via_ocr(tmp_path, parsers, monkeypatch):
    f = tmp_path / "mapping.xlsx"
    _make_image_only_xlsx(f)
    fake = FakeOcr()
    monkeypatch.setattr(parser_registry, "get_ocr_engine", lambda cfg: fake)
    text = extract_text(str(f), "xlsx", parsers)
    assert "SCANNED TEXT about the billing system" in text


def test_ocr_disabled_still_raises_empty(tmp_path, parsers, monkeypatch):
    parsers.ocr.enabled = False
    f = tmp_path / "scan.pdf"
    _make_scanned_pdf(f)
    with pytest.raises(EmptyContentError):
        extract_text(str(f), "pdf", parsers)


def test_ocr_engine_unavailable_degrades_gracefully(tmp_path, parsers, monkeypatch):
    f = tmp_path / "scan.pdf"
    _make_scanned_pdf(f)
    fake = FakeOcr(is_available=False)
    monkeypatch.setattr(parser_registry, "get_ocr_engine", lambda cfg: fake)
    with pytest.raises(EmptyContentError):
        extract_text(str(f), "pdf", parsers)
    assert fake.calls == 0


@pytest.mark.agpl
@pytest.mark.usefixtures("require_fitz")
def test_ocr_result_below_min_chars_counts_as_empty(tmp_path, parsers, monkeypatch):
    parsers.ocr.min_chars = 500
    f = tmp_path / "scan.pdf"
    _make_scanned_pdf(f)
    fake = FakeOcr(text="short")
    monkeypatch.setattr(parser_registry, "get_ocr_engine", lambda cfg: fake)
    with pytest.raises(EmptyContentError):
        extract_text(str(f), "pdf", parsers)


def test_get_ocr_engine_disabled_returns_none():
    assert get_ocr_engine(OcrConfig(enabled=False)) is None


def test_scanned_pdf_without_pymupdf_is_reported_empty_not_as_a_crash(
    tmp_path,
    parsers,
    monkeypatch,
):
    """Rendering PDF pages for OCR needs PyMuPDF; without it the file stays empty."""
    monkeypatch.setitem(sys.modules, "fitz", None)
    monkeypatch.setattr(parser_registry, "_FITZ_MISSING_LOGGED", False)
    f = tmp_path / "scan.pdf"
    _make_scanned_pdf(f)
    fake = FakeOcr()
    monkeypatch.setattr(parser_registry, "get_ocr_engine", lambda cfg: fake)
    with pytest.raises(EmptyContentError):
        extract_text(str(f), "pdf", parsers)
    assert fake.calls == 0


def test_get_ocr_engine_unknown_engine_never_available():
    engine = get_ocr_engine(OcrConfig(enabled=True, engine="does-not-exist"))
    assert engine is not None
    assert engine.available() is False


def test_docx_with_text_never_calls_ocr(tmp_path, parsers, monkeypatch):
    import docx

    f = tmp_path / "text.docx"
    d = docx.Document()
    d.add_paragraph("Plain text, no OCR needed.")
    d.save(str(f))
    fake = FakeOcr()
    monkeypatch.setattr(parser_registry, "get_ocr_engine", lambda cfg: fake)
    text = extract_text(str(f), "docx", parsers)
    assert "Plain text" in text
    assert fake.calls == 0


# --- a scan under a letterhead (#511) ----------------------------------------------------------

#: Longer than the image marker's excerpt (200 characters): with only the marker, the end is lost.
SCAN = "Firstscanword " + "of the scanned page about the billing system " * 8 + "lastscanword"
LETTERHEAD = "Example Company letterhead"


def _noisy_png() -> bytes:
    """A picture the harvest filters keep (5 KB, 64 px); a flat one compresses to nothing."""
    import random

    from PIL import Image

    pixels = random.Random(511).randbytes(200 * 200 * 3)
    buf = io.BytesIO()
    Image.frombytes("RGB", (200, 200), pixels).save(buf, format="PNG")
    return buf.getvalue()


def _header(document) -> None:
    document.sections[0].header.paragraphs[0].text = LETTERHEAD


def _footer(document) -> None:
    document.sections[0].footer.paragraphs[0].text = LETTERHEAD


def _footnote(document) -> None:
    from docx.opc.constants import CONTENT_TYPE, RELATIONSHIP_TYPE
    from docx.opc.packuri import PackURI
    from docx.opc.part import Part
    from docx.oxml.ns import nsdecls

    blob = (
        f"<w:footnotes {nsdecls('w')}><w:footnote w:id='1'><w:p><w:r><w:t>{LETTERHEAD}</w:t></w:r>"
        "</w:p></w:footnote></w:footnotes>"
    ).encode()
    uri = PackURI("/word/footnotes.xml")
    part = Part(uri, CONTENT_TYPE.WML_FOOTNOTES, blob, document.part.package)
    document.part.relate_to(part, RELATIONSHIP_TYPE.FOOTNOTES)


def _body_text_box(document) -> None:
    from docx.oxml import parse_xml
    from docx.oxml.ns import nsdecls

    document.add_paragraph()._p.append(
        parse_xml(
            f"<w:r {nsdecls('w')}><w:pict><w:txbxContent><w:p><w:r><w:t>{LETTERHEAD}</w:t></w:r>"
            "</w:p></w:txbxContent></w:pict></w:r>"
        )
    )


def _letterhead_scan(path: Path, *letterheads) -> None:
    import docx

    d = docx.Document()
    for add in letterheads:
        add(d)
    d.add_picture(io.BytesIO(_noisy_png()))
    d.save(str(path))


@pytest.mark.parametrize("harvest", [False, True], ids=["no-harvest", "harvest"])
@pytest.mark.parametrize("letterhead", [_header, _footer, _footnote, _body_text_box])
def test_a_scan_under_a_letterhead_is_read_in_full(
    tmp_path, parsers, monkeypatch, letterhead, harvest
):
    f = tmp_path / "scan.docx"
    _letterhead_scan(f, letterhead)
    fake = FakeOcr(SCAN)
    monkeypatch.setattr(parser_registry, "get_ocr_engine", lambda cfg: fake)
    media = MediaConfig(dir=str(tmp_path / "media")) if harvest else None

    text = extract_text(str(f), "docx", parsers, media)

    assert text.startswith(LETTERHEAD)
    assert text.count(LETTERHEAD) == 1
    assert "Firstscanword" in text
    assert "lastscanword" in text
    assert ("[image: " in text) is harvest
    assert fake.calls == 1  # the harvest's OCR is reused, not run again


def test_a_docx_named_doc_with_a_letterhead_is_read_in_full(tmp_path, parsers, monkeypatch):
    parsers.extensions["doc"] = ParserExtensionConfig(enabled=True)
    f = tmp_path / "scan.doc"
    _letterhead_scan(f, _header)
    monkeypatch.setattr(parser_registry, "get_ocr_engine", lambda cfg: FakeOcr(SCAN))

    text = extract_text(str(f), "doc", parsers)

    assert text.startswith(LETTERHEAD)
    assert "lastscanword" in text


def _paragraph(document) -> None:
    document.add_paragraph("Body words")


def _table(document) -> None:
    document.add_table(rows=1, cols=1).cell(0, 0).text = "Body words"


def _content_control(document) -> None:
    from docx.oxml import parse_xml
    from docx.oxml.ns import nsdecls

    document.element.body.insert(
        0,
        parse_xml(
            f"<w:sdt {nsdecls('w')}><w:sdtContent><w:p><w:r><w:t>Body words</w:t></w:r></w:p>"
            "</w:sdtContent></w:sdt>"
        ),
    )


@pytest.mark.parametrize("body", [_paragraph, _table, _content_control])
def test_text_in_the_body_still_stops_ocr_under_a_letterhead(tmp_path, parsers, monkeypatch, body):
    f = tmp_path / "letter.docx"
    _letterhead_scan(f, _header, body)
    fake = FakeOcr(SCAN)
    monkeypatch.setattr(parser_registry, "get_ocr_engine", lambda cfg: fake)

    text = extract_text(str(f), "docx", parsers)

    assert "Body words" in text
    assert fake.calls == 0


def test_a_letterhead_without_an_ocr_engine_is_the_text(tmp_path, parsers, monkeypatch):
    f = tmp_path / "scan.docx"
    _letterhead_scan(f, _header)
    monkeypatch.setattr(parser_registry, "get_ocr_engine", lambda cfg: FakeOcr(is_available=False))

    assert extract_text(str(f), "docx", parsers) == LETTERHEAD
