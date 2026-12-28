"""OCR fallback tests: engine gating + parser integration.

The OCR engine is faked (monkeypatched via parser_registry.get_ocr_engine)
so no Tesseract binary is needed; fixture files are generated with Pillow,
python-docx and openpyxl.

Scanned PDFs are rendered with pdfium. PyMuPDF, an optional AGPL extra, has no part in it: the
PDF tests here run with ``import fitz`` failing.
"""

import io
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from polder_agent_filesystem.config import (
    MediaConfig,
    OcrConfig,
    ParserExtensionConfig,
    ParsersConfig,
)
from polder_agent_filesystem.processor import ocr, parser_registry
from polder_agent_filesystem.processor.ocr import get_ocr_engine, reset_ocr_engine
from polder_agent_filesystem.processor.parser_registry import EmptyContentError, extract_text
from polder_sdk import tesseract as tesseract_module
from polder_sdk.bundle import Bundle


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
def no_fitz(monkeypatch):
    """Simulate a missing PyMuPDF: ``import fitz`` raises ImportError."""
    monkeypatch.setitem(sys.modules, "fitz", None)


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


@pytest.mark.usefixtures("no_fitz")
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


@pytest.mark.usefixtures("no_fitz")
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


# --- pages are rendered with pdfium ------------------------------------------------------------


def _make_page(path: Path, width: float, height: float, pages: int = 1) -> None:
    """Pages of ``width`` x ``height`` points with a drawing and no text."""
    from reportlab.pdfgen import canvas

    c = canvas.Canvas(str(path), pagesize=(width, height))
    for _ in range(pages):
        c.line(10, 10, width - 10, height - 10)
        c.showPage()
    c.save()


class RecordingOcr(FakeOcr):
    """Keeps the pictures it is given; ``on_call`` runs after each one."""

    def __init__(self, on_call=lambda: None, **kwargs):
        super().__init__(**kwargs)
        self.images: list[bytes] = []
        self.on_call = on_call

    def image_bytes_to_text(self, data: bytes) -> str:
        self.images.append(data)
        self.on_call()
        return super().image_bytes_to_text(data)


@pytest.mark.parametrize(
    ("points", "pixels"),
    [((72, 144), (300, 600)), ((3000, 6000), (2000, 4000))],
    ids=["at the configured dpi", "scaled to the pixel cap"],
)
@pytest.mark.usefixtures("no_fitz")
def test_a_page_is_rendered_for_ocr_in_gray_within_the_pixel_cap(
    tmp_path, parsers, monkeypatch, points, pixels
):
    from PIL import Image

    f = tmp_path / "drawing.pdf"
    _make_page(f, *points)
    fake = RecordingOcr()
    monkeypatch.setattr(parser_registry, "get_ocr_engine", lambda cfg: fake)

    extract_text(str(f), "pdf", parsers)

    with Image.open(io.BytesIO(fake.images[0])) as picture:
        assert (picture.format, picture.mode) == ("PNG", "L")
        assert picture.size == pytest.approx(pixels, abs=1)


def _with_a_damaged_page(path: Path) -> None:
    """Replace the second page of a PDF by nothing: a page no program can load."""
    from pypdf import PdfWriter
    from pypdf.generic import NullObject

    writer = PdfWriter(clone_from=str(path))
    kids = writer._root_object["/Pages"].get_object()["/Kids"]
    kids[1] = writer._add_object(NullObject())
    writer.write(str(path))


@pytest.mark.usefixtures("no_fitz")
def test_a_page_that_cannot_be_rendered_costs_only_itself(tmp_path, parsers, monkeypatch):
    f = tmp_path / "scan.pdf"
    _make_page(f, 200, 200, pages=3)
    _with_a_damaged_page(f)
    fake = FakeOcr()
    monkeypatch.setattr(parser_registry, "get_ocr_engine", lambda cfg: fake)

    text = extract_text(str(f), "pdf", parsers)

    assert text == f"[page 1 (OCR)]\n{fake.text}\n\n[page 3 (OCR)]\n{fake.text}"


@pytest.mark.usefixtures("no_fitz")
def test_ocr_that_fails_on_a_page_keeps_the_other_pages(tmp_path, parsers, monkeypatch):
    f = tmp_path / "scan.pdf"
    _make_page(f, 200, 200, pages=3)

    def fail_on_the_second() -> None:
        if len(fake.images) == 2:
            raise MemoryError

    fake = RecordingOcr(on_call=fail_on_the_second)
    monkeypatch.setattr(parser_registry, "get_ocr_engine", lambda cfg: fake)

    text = extract_text(str(f), "pdf", parsers)

    assert text == f"[page 1 (OCR)]\n{fake.text}\n\n[page 3 (OCR)]\n{fake.text}"


def test_pdfium_reads_the_pages_around_a_damaged_one(tmp_path):
    from reportlab.pdfgen import canvas

    f = tmp_path / "a.pdf"
    c = canvas.Canvas(str(f))
    for n in range(1, 4):
        c.drawString(72, 700, f"Text of page {n}")
        c.showPage()
    c.save()
    _with_a_damaged_page(f)

    blocks, looks_scanned = parser_registry._parse_pdf_with_pdfium(
        f, ParserExtensionConfig(enabled=True)
    )

    assert blocks == [(1, "[page 1]\nText of page 1"), (3, "[page 3]\nText of page 3")]
    assert not looks_scanned


@pytest.mark.usefixtures("no_fitz")
def test_ocr_reads_at_most_max_pages(tmp_path, parsers, monkeypatch):
    parsers.ocr.max_pages = 2
    f = tmp_path / "scan.pdf"
    _make_page(f, 200, 200, pages=4)
    fake = RecordingOcr()
    monkeypatch.setattr(parser_registry, "get_ocr_engine", lambda cfg: fake)

    text = extract_text(str(f), "pdf", parsers)

    assert fake.calls == 2
    assert "[page 2 (OCR)]" in text


# --- the time budget ---------------------------------------------------------------------------


# --- scanned pages between pages with text ------------------------------------------------------

PROSE = "The contract with Example Company runs until the end of the year."
SEARCHABLE = "The annex with the prices of Example Company, read by the scanner."


def _picture(c, x: float, y: float, width: float, height: float) -> None:
    from reportlab.lib.utils import ImageReader

    c.drawImage(ImageReader(io.BytesIO(_png_bytes())), x, y, width, height)


def _text(c) -> None:
    c.drawString(50, 700, PROSE)


def _scan(c) -> None:
    _picture(c, 0, 0, 600, 800)


def _stamped_scan(c) -> None:
    _scan(c)
    c.drawString(280, 20, "P. 7")


def _confidential_scan(c) -> None:
    _scan(c)
    c.drawString(50, 780, "CONFIDENTIAL - internal use only")
    c.drawString(
        50, 760, f"24/12/2026 10:3{c.getPageNumber()} Example Company P. {c.getPageNumber()}"
    )


def _scan_in_strips(c) -> None:
    for n in range(8):
        _picture(c, 0, n * 100, 600, 100)


def _scan_in_a_form(c) -> None:
    """A tiny form with the picture, drawn 600 x 800 times as large."""
    c.beginForm("scan")
    _picture(c, 0, 0, 1, 1)
    c.endForm()
    c.saveState()
    c.scale(600, 800)
    c.doForm("scan")
    c.restoreState()


def _logo(c) -> None:
    _picture(c, 50, 700, 200, 60)


def _logo_in_a_form(c) -> None:
    c.beginForm("logo")
    _picture(c, 0, 0, 600, 800)
    c.endForm()
    c.saveState()
    c.scale(0.2, 0.2)
    c.doForm("logo")
    c.restoreState()


def _text_over_a_picture(c) -> None:
    _scan(c)
    c.drawString(50, 700, SEARCHABLE)


def _drawing(c) -> None:
    c.line(10, 10, 500, 700)


def _pdf(path: Path, *pages, bookmark: int | None = None) -> Path:
    from reportlab.pdfgen import canvas

    c = canvas.Canvas(str(path), pagesize=(600, 800))
    for number, draw in enumerate(pages, start=1):
        draw(c)
        if number == bookmark:
            c.bookmarkPage("b")
            c.addOutlineEntry("Annex", "b")
        c.showPage()
    c.save()
    return path


@pytest.mark.parametrize(
    ("page", "expected"),
    [
        (_scan, "[page 2 (OCR)]\nREAD"),
        (_scan_in_strips, "[page 2 (OCR)]\nREAD"),
        (_scan_in_a_form, "[page 2 (OCR)]\nREAD"),
        (_stamped_scan, "[page 2 (OCR)]\nP. 7\nREAD"),
        (_text_over_a_picture, f"[page 2]\n{SEARCHABLE}"),
        (_logo, None),
        (_logo_in_a_form, None),
        (_drawing, None),
        (lambda c: None, None),
    ],
    ids=[
        "scan",
        "strips",
        "form",
        "stamp",
        "searchable scan",
        "logo",
        "logo in a form",
        "drawing",
        "blank",
    ],
)
@pytest.mark.usefixtures("no_fitz")
def test_only_a_scanned_page_between_pages_with_text_is_read(
    tmp_path, parsers, monkeypatch, page, expected
):
    f = _pdf(tmp_path / "mixed.pdf", _text, page, _text)
    fake = FakeOcr("READ from the scanned page")
    monkeypatch.setattr(parser_registry, "get_ocr_engine", lambda cfg: fake)

    text = extract_text(str(f), "pdf", parsers)

    middle = [] if expected is None else [expected.replace("READ", fake.text)]
    assert text.split("\n\n") == [f"[page 1]\n{PROSE}", *middle, f"[page 3]\n{PROSE}"]
    assert fake.calls == (expected is not None and "OCR" in expected)


@pytest.mark.usefixtures("no_fitz")
def test_a_stamp_that_ocr_reads_too_is_written_once(tmp_path, parsers, monkeypatch):
    f = _pdf(tmp_path / "mixed.pdf", _text, _stamped_scan)
    fake = FakeOcr("A letter about the billing system\np.  7")
    monkeypatch.setattr(parser_registry, "get_ocr_engine", lambda cfg: fake)

    assert extract_text(str(f), "pdf", parsers).endswith(f"[page 2 (OCR)]\n{fake.text}")


@pytest.mark.usefixtures("no_fitz")
def test_a_pdf_with_text_on_every_page_is_not_opened_again(tmp_path, parsers, monkeypatch):
    f = _pdf(tmp_path / "text.pdf", _text, _text_over_a_picture)
    monkeypatch.setattr(parser_registry, "get_ocr_engine", lambda cfg: FakeOcr())
    monkeypatch.setattr(parser_registry, "_open_pdfium", lambda path: pytest.fail("opened"))

    assert "[page 2]" in extract_text(str(f), "pdf", parsers)


@pytest.mark.usefixtures("no_fitz")
def test_a_page_only_pdfium_can_decode_is_no_scan(tmp_path, parsers, monkeypatch):
    from pypdf import PageObject

    f = _pdf(tmp_path / "mixed.pdf", _text, _text_over_a_picture)
    real = PageObject.extract_text
    monkeypatch.setattr(
        PageObject, "extract_text", lambda page: "" if page.page_number == 1 else real(page)
    )
    fake = FakeOcr()
    monkeypatch.setattr(parser_registry, "get_ocr_engine", lambda cfg: fake)

    text = extract_text(str(f), "pdf", parsers)

    assert text == f"[page 1]\n{PROSE}\n\n[page 2]\n{SEARCHABLE}"
    assert fake.calls == 0


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("first", [_text, _confidential_scan], ids=["mixed", "all scans"])
@pytest.mark.usefixtures("no_fitz")
def test_a_stamp_on_several_pages_does_not_hide_a_scan(
    tmp_path, parsers, monkeypatch, first, enabled
):
    """The stamp has more letters than ``min_chars``."""
    parsers.ocr = OcrConfig(enabled=enabled)
    f = _pdf(tmp_path / "stamped.pdf", first, _confidential_scan, _confidential_scan)
    fake = FakeOcr("A letter about the billing system")
    if enabled:
        monkeypatch.setattr(parser_registry, "get_ocr_engine", lambda cfg: fake)

    parsed = parser_registry.extract_document(str(f), "pdf", parsers)

    scans = 2 if first is _text else 3
    assert parsed.text.count("CONFIDENTIAL - internal use only") == scans
    assert parsed.text.count(fake.text) == fake.calls == (scans if enabled else 0)
    assert parsed.media_stats.ocr_missing == (0 if enabled else scans)


@pytest.mark.usefixtures("no_fitz")
def test_scanned_pages_count_for_the_page_limit_not_their_place(tmp_path, parsers, monkeypatch):
    parsers.ocr.max_pages = 2
    f = _pdf(tmp_path / "mixed.pdf", _text, _text, _text, _scan, _scan, _scan)
    fake = FakeOcr()
    monkeypatch.setattr(parser_registry, "get_ocr_engine", lambda cfg: fake)

    text = extract_text(str(f), "pdf", parsers)

    assert fake.calls == 2
    assert "[page 4 (OCR)]" in text
    assert "[page 5 (OCR)]" in text
    assert "[page 6" not in text


@pytest.mark.usefixtures("no_fitz")
def test_a_scanned_page_keeps_its_bookmark(tmp_path, parsers, monkeypatch):
    f = _pdf(tmp_path / "mixed.pdf", _text, _scan, bookmark=2)
    fake = FakeOcr()
    monkeypatch.setattr(parser_registry, "get_ocr_engine", lambda cfg: fake)

    text = extract_text(str(f), "pdf", parsers)

    assert text.endswith(f"[page 2 (OCR)]\n# Annex\n{fake.text}")


@pytest.mark.parametrize("harvest", [False, True])
def test_the_picture_of_a_scanned_page_is_read_once_and_marked_there(
    tmp_path, parsers, monkeypatch, harvest
):
    if harvest:
        pytest.importorskip("fitz")
    f = _pdf(tmp_path / "mixed.pdf", _text, _noisy_scan, _text)
    fake = FakeOcr(SCAN)
    monkeypatch.setattr(parser_registry, "get_ocr_engine", lambda cfg: fake)
    media = MediaConfig(dir=str(tmp_path / "media")) if harvest else None

    first, second, *marker, third = extract_text(str(f), "pdf", parsers, media).split("\n\n")

    assert (first, third) == (f"[page 1]\n{PROSE}", f"[page 3]\n{PROSE}")
    assert marker == []
    assert second.startswith("[page 2 (OCR)]\nFirstscanword")
    assert ("\n[image: page2-image1.png — Firstscanword" in second) is harvest
    assert fake.calls == 1


def _noisy_scan(c) -> None:
    from reportlab.lib.utils import ImageReader

    c.drawImage(ImageReader(io.BytesIO(_noisy_png())), 0, 0, 600, 800)


@pytest.mark.usefixtures("no_fitz")
def test_scanned_pages_without_ocr_are_counted_and_the_text_is_kept(tmp_path, parsers):
    parsers.ocr.enabled = False
    f = _pdf(tmp_path / "mixed.pdf", _text, _scan, _logo, _stamped_scan)

    parsed = parser_registry.extract_document(str(f), "pdf", parsers)

    assert parsed.text == f"[page 1]\n{PROSE}\n\n[page 4]\nP. 7"
    assert parsed.media_stats.ocr_missing == 2


def test_the_pictures_of_a_letterhead_scan_without_ocr_are_counted(tmp_path, parsers):
    parsers.ocr.enabled = False
    f = tmp_path / "scan.docx"
    _letterhead_scan(f, _header)
    assert parser_registry.extract_document(str(f), "docx", parsers).media_stats.ocr_missing == 1

    _letterhead_scan(f, _header, _paragraph)  # OCR would not read this one either
    assert parser_registry.extract_document(str(f), "docx", parsers).media_stats.ocr_missing == 0


class Clock:
    def __init__(self):
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch) -> Clock:
    fake = Clock()
    monkeypatch.setattr(ocr, "time", fake)
    return fake


@pytest.mark.usefixtures("no_fitz")
def test_a_scan_keeps_the_pages_read_before_half_of_the_time_limit(
    tmp_path, parsers, monkeypatch, clock
):
    parsers.file_timeout_s = 100
    f = tmp_path / "scan.pdf"
    _make_page(f, 200, 200, pages=4)

    def tick():
        clock.now += 30

    fake = RecordingOcr(on_call=tick)
    monkeypatch.setattr(parser_registry, "get_ocr_engine", lambda cfg: fake)

    text = extract_text(str(f), "pdf", parsers)

    assert fake.calls == 2  # 30 s, 60 s: over the half of 100 s
    assert "[page 2 (OCR)]" in text
    assert "[page 3" not in text


def test_out_of_time_is_no_answer_to_cache(clock):
    engine = FakeOcr()
    config = OcrConfig(enabled=True)
    with ocr.parse_deadline(10):
        assert ocr.hybrid_image_bytes_to_text(engine, config, _png_bytes()) == (engine.text, True)
        clock.now += 10
        assert ocr.hybrid_image_bytes_to_text(engine, config, _png_bytes()) == ("", False)
    assert engine.calls == 1
    assert ocr.hybrid_image_bytes_to_text(engine, config, _png_bytes()) == (engine.text, True)


def test_a_read_the_deadline_cut_short_is_not_cached(clock):
    def run_out():
        clock.now += 10

    engine = RecordingOcr(on_call=run_out, text="")
    with ocr.parse_deadline(10):
        result = ocr.hybrid_image_bytes_to_text(engine, OcrConfig(enabled=True), _png_bytes())
    assert result == ("", False)


def test_images_skipped_for_time_are_read_on_the_next_run(tmp_path, parsers, monkeypatch, clock):
    f = tmp_path / "scan.docx"
    _letterhead_scan(f, _paragraph)
    media = MediaConfig(dir=str(tmp_path / "media"))
    fake = FakeOcr(SCAN)
    monkeypatch.setattr(parser_registry, "get_ocr_engine", lambda cfg: fake)

    parsers.file_timeout_s = 0
    assert "Firstscanword" not in extract_text(str(f), "docx", parsers, media)
    assert fake.calls == 0
    parsers.file_timeout_s = 600
    assert "Firstscanword" in extract_text(str(f), "docx", parsers, media)


# --- finding and calling Tesseract --------------------------------------------------------------


class FakeTesseract:
    """Stands in for what starts the program: ``Tesseract._ask`` and pytesseract."""

    def __init__(self, monkeypatch, languages=("eng", "nld", "osd"), error=None):
        import pytesseract

        self.languages = list(languages)
        self.error = error
        self.calls: list[dict] = []
        self.module = pytesseract
        monkeypatch.setattr(pytesseract.pytesseract, "tesseract_cmd", "tesseract")
        monkeypatch.setattr(
            tesseract_module.Tesseract, "_ask", lambda found, *args: self._answer(found, *args)
        )
        monkeypatch.setattr(pytesseract, "image_to_string", self._read)

    def _record(self, **extra) -> None:
        self.calls.append(
            {
                "command": self.module.pytesseract.tesseract_cmd,
                "tessdata": self.module.pytesseract.environ.get("TESSDATA_PREFIX"),
                "threads": self.module.pytesseract.environ.get("OMP_THREAD_LIMIT"),
                **extra,
            }
        )

    def _answer(self, found, option, timeout_s) -> str:
        if option == "--list-langs":
            return "\n".join(['List of available languages in "/data/" (2):', *self.languages])
        self._record(
            command=found.command,
            tessdata=found.tessdata and str(found.tessdata),
            timeout=timeout_s,
        )
        if self.error is not None:
            raise self.error
        return "tesseract 5.5.0\n leptonica-1.87.0"

    def _read(self, image, lang, config, timeout) -> str:
        self._record(image=image, lang=lang, timeout=timeout)
        return " read text "


@pytest.fixture(autouse=True)
def _no_tesseract_environment(monkeypatch):
    monkeypatch.delenv("TESSDATA_PREFIX", raising=False)
    monkeypatch.delenv("OMP_THREAD_LIMIT", raising=False)


def _bundle_with_tesseract(root: Path) -> Bundle:
    program = root / "runtime" / "tesseract" / "tesseract"
    program.parent.mkdir(parents=True)
    program.write_bytes(b"")
    return Bundle(
        root=root,
        version=1,
        release="",
        os="linux",
        arch="x86_64",
        python_dir=root / "runtime" / "python",
        node_dir=None,
        llama_cpp_dir=None,
        tesseract_dir=program.parent,
    )


def test_the_bundled_tesseract_reads_with_its_own_language_data(tmp_path, monkeypatch):
    tesseract = FakeTesseract(monkeypatch)
    bundle = _bundle_with_tesseract(tmp_path / "Polder bundle")
    monkeypatch.setattr(tesseract_module, "current_bundle", lambda: bundle)
    config = OcrConfig(enabled=True)

    assert ocr.ocr_available(config) is True
    assert get_ocr_engine(config).image_bytes_to_text(_png_bytes()) == "read text"

    assert [c["command"] for c in tesseract.calls] == [str(bundle.tesseract)] * 2
    assert [c["tessdata"] for c in tesseract.calls] == [str(bundle.tessdata_dir)] * 2
    assert "TESSDATA_PREFIX" not in os.environ
    assert "OMP_THREAD_LIMIT" not in os.environ


def test_a_configured_tesseract_wins_from_the_bundled_one(tmp_path, monkeypatch):
    tesseract = FakeTesseract(monkeypatch)
    bundle = _bundle_with_tesseract(tmp_path)
    monkeypatch.setattr(tesseract_module, "current_bundle", lambda: bundle)

    assert ocr.ocr_available(OcrConfig(enabled=True, tesseract_path="/opt/own/tesseract"))
    assert tesseract.calls[0]["command"] == "/opt/own/tesseract"
    assert tesseract.calls[0]["tessdata"] is None


def test_without_a_bundle_tesseract_comes_from_the_path(monkeypatch):
    tesseract = FakeTesseract(monkeypatch)

    assert ocr.ocr_available(OcrConfig(enabled=True))
    assert tesseract.calls[0]["command"] == "tesseract"


@pytest.mark.parametrize(
    ("config", "languages", "error"),
    [
        (OcrConfig(enabled=False), ["eng"], None),
        (OcrConfig(enabled=True, engine="other"), ["eng"], None),
        (OcrConfig(enabled=True), ["deu", "osd"], None),
        (OcrConfig(enabled=True), ["eng"], RuntimeError("not found")),
        (OcrConfig(enabled=True), ["eng"], subprocess.TimeoutExpired("tesseract", 60)),
    ],
    ids=["off", "unknown engine", "no language", "no program", "hangs"],
)
def test_ocr_is_not_available(monkeypatch, config, languages, error):
    FakeTesseract(monkeypatch, languages, error)

    assert ocr.ocr_available(config) is False
    assert ocr.ocr_status(config) is False


def test_the_status_does_not_wait_for_a_program_that_starts_slowly(monkeypatch):
    """The gateway gives up after 5 seconds; a first start behind a virus scanner takes longer."""
    tesseract = FakeTesseract(monkeypatch)
    go_on = threading.Event()
    answer = tesseract._answer
    tesseract._answer = lambda *args: (go_on.wait(30), answer(*args))[1]
    config = OcrConfig(enabled=True, timeout_s=7)

    assert ocr.ocr_status(config, wait_s=0.01) is None
    assert ocr.ocr_status(config, wait_s=0.01) is None
    go_on.set()
    assert ocr.ocr_status(config, wait_s=30) is True
    assert ocr.ocr_available(config) is True
    # Started once, with the time limit of the configuration.
    assert [call["timeout"] for call in tesseract.calls] == [7]


def test_the_languages_in_use_are_the_installed_ones(monkeypatch):
    FakeTesseract(monkeypatch, ["nld", "eng", "osd"])

    assert ocr.ocr_languages(OcrConfig(enabled=False)) is None
    assert ocr.ocr_languages(OcrConfig(enabled=True, languages=["nld", "eng", "deu"])) == "eng+nld"


def test_a_missing_language_is_left_out_with_one_warning(monkeypatch, caplog):
    tesseract = FakeTesseract(monkeypatch, ["eng", "osd"])
    config = OcrConfig(enabled=True, languages=["eng", "nld"])

    with caplog.at_level("WARNING", logger="filesystem.ocr"):
        engine = get_ocr_engine(config)
        assert engine.available()
        assert engine.available()
        engine.image_bytes_to_text(_png_bytes())

    assert [r.getMessage() for r in caplog.records if "nld" in r.getMessage()] == [
        "Tesseract has no language data for nld (parsers.ocr.languages): OCR reads with eng only. "
        "Install the traineddata files, or remove the language from config.yaml."
    ]
    assert tesseract.calls[-1]["lang"] == "eng"


def test_a_language_pytesseract_cannot_list_is_trusted(monkeypatch):
    FakeTesseract(monkeypatch, ["eng"])
    config = OcrConfig(enabled=True, languages=["script/Latin"])

    assert ocr.ocr_available(config)
    assert get_ocr_engine(config).languages == ["script/Latin"]


def test_text_read_without_a_language_is_read_again_once_it_is_installed(
    tmp_path, parsers, monkeypatch
):
    f = tmp_path / "scan.docx"
    _letterhead_scan(f, _paragraph)
    media = MediaConfig(dir=str(tmp_path / "media"))

    def read(languages) -> int:
        reset_ocr_engine()
        tesseract = FakeTesseract(monkeypatch, languages)
        extract_text(str(f), "docx", parsers, media)
        return sum("lang" in call for call in tesseract.calls)

    assert read(["eng"]) == 1
    assert read(["eng"]) == 0  # cached
    assert read(["eng", "nld"]) == 1
    assert read(["eng", "nld"]) == 0


def test_text_read_from_an_image_stays_when_ocr_is_switched_off(tmp_path, parsers, monkeypatch):
    """A new parser version reads the file again; the image keeps the excerpt it had."""
    f = tmp_path / "letter.docx"
    _letterhead_scan(f, _paragraph)
    media = MediaConfig(dir=str(tmp_path / "media"))
    FakeTesseract(monkeypatch)
    before = extract_text(str(f), "docx", parsers, media)
    assert "read text" in before

    parsers.ocr = OcrConfig(enabled=False, languages=["eng"])

    assert extract_text(str(f), "docx", parsers, media) == before


@pytest.mark.parametrize("fmt", ["PNG", "JPEG", "GIF", "TIFF"])
def test_every_picture_reaches_tesseract_as_a_gray_png(monkeypatch, fmt):
    from PIL import Image

    tesseract = FakeTesseract(monkeypatch)
    buf = io.BytesIO()
    Image.new("RGB", (20, 10), "blue").save(buf, format=fmt)

    ocr.TesseractOcr(OcrConfig(enabled=True)).image_bytes_to_text(buf.getvalue())

    image = tesseract.calls[0]["image"]
    assert (image.mode, image.format, image.size) == ("L", None, (20, 10))  # None: saved as PNG


def test_a_transparent_background_is_white_for_tesseract(monkeypatch):
    from PIL import Image

    tesseract = FakeTesseract(monkeypatch)

    ocr.TesseractOcr(OcrConfig()).image_to_text(Image.new("RGBA", (4, 4), (0, 0, 0, 0)))

    assert tesseract.calls[0]["image"].getpixel((0, 0)) == 255


def test_a_tesseract_call_gets_no_more_than_the_time_left(monkeypatch, clock):
    tesseract = FakeTesseract(monkeypatch)
    engine = ocr.TesseractOcr(OcrConfig(enabled=True, timeout_s=60))

    engine.image_bytes_to_text(_png_bytes())
    with ocr.parse_deadline(25):
        engine.image_bytes_to_text(_png_bytes())

    assert [call["timeout"] for call in tesseract.calls] == [60, 25]
