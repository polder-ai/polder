"""Parser registry tests with generated fixture files.

Fixtures are always built in-test (python-docx / openpyxl / pypdf / Pillow);
nothing here reads real documents or data directories.

PyMuPDF (``fitz``) is an optional AGPL extra. Tests that need it, either to
exercise the PyMuPDF paths or to build a fixture PDF with embedded images, carry
``@pytest.mark.agpl`` and skip cleanly through the ``require_fitz`` fixture when
it is not installed. The rest of the suite, including the "PyMuPDF is missing"
degradation tests, runs without it.
"""

import importlib.util
import io
import logging
import os
import re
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
from polder_agent_filesystem.processor.parser_registry import (
    EmptyContentError,
    ParseError,
    ScannedContentError,
    extract_document,
    extract_text,
)


@pytest.fixture
def parsers() -> ParsersConfig:
    return ParsersConfig(
        extensions={
            "pdf": ParserExtensionConfig(enabled=True, max_pages=10),
            "docx": ParserExtensionConfig(enabled=True),
            "xlsx": ParserExtensionConfig(enabled=True, max_rows_per_sheet=100),
            "doc": ParserExtensionConfig(enabled=False),
        }
    )


@pytest.fixture
def media_cfg(tmp_path) -> MediaConfig:
    """Default media settings, but pointed at a throwaway store root."""
    return MediaConfig(dir=str(tmp_path / "mediastore"))


@pytest.fixture
def require_fitz():
    """Skip the test unless PyMuPDF (optional AGPL extra) is installed."""
    return pytest.importorskip("fitz")


@pytest.fixture
def no_fitz(monkeypatch):
    """Simulate a missing PyMuPDF: ``import fitz`` raises ImportError."""
    monkeypatch.setitem(sys.modules, "fitz", None)
    monkeypatch.setattr(parser_registry, "_FITZ_MISSING_LOGGED", False)


def _load_builders():
    path = Path(__file__).with_name("legacy_office_builders.py")
    spec = importlib.util.spec_from_file_location("legacy_office_builders", path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve their module through sys.modules
    spec.loader.exec_module(module)
    return module


b = _load_builders()


def _legacy_file(path: Path) -> Path:
    """A real Word 97 (.doc) or Excel (.xls) compound file: only those reach LibreOffice."""
    if path.suffix == ".doc":
        return b.build_doc(path, "Built-in text\r")
    return b.build_xls(path, {"S": [["cell"]]})


def _fake_soffice_path(tmp_path: Path) -> str:
    """A file that stands in for soffice: the tests mock libreoffice.run_tree, never run it.

    It must pass the checks of ``polder_sdk.libreoffice.check_binary`` (named soffice,
    executable, private), because ``method: "libreoffice"`` falls back to the built-in reader
    when parsers.libreoffice_path is refused.
    """
    fake = tmp_path / "soffice"
    fake.write_bytes(b"")
    fake.chmod(0o755)
    return str(fake)


def _png_bytes(width: int = 128, height: int = 128, noisy: bool = True) -> bytes:
    """A PNG fixture. Noise is incompressible, so it clears media.min_bytes;
    a flat colour of the same dimensions stays a few hundred bytes and is the
    fixture for 'decoration below the harvest floor'."""
    from PIL import Image

    if noisy:
        img = Image.frombytes("RGB", (width, height), os.urandom(width * height * 3))
    else:
        img = Image.new("RGB", (width, height), "white")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


class FakeOcr:
    """Scripted OCR engine — no Tesseract binary needed."""

    def __init__(self, text="SCREENSHOT: Save button in the billing menu", is_available=True):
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


def _make_docx(
    path: Path,
    paragraphs: list[str],
    table: list[list[str]] | None = None,
    images: list[bytes] | None = None,
):
    import docx

    d = docx.Document()
    for p in paragraphs:
        d.add_paragraph(p)
    if table:
        t = d.add_table(rows=len(table), cols=len(table[0]))
        for r, row in enumerate(table):
            for c, val in enumerate(row):
                t.cell(r, c).text = val
    for blob in images or []:
        d.add_picture(io.BytesIO(blob))
    d.save(str(path))


def _make_text_pdf(path: Path, pages: list[str]) -> None:
    """A text-layer PDF written byte by byte, so no PDF library is needed.

    One Helvetica text line per page. The cross-reference table is computed
    properly, which keeps pypdf (and PyMuPDF, when installed) from having to
    repair the file.
    """
    n = len(pages)
    objects: list[bytes] = [b"<< /Type /Catalog /Pages 2 0 R >>"]
    kids = " ".join(f"{3 + 2 * i} 0 R" for i in range(n))
    objects.append(f"<< /Type /Pages /Kids [{kids}] /Count {n} >>".encode())
    font_ref = 3 + 2 * n
    for i, text in enumerate(pages):
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            f"/Contents {4 + 2 * i} 0 R "
            f"/Resources << /Font << /F1 {font_ref} 0 R >> >> >>".encode()
        )
        stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode()
        objects.append(b"<< /Length %d >>\nstream\n%s\nendstream" % (len(stream), stream))
    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")

    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n%s\nendobj\n" % (number, body)
    xref_at = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    for offset in offsets:
        out += b"%010d 00000 n \n" % offset
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (
        len(objects) + 1,
        xref_at,
    )
    path.write_bytes(bytes(out))


def _make_blank_pdf(path: Path) -> None:
    """A one-page PDF with no text and no images."""
    from pypdf import PdfWriter

    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    with path.open("wb") as fh:
        writer.write(fh)


def _make_xlsx(path: Path, sheets: dict[str, list[list]]):
    from openpyxl import Workbook

    wb = Workbook()
    wb.remove(wb.active)
    for name, rows in sheets.items():
        ws = wb.create_sheet(title=name)
        for row in rows:
            ws.append(row)
    wb.save(str(path))


def test_docx_paragraphs_and_tables(tmp_path, parsers):
    f = tmp_path / "manual.docx"
    _make_docx(
        f,
        ["Billing manual", "Chapter about gateway connections."],
        table=[["field", "value"], ["system", "Gateway"]],
    )
    text = extract_text(str(f), "docx", parsers)
    assert "Billing manual" in text
    assert "gateway connections" in text
    assert "field | value" in text
    assert "system | Gateway" in text


def test_docx_paragraphs_and_tables_keep_body_order(tmp_path, parsers):
    """Finding 29: a table follows its own heading, not every paragraph of the document.

    Writing all paragraphs before all tables took each table away from its heading, so a
    calculation lost the table's caption and a retrieval chunk its context. The text format of
    a paragraph and a table row is unchanged.
    """
    import docx

    f = tmp_path / "price-list.docx"
    d = docx.Document()
    d.add_heading("Section A: grains", level=1)
    t = d.add_table(rows=2, cols=2)
    for r, row in enumerate([["Item", "Price"], ["Example grain B", "254"]]):
        for c, val in enumerate(row):
            t.cell(r, c).text = val
    d.add_paragraph("  Section B: fruit  ")
    d.add_paragraph("")
    t = d.add_table(rows=2, cols=3)
    for r, row in enumerate([["Item", "Unit", "Price"], ["Example fruit A", "", "2,40"]]):
        for c, val in enumerate(row):
            t.cell(r, c).text = val
    d.add_paragraph("End of list.")
    d.save(str(f))

    assert extract_text(str(f), "docx", parsers) == (
        "Section A: grains\n\n"
        "Item | Price\nExample grain B | 254\n\n"
        "Section B: fruit\n\n"
        "Item | Unit | Price\nExample fruit A |  | 2,40\n\n"
        "End of list."
    )


def test_xlsx_sheets_with_prefix(tmp_path, parsers):
    f = tmp_path / "overview.xlsx"
    _make_xlsx(f, {"Webservices": [["endpoint", "protocol"], ["orders", "SOAP"]], "Empty": []})
    text = extract_text(str(f), "xlsx", parsers)
    assert "[sheet: Webservices]" in text
    assert "orders | SOAP" in text
    assert "Empty" not in text  # empty sheets are omitted


def test_renamed_file_rejected_by_sniffing(tmp_path, parsers):
    fake = tmp_path / "fake.pdf"
    fake.write_bytes(b"this is not a pdf at all")
    with pytest.raises(ParseError, match="magic bytes"):
        extract_text(str(fake), "pdf", parsers)


def test_docx_sniffing_rejects_plain_zip(tmp_path, parsers):
    import zipfile

    fake = tmp_path / "fake.docx"
    with zipfile.ZipFile(fake, "w") as zf:
        zf.writestr("other.txt", "data")
    with pytest.raises(ParseError, match="missing word/"):
        extract_text(str(fake), "docx", parsers)


def test_disabled_extension_raises(tmp_path, parsers):
    f = tmp_path / "legacy.doc"
    _legacy_file(f)
    with pytest.raises(ParseError, match="no enabled parser"):
        extract_text(str(f), "doc", parsers)


def test_unknown_extension_raises(tmp_path, parsers):
    f = tmp_path / "program.exe"
    f.write_bytes(b"MZ")
    with pytest.raises(ParseError, match="no enabled parser"):
        extract_text(str(f), "exe", parsers)


def test_empty_docx_raises(tmp_path, parsers):
    f = tmp_path / "empty.docx"
    _make_docx(f, [])
    with pytest.raises(ParseError, match="no extractable text"):
        extract_text(str(f), "docx", parsers)


class _EmptyPdfPage:
    def extract_text(self):
        return ""


class _FakeEmptyPdfReader:
    """Simulates pypdf finding no text at all (e.g. a font-encoding gap)."""

    def __init__(self, _path):
        self.pages = [_EmptyPdfPage()]


def test_xlsx_formula_without_cache_recovered_via_fallback(tmp_path, parsers):
    from openpyxl import Workbook

    f = tmp_path / "formulas.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.title = "Calculations"
    ws["A1"] = "=1+1"  # openpyxl never computes formulas, so no cached value
    ws["B1"] = "=2+2"
    wb.save(str(f))

    # data_only=True alone would see None for every formula cell here.
    text = extract_text(str(f), "xlsx", parsers)
    assert "1+1" in text
    assert "2+2" in text


def _break_first_row_vmerge(table) -> None:
    """Mark the top-left cell as a vertical-merge *continuation*.

    Structurally invalid (there is no row above to merge into) but Word
    renders it and LibreOffice emits it when converting legacy .doc files.
    python-docx raises ValueError on .rows for such a table.
    """
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    tc_pr = table.cell(0, 0)._tc.get_or_add_tcPr()
    v_merge = OxmlElement("w:vMerge")
    v_merge.set(qn("w:val"), "continue")
    tc_pr.append(v_merge)


def test_docx_malformed_table_keeps_document_text(tmp_path, parsers):
    """One unreadable table must not cost the whole document's text."""
    import docx

    f = tmp_path / "broken-table.docx"
    d = docx.Document()
    d.add_paragraph("Migration note")
    t = d.add_table(rows=2, cols=2)
    t.cell(0, 0).text = "system"
    t.cell(0, 1).text = "Gateway"
    t.cell(1, 0).text = "status"
    t.cell(1, 1).text = "active"
    _break_first_row_vmerge(t)
    d.save(str(f))

    text = extract_text(str(f), "docx", parsers)
    assert "Migration note" in text  # paragraphs survive
    assert "Gateway" in text  # table words survive via fallback


def test_legacy_office_gives_each_process_its_own_profile(tmp_path, monkeypatch):
    """Concurrent soffice processes sharing a profile exit 1 with no stderr."""
    from polder_agent_filesystem.processor import parser_registry

    captured: list[list[str]] = []

    class _Proc:
        returncode = 1
        stdout = b""
        stderr = b""

    def _fake_run(cmd, **_kw):
        captured.append(cmd)
        return _Proc()

    monkeypatch.setattr(parser_registry.libreoffice, "run_tree", _fake_run)
    monkeypatch.setattr(parser_registry, "_LO_PROFILE_DIR", None)

    cfg = ParsersConfig(
        extensions={"doc": ParserExtensionConfig(enabled=True, method="libreoffice")},
        libreoffice_path=_fake_soffice_path(tmp_path),
    )
    f = tmp_path / "legacy.doc"
    _legacy_file(f)

    # The conversion itself, not extract_document: that one falls back to the built-in reader.
    with pytest.raises(ParseError):
        parser_registry.parse_legacy_office(f, cfg.extensions["doc"], cfg)

    assert any(a.startswith("-env:UserInstallation=file:///") for a in captured[0]), (
        "every soffice invocation needs a private user profile"
    )


def test_legacy_office_silent_failure_still_reports_a_reason(tmp_path, monkeypatch):
    """A profile clash prints nothing; the error must not be a bare 'exit 1:'."""
    from polder_agent_filesystem.processor import parser_registry

    class _Proc:
        returncode = 1
        stdout = b""
        stderr = b""

    monkeypatch.setattr(parser_registry.libreoffice, "run_tree", lambda cmd, **kw: _Proc())
    monkeypatch.setattr(parser_registry, "_LO_PROFILE_DIR", None)

    cfg = ParsersConfig(
        extensions={"doc": ParserExtensionConfig(enabled=True, method="libreoffice")},
        libreoffice_path=_fake_soffice_path(tmp_path),
    )
    f = tmp_path / "legacy.doc"
    _legacy_file(f)

    # The conversion itself, not extract_document: that one falls back to the built-in reader.
    with pytest.raises(ParseError, match="no output on stdout/stderr"):
        parser_registry.parse_legacy_office(f, cfg.extensions["doc"], cfg)


@pytest.mark.agpl
@pytest.mark.usefixtures("require_fitz")
def test_pdf_pymupdf_fallback_recovers_text(tmp_path, parsers, monkeypatch):
    import pypdf

    f = tmp_path / "encoded.pdf"
    _make_text_pdf(f, ["Billing manual text"])

    monkeypatch.setattr(pypdf, "PdfReader", _FakeEmptyPdfReader)
    text = extract_text(str(f), "pdf", parsers)
    assert "Billing manual text" in text


def test_pdf_genuinely_empty_raises_after_fallback(tmp_path, parsers, monkeypatch):
    """Runs with or without PyMuPDF: the outcome is the same either way."""
    import pypdf

    f = tmp_path / "blank.pdf"
    _make_blank_pdf(f)  # no text, no images

    monkeypatch.setattr(pypdf, "PdfReader", _FakeEmptyPdfReader)
    with pytest.raises(EmptyContentError):
        extract_text(str(f), "pdf", parsers)


def _make_image_only_pdf(path: Path) -> None:
    """A one-page PDF with a picture and no text layer, like a page scan.

    The picture is flat, so the media harvest (when PyMuPDF is installed) drops it as
    decoration and the document still ends without any text.
    """
    from PIL import Image

    Image.new("RGB", (64, 64), "white").save(str(path), format="PDF")


def test_pdf_with_only_an_image_and_no_ocr_is_reported_as_scanned(tmp_path, parsers):
    f = tmp_path / "scan.pdf"
    _make_image_only_pdf(f)

    with pytest.raises(ScannedContentError, match="scanned document") as caught:
        extract_text(str(f), "pdf", parsers)
    assert "OCR" in str(caught.value)
    assert isinstance(caught.value, EmptyContentError)  # callers that do not care still work


def test_pdf_with_only_an_image_and_ocr_enabled_but_missing_is_reported_as_scanned(
    tmp_path, parsers, monkeypatch
):
    parsers.ocr = OcrConfig(enabled=True, min_chars=5)
    monkeypatch.setattr(parser_registry, "get_ocr_engine", lambda cfg: FakeOcr(is_available=False))
    f = tmp_path / "scan.pdf"
    _make_image_only_pdf(f)

    with pytest.raises(ScannedContentError):
        extract_text(str(f), "pdf", parsers)


def test_pipeline_worker_names_a_scan_in_the_message_it_stores(tmp_path, parsers):
    from polder_agent_filesystem.pipeline.parse_worker import parse_worker

    f = tmp_path / "scan.pdf"
    _make_image_only_pdf(f)

    _hash, text, tag, message, _media, _counters = parse_worker((str(f), "pdf", ""), parsers)

    assert (text, tag) == (None, "empty")
    assert message.startswith("scanned document")


def test_blank_pdf_without_images_is_empty_not_scanned(tmp_path, parsers):
    f = tmp_path / "blank.pdf"
    _make_blank_pdf(f)

    with pytest.raises(EmptyContentError) as caught:
        extract_text(str(f), "pdf", parsers)
    assert not isinstance(caught.value, ScannedContentError)


@pytest.mark.agpl
@pytest.mark.usefixtures("require_fitz")
def test_pdf_with_only_an_image_reads_as_scanned_with_pymupdf_too(tmp_path, parsers, media_cfg):
    f = tmp_path / "scan.pdf"
    _make_image_only_pdf(f)

    with pytest.raises(ScannedContentError):
        extract_document(str(f), "pdf", parsers, media_cfg)


def test_scan_that_ocr_cannot_read_stays_empty(tmp_path, parsers, monkeypatch):
    """OCR ran and found nothing: that is not "this version cannot read scans"."""
    parsers.ocr = OcrConfig(enabled=True, min_chars=5)
    monkeypatch.setattr(parser_registry, "get_ocr_engine", lambda cfg: FakeOcr(text=""))
    f = tmp_path / "scan.pdf"
    _make_image_only_pdf(f)

    with pytest.raises(EmptyContentError) as caught:
        extract_text(str(f), "pdf", parsers)
    assert not isinstance(caught.value, ScannedContentError)


# --- PyMuPDF is optional: these run without it --------------------------------


def test_pdf_text_layer_is_extracted_without_pymupdf(tmp_path, parsers, media_cfg, no_fitz):
    """pypdf alone must keep reading ordinary PDFs, even with media harvesting on."""
    f = tmp_path / "manual.pdf"
    _make_text_pdf(f, ["Billing manual text", "Second page text"])

    parsed = extract_document(str(f), "pdf", parsers, media_cfg)

    assert "[page 1]\nBilling manual text" in parsed.text
    assert "Second page text" in parsed.text
    assert parsed.media == []
    assert "[image:" not in parsed.text


def test_pdf_without_text_and_without_pymupdf_is_empty_not_an_import_error(
    tmp_path,
    parsers,
    media_cfg,
    no_fitz,
    monkeypatch,
):
    """Neither pypdf nor the missing fallback may surface as a ModuleNotFoundError,
    and scanned-PDF OCR (which renders pages through PyMuPDF) is skipped."""
    parsers.ocr = OcrConfig(enabled=True, min_chars=5)
    fake = FakeOcr()
    monkeypatch.setattr(parser_registry, "get_ocr_engine", lambda cfg: fake)
    f = tmp_path / "blank.pdf"
    _make_blank_pdf(f)

    with pytest.raises(EmptyContentError):
        extract_document(str(f), "pdf", parsers, media_cfg)
    assert fake.calls == 0


def test_missing_pymupdf_is_reported_once_per_process(
    tmp_path,
    parsers,
    media_cfg,
    no_fitz,
    caplog,
):
    f = tmp_path / "manual.pdf"
    _make_text_pdf(f, ["Billing manual text"])

    with caplog.at_level(logging.WARNING, logger="filesystem.parser"):
        extract_document(str(f), "pdf", parsers, media_cfg)
        extract_document(str(f), "pdf", parsers, media_cfg)

    warnings = [r for r in caplog.records if "PyMuPDF is not installed" in r.getMessage()]
    assert len(warnings) == 1
    assert "pdf-fallback-agpl" in warnings[0].getMessage()


# --- Embedded image harvesting ------------------------------------------------
# The parsers ALWAYS harvest embedded raster images, not only in the zero-text
# OCR fallback: bytes to the MediaStore, a [image: ...] marker at the
# position of the image, metadata back to the orchestrator.

# Same shape as rag.index_manager._IMAGE_MARKER_RE, which parses these markers.
_MARKER_RE = re.compile(r"\[image: (?P<name>[^\n\]]+?)(?: — [^\]]*)?\]")


def _stored_files(media_cfg: MediaConfig) -> list[Path]:
    return sorted(p for p in Path(media_cfg.dir).rglob("*") if p.is_file())


def _make_xlsx_with_image(path: Path, blob: bytes, cell_value: str = "endpoint"):
    from openpyxl import Workbook
    from openpyxl.drawing.image import Image as XlImage
    from PIL import Image as PilImage

    wb = Workbook()
    ws = wb.active
    ws.title = "Webservices"
    ws["A1"] = cell_value
    ws.add_image(XlImage(PilImage.open(io.BytesIO(blob))), "C3")
    wb.save(str(path))


def _make_pdf_with_image_on_page_two(path: Path, blob: bytes):
    import fitz

    doc = fitz.open()
    p1 = doc.new_page()
    p1.insert_text((72, 72), "First page about billing")
    p2 = doc.new_page()
    p2.insert_text((72, 72), "Second page about the gateway")
    p2.insert_image(fitz.Rect(50, 120, 250, 320), stream=blob)
    doc.save(str(path))
    doc.close()


def test_docx_embedded_image_is_harvested_and_marked(tmp_path, parsers, media_cfg):
    f = tmp_path / "manual.docx"
    _make_docx(f, ["Step 1: open the menu."], images=[_png_bytes()])

    parsed = extract_document(str(f), "docx", parsers, media_cfg)

    assert "Step 1: open the menu." in parsed.text
    assert "[image: image1.png]" in parsed.text
    assert len(parsed.media) == 1
    item = parsed.media[0]
    assert re.fullmatch(r"[a-f0-9]{64}", item["media_id"])
    assert item["file_name"] == "image1.png"
    assert (item["ext"], item["mime"]) == ("png", "image/png")
    assert (item["width"], item["height"]) == (128, 128)
    assert item["position"] == 0
    # The bytes really landed in the content-addressed store.
    stored = _stored_files(media_cfg)
    assert len(stored) == 1
    assert stored[0].name == f"{item['media_id']}.png"
    assert stored[0].parent.name == item["media_id"][:2]
    assert stored[0].stat().st_size == item["byte_size"]


def test_xlsx_embedded_image_is_harvested_and_marked(tmp_path, parsers, media_cfg):
    f = tmp_path / "overview.xlsx"
    _make_xlsx_with_image(f, _png_bytes())

    parsed = extract_document(str(f), "xlsx", parsers, media_cfg)

    assert "[sheet: Webservices]" in parsed.text  # cell text still extracted
    assert "[image: image1.png]" in parsed.text
    assert len(parsed.media) == 1
    assert len(_stored_files(media_cfg)) == 1


@pytest.mark.agpl
@pytest.mark.usefixtures("require_fitz")
def test_pdf_image_marker_lands_on_its_own_page(tmp_path, parsers, media_cfg):
    """The marker must sit in the [page 2] block, not drift to the end."""
    f = tmp_path / "manual.pdf"
    _make_pdf_with_image_on_page_two(f, _png_bytes())

    parsed = extract_document(str(f), "pdf", parsers, media_cfg)

    assert len(parsed.media) == 1
    assert parsed.media[0]["file_name"] == "page2-image1.png"
    page_two = parsed.text.split("[page 2]", 1)[1]
    assert "[image: page2-image1.png]" in page_two
    assert "[image:" not in parsed.text.split("[page 2]", 1)[0]


@pytest.mark.agpl
@pytest.mark.usefixtures("require_fitz")
def test_image_only_pdf_page_still_gets_a_page_header(tmp_path, parsers, media_cfg):
    """A page with no text layer keeps its position via a bare [page N]."""
    import fitz

    f = tmp_path / "image-only.pdf"
    doc = fitz.open()
    p1 = doc.new_page()
    p1.insert_text((72, 72), "Introduction")
    p2 = doc.new_page()
    p2.insert_image(fitz.Rect(50, 50, 250, 250), stream=_png_bytes())
    doc.save(str(f))
    doc.close()

    text = extract_document(str(f), "pdf", parsers, media_cfg).text
    assert "[page 2]\n[image: page2-image1.png]" in text


def test_marker_carries_the_ocr_excerpt(tmp_path, parsers, media_cfg, monkeypatch):
    parsers.ocr = OcrConfig(enabled=True, min_chars=5)
    fake = FakeOcr()
    monkeypatch.setattr(parser_registry, "get_ocr_engine", lambda cfg: fake)

    f = tmp_path / "with-ocr.docx"
    _make_docx(f, ["Introduction."], images=[_png_bytes()])
    parsed = extract_document(str(f), "docx", parsers, media_cfg)

    assert f"[image: image1.png — {fake.text}]" in parsed.text
    assert parsed.media[0]["ocr_text"] == fake.text
    # The excerpt is capped; the full OCR text goes to the media row.
    assert _MARKER_RE.search(parsed.text).group("name") == "image1.png"


def test_marker_keeps_filename_only_when_ocr_is_unavailable(
    tmp_path,
    parsers,
    media_cfg,
    monkeypatch,
):
    """A missing Tesseract binary must never cost the image itself."""
    parsers.ocr = OcrConfig(enabled=True, min_chars=5)
    fake = FakeOcr(is_available=False)
    monkeypatch.setattr(parser_registry, "get_ocr_engine", lambda cfg: fake)

    f = tmp_path / "without-ocr.docx"
    _make_docx(f, ["Introduction."], images=[_png_bytes()])
    parsed = extract_document(str(f), "docx", parsers, media_cfg)

    assert "[image: image1.png]" in parsed.text
    assert " — " not in parsed.text
    assert fake.calls == 0
    assert parsed.media[0]["ocr_text"] == ""
    assert len(_stored_files(media_cfg)) == 1


def test_ocr_of_a_screenshot_only_docx_runs_once_not_twice(
    tmp_path,
    parsers,
    media_cfg,
    monkeypatch,
):
    """The zero-text fallback reuses the harvest's OCR instead of redoing it."""
    parsers.ocr = OcrConfig(enabled=True, min_chars=5)
    fake = FakeOcr()
    monkeypatch.setattr(parser_registry, "get_ocr_engine", lambda cfg: fake)

    f = tmp_path / "screenshots.docx"
    _make_docx(f, [], images=[_png_bytes()])
    parsed = extract_document(str(f), "docx", parsers, media_cfg)

    assert "[image 1 (OCR)]" in parsed.text  # fallback text still there
    assert "[image: image1.png — " in parsed.text
    assert fake.calls == 1, "the image must not be sent through Tesseract twice"


def test_decorative_image_below_min_bytes_is_not_harvested(
    tmp_path,
    parsers,
    media_cfg,
):
    f = tmp_path / "with-logo.docx"
    _make_docx(f, ["Plain text."], images=[_png_bytes(noisy=False)])

    parsed = extract_document(str(f), "docx", parsers, media_cfg)

    assert parsed.media == []
    assert "[image:" not in parsed.text
    assert _stored_files(media_cfg) == []


def test_image_below_min_dimensions_is_not_harvested(tmp_path, parsers, media_cfg):
    media_cfg.min_bytes = 100  # isolate the dimension filter
    f = tmp_path / "with-icon.docx"
    _make_docx(f, ["Plain text."], images=[_png_bytes(32, 32)])

    parsed = extract_document(str(f), "docx", parsers, media_cfg)

    assert parsed.media == []
    assert "[image:" not in parsed.text


def test_harvest_stops_at_max_per_doc(tmp_path, parsers, media_cfg):
    media_cfg.max_per_doc = 2
    f = tmp_path / "many-images.docx"
    _make_docx(f, ["Text."], images=[_png_bytes() for _ in range(5)])

    parsed = extract_document(str(f), "docx", parsers, media_cfg)

    assert len(parsed.media) == 2
    assert parsed.text.count("[image: ") == 2


def test_identical_images_share_one_media_id_and_one_file(
    tmp_path,
    parsers,
    media_cfg,
):
    """Content addressing: the same screenshot in two documents is stored once."""
    blob = _png_bytes()
    a = tmp_path / "a.docx"
    b = tmp_path / "b.docx"
    _make_docx(a, ["Document A."], images=[blob])
    _make_docx(b, ["Document B."], images=[blob])

    first = extract_document(str(a), "docx", parsers, media_cfg)
    second = extract_document(str(b), "docx", parsers, media_cfg)

    assert first.media[0]["media_id"] == second.media[0]["media_id"]
    assert len(_stored_files(media_cfg)) == 1


def test_without_media_config_nothing_is_harvested(tmp_path, parsers, media_cfg):
    """extract_text (no media config) keeps the pre-harvest output shape."""
    f = tmp_path / "manual.docx"
    _make_docx(f, ["Step 1: open the menu."], images=[_png_bytes()])

    text = extract_text(str(f), "docx", parsers)

    assert "[image:" not in text
    assert not Path(media_cfg.dir).exists()


def test_a_broken_store_never_fails_the_document(
    tmp_path,
    parsers,
    media_cfg,
    monkeypatch,
):
    """Harvesting is best-effort: a store write failure costs the images, not
    the document's text."""

    def _boom(*_a, **_kw):
        raise OSError("disk full")

    monkeypatch.setattr(parser_registry.MediaStore, "put", _boom)
    f = tmp_path / "manual.docx"
    _make_docx(f, ["Step 1: open the menu."], images=[_png_bytes()])

    parsed = extract_document(str(f), "docx", parsers, media_cfg)

    assert "Step 1: open the menu." in parsed.text
    assert parsed.media == []


# --- Media counters ---------------------------------------------------------
# Without a per-reason tally, a filter set one notch too strict empties the
# harvest and the only symptom is an index that answers without pictures.


def test_counters_tally_what_was_harvested(tmp_path, parsers, media_cfg):
    f = tmp_path / "manual.docx"
    _make_docx(f, ["Text."], images=[_png_bytes(), _png_bytes(160, 160)])

    stats = extract_document(str(f), "docx", parsers, media_cfg).media_stats

    assert stats.harvested == 2
    assert stats.dropped == {}
    assert stats.total_dropped == 0


def test_counter_names_min_bytes_as_the_drop_reason(tmp_path, parsers, media_cfg):
    f = tmp_path / "with-logo.docx"
    _make_docx(f, ["Text."], images=[_png_bytes(noisy=False)])

    stats = extract_document(str(f), "docx", parsers, media_cfg).media_stats

    assert stats.harvested == 0
    assert stats.dropped == {"min_bytes": 1}


def test_counter_names_min_dimensions_as_the_drop_reason(tmp_path, parsers, media_cfg):
    media_cfg.min_bytes = 100  # isolate the dimension filter
    f = tmp_path / "with-icon.docx"
    _make_docx(f, ["Text."], images=[_png_bytes(32, 32)])

    stats = extract_document(str(f), "docx", parsers, media_cfg).media_stats

    assert stats.dropped == {"min_dimensions": 1}


def test_counter_names_max_pixels_as_the_drop_reason(tmp_path, parsers, media_cfg):
    """Bytes and pixels answer different questions.

    A 128x128 noise PNG clears max_bytes comfortably; it is the pixel count
    that decides what decoding it costs, and only that number scales with the
    RGB buffer the OCR path allocates.
    """
    media_cfg.max_pixels = 1000  # 128x128 is 16_384 pixels
    f = tmp_path / "diagram.docx"
    _make_docx(f, ["Text."], images=[_png_bytes()])

    stats = extract_document(str(f), "docx", parsers, media_cfg).media_stats

    assert stats.harvested == 0
    assert stats.dropped == {"max_pixels": 1}


def test_zero_max_pixels_disables_the_ceiling(tmp_path, parsers, media_cfg):
    media_cfg.max_pixels = 0
    f = tmp_path / "diagram.docx"
    _make_docx(f, ["Text."], images=[_png_bytes()])

    stats = extract_document(str(f), "docx", parsers, media_cfg).media_stats

    assert stats.harvested == 1
    assert stats.dropped == {}


def test_counter_names_max_bytes_as_the_drop_reason(tmp_path, parsers, media_cfg):
    media_cfg.max_bytes = 1024
    f = tmp_path / "large-photo.docx"
    _make_docx(f, ["Text."], images=[_png_bytes()])

    stats = extract_document(str(f), "docx", parsers, media_cfg).media_stats

    assert stats.dropped == {"max_bytes": 1}


def test_counter_names_allowed_ext_as_the_drop_reason(tmp_path, parsers, media_cfg):
    media_cfg.allowed_ext = ["gif"]
    f = tmp_path / "with-png.docx"
    _make_docx(f, ["Text."], images=[_png_bytes()])

    stats = extract_document(str(f), "docx", parsers, media_cfg).media_stats

    assert stats.dropped == {"allowed_ext": 1}


def test_counter_reports_how_many_images_the_cap_left_behind(
    tmp_path,
    parsers,
    media_cfg,
):
    """'20 of 22' is a different decision from '20 of 300', so the cap counts
    the candidates it skips instead of merely noting that it fired."""
    media_cfg.max_per_doc = 2
    f = tmp_path / "many-images.docx"
    _make_docx(f, ["Text."], images=[_png_bytes() for _ in range(5)])

    parsed = extract_document(str(f), "docx", parsers, media_cfg)

    assert parsed.media_stats.harvested == 2
    assert parsed.media_stats.dropped == {"max_per_doc": 3}
    assert parsed.text.count("[image: ") == 2  # full_text unchanged


@pytest.mark.agpl
@pytest.mark.usefixtures("require_fitz")
def test_pdf_counts_the_images_beyond_the_cap_on_later_pages(
    tmp_path,
    parsers,
    media_cfg,
):
    """The PDF walk used to stop at the cap, so everything after it was
    invisible; it now collects every candidate and counts the ones the cap
    rejects. PDFs read their cap from max_per_doc_pdf."""
    import fitz

    media_cfg.max_per_doc_pdf = 1
    f = tmp_path / "dikke-manual.pdf"
    doc = fitz.open()
    for i in range(3):
        page = doc.new_page()
        page.insert_text((72, 72), f"Page {i + 1} about billing")
        page.insert_image(fitz.Rect(50, 120, 250, 320), stream=_png_bytes())
    doc.save(str(f))
    doc.close()

    parsed = extract_document(str(f), "pdf", parsers, media_cfg)

    assert parsed.media_stats.harvested == 1
    assert parsed.media_stats.dropped == {"max_per_doc": 2}
    assert parsed.text.count("[image: ") == 1  # full_text unchanged


def test_counters_survive_a_document_that_yields_no_text(
    tmp_path,
    parsers,
    media_cfg,
):
    """A document whose images all fall through the filters ends as
    EmptyContentError — the tally must still reach the caller, which is why it
    is passed IN rather than returned on the ParsedDocument alone."""
    from polder_agent_filesystem.storage.models import MediaCounters

    counters = MediaCounters()
    f = tmp_path / "decoration-only.docx"
    _make_docx(f, [], images=[_png_bytes(noisy=False)])

    with pytest.raises(EmptyContentError):
        extract_document(str(f), "docx", parsers, media_cfg, counters)

    assert counters.harvested == 0
    assert counters.dropped == {"min_bytes": 1}


def test_media_summary_line_lists_only_the_reasons_that_fired():
    from polder_agent_filesystem.storage.models import MediaCounters

    counters = MediaCounters(harvested=8, ocred=5, ocr_cache_hits=3)
    counters.drop("min_bytes", 4)
    counters.drop("max_per_doc")

    line = counters.summary_line()

    assert line == (
        "Media: 8 harvested, 5 OCR'd, 3 OCR cache hits, 5 dropped (min_bytes 4, max_per_doc 1)"
    )
    assert MediaCounters().summary_line().endswith("0 dropped")


def test_media_counters_merge_and_reject_unknown_reasons():
    from polder_agent_filesystem.storage.models import MediaCounters

    total = MediaCounters(harvested=1, ocred=1)
    other = MediaCounters(harvested=2, ocr_cache_hits=3)
    other.drop("allowed_ext")
    total.merge(other)

    assert (total.harvested, total.ocred, total.ocr_cache_hits) == (3, 1, 3)
    assert total.dropped == {"allowed_ext": 1}
    with pytest.raises(ValueError, match="unknown media drop reason"):
        total.drop("vibes")


# --- OCR reuse via the content-addressed store -------------------------------
# The parse workers have no database connection, so media.ocr_text is out of
# reach; the sidecar next to the bytes is what keeps the next parser bump from
# sending the whole corpus through Tesseract again.


def _ocr_sidecars(media_cfg: MediaConfig) -> list[Path]:
    return sorted(Path(media_cfg.dir).rglob("*.ocr.txt"))


def test_second_parse_reuses_the_cached_ocr_text(tmp_path, parsers, media_cfg, monkeypatch):
    parsers.ocr = OcrConfig(enabled=True, min_chars=5)
    fake = FakeOcr()
    monkeypatch.setattr(parser_registry, "get_ocr_engine", lambda cfg: fake)

    f = tmp_path / "manual.docx"
    _make_docx(f, ["Step 1: open the menu."], images=[_png_bytes()])

    first = extract_document(str(f), "docx", parsers, media_cfg)
    assert (fake.calls, first.media_stats.ocred, first.media_stats.ocr_cache_hits) == (1, 1, 0)
    assert len(_ocr_sidecars(media_cfg)) == 1

    second = extract_document(str(f), "docx", parsers, media_cfg)

    assert fake.calls == 1, "the same bytes must not be OCR'd twice"
    assert (second.media_stats.ocred, second.media_stats.ocr_cache_hits) == (0, 1)
    # Acceptance criterion: byte-identical full_text.
    assert second.text == first.text
    assert second.media[0]["ocr_text"] == fake.text


@pytest.mark.agpl
@pytest.mark.usefixtures("require_fitz")
def test_pdf_harvest_reuses_the_cached_ocr_text(tmp_path, parsers, media_cfg, monkeypatch):
    parsers.ocr = OcrConfig(enabled=True, min_chars=5)
    fake = FakeOcr()
    monkeypatch.setattr(parser_registry, "get_ocr_engine", lambda cfg: fake)

    f = tmp_path / "manual.pdf"
    _make_pdf_with_image_on_page_two(f, _png_bytes())

    first = extract_document(str(f), "pdf", parsers, media_cfg)
    assert (fake.calls, first.media_stats.ocred) == (1, 1)

    second = extract_document(str(f), "pdf", parsers, media_cfg)

    assert fake.calls == 1
    assert second.media_stats.ocr_cache_hits == 1
    assert second.text == first.text


def test_an_image_without_text_is_not_re_ocred_next_run(tmp_path, parsers, media_cfg, monkeypatch):
    """'cached, no text' ("") must be distinguishable from 'not cached' (None),
    or every text-free image goes through Tesseract on every single run."""
    parsers.ocr = OcrConfig(enabled=True, min_chars=5)
    fake = FakeOcr(text="")
    monkeypatch.setattr(parser_registry, "get_ocr_engine", lambda cfg: fake)

    f = tmp_path / "decorative.docx"
    _make_docx(f, ["Text."], images=[_png_bytes()])

    extract_document(str(f), "docx", parsers, media_cfg)
    assert fake.calls == 1
    second = extract_document(str(f), "docx", parsers, media_cfg)

    assert fake.calls == 1
    assert second.media_stats.ocr_cache_hits == 1
    assert second.media[0]["ocr_text"] == ""


def test_changing_the_ocr_language_invalidates_the_cache(tmp_path, parsers, media_cfg, monkeypatch):
    """Without a params fingerprint a languages: change in config.yaml would
    stay without effect forever."""
    parsers.ocr = OcrConfig(enabled=True, languages=["eng"], min_chars=5)
    fake = FakeOcr()
    monkeypatch.setattr(parser_registry, "get_ocr_engine", lambda cfg: fake)

    f = tmp_path / "manual.docx"
    _make_docx(f, ["Step 1."], images=[_png_bytes()])
    extract_document(str(f), "docx", parsers, media_cfg)
    assert fake.calls == 1

    parsers.ocr = OcrConfig(enabled=True, languages=["eng", "deu"], min_chars=5)
    parsed = extract_document(str(f), "docx", parsers, media_cfg)

    assert fake.calls == 2
    assert parsed.media_stats.ocred == 1
    assert parsed.media_stats.ocr_cache_hits == 0


def test_nothing_is_cached_while_the_ocr_engine_is_unavailable(
    tmp_path,
    parsers,
    media_cfg,
    monkeypatch,
):
    """Caching "" here would mark the image permanently text-free — installing
    Tesseract afterwards would never fix it."""
    parsers.ocr = OcrConfig(enabled=True, min_chars=5)
    monkeypatch.setattr(parser_registry, "get_ocr_engine", lambda cfg: FakeOcr(is_available=False))

    f = tmp_path / "manual.docx"
    _make_docx(f, ["Step 1."], images=[_png_bytes()])
    extract_document(str(f), "docx", parsers, media_cfg)
    assert _ocr_sidecars(media_cfg) == []

    fake = FakeOcr()
    monkeypatch.setattr(parser_registry, "get_ocr_engine", lambda cfg: fake)
    parsed = extract_document(str(f), "docx", parsers, media_cfg)

    assert fake.calls == 1
    assert f"[image: image1.png — {fake.text}]" in parsed.text


def test_a_failing_cache_write_costs_the_cache_not_the_image(
    tmp_path,
    parsers,
    media_cfg,
    monkeypatch,
):
    parsers.ocr = OcrConfig(enabled=True, min_chars=5)
    fake = FakeOcr()
    monkeypatch.setattr(parser_registry, "get_ocr_engine", lambda cfg: fake)

    def _boom(*_a, **_kw):
        raise OSError("disk full")

    monkeypatch.setattr(parser_registry.MediaStore, "put_ocr", _boom)
    f = tmp_path / "manual.docx"
    _make_docx(f, ["Step 1."], images=[_png_bytes()])

    parsed = extract_document(str(f), "docx", parsers, media_cfg)

    assert len(parsed.media) == 1
    assert f"[image: image1.png — {fake.text}]" in parsed.text


# --- LibreOffice environment -------------------------------------------------


def test_libreoffice_does_not_inherit_the_venv_python_env(tmp_path, monkeypatch):
    """PYTHONHOME/PYTHONPATH from the agent's venv make soffice resolve its
    bundled Python against the wrong prefix ("Could not find platform
    independent libraries"). Everything else in the environment it needs."""
    captured: dict = {}

    class _Proc:
        returncode = 1
        stdout = b""
        stderr = b""

    def _fake_run(cmd, **kw):
        captured.update(kw)
        return _Proc()

    monkeypatch.setattr(parser_registry.libreoffice, "run_tree", _fake_run)
    monkeypatch.setattr(parser_registry, "_LO_PROFILE_DIR", None)
    monkeypatch.setenv("PYTHONHOME", "/opt/agent/.venv")
    monkeypatch.setenv("PYTHONPATH", "/opt/agent/.venv/lib/python3.12/site-packages")
    monkeypatch.setenv("FSAGENT_MARKER", "dropped")

    cfg = ParsersConfig(
        extensions={"doc": ParserExtensionConfig(enabled=True, method="libreoffice")},
        libreoffice_path=_fake_soffice_path(tmp_path),
    )
    f = tmp_path / "legacy.doc"
    _legacy_file(f)

    with pytest.raises(ParseError):
        parser_registry.parse_legacy_office(f, cfg.extensions["doc"], cfg)

    env = captured["env"]
    assert "PYTHONHOME" not in env
    assert "PYTHONPATH" not in env
    assert "FSAGENT_MARKER" not in env  # an allowlist, not a copy of the environment
    assert "PATH" in env  # but not a bare env={}
    assert os.environ["PYTHONHOME"] == "/opt/agent/.venv"  # our own env intact


# --- Relevance-based selection instead of first-come-first-served ------------
# The cap used to keep the first N images in document order, so a 200-page
# manual kept its title page and lost every screenshot after page four. Every
# candidate is collected first; only then does the cap decide.


class WidthOcr:
    """Scripted OCR engine that answers by decoded image width.

    Lets a test decide which images carry text without depending on how a
    container re-encodes them: openpyxl and PyMuPDF both rewrite the bytes they
    are handed, so keying on the fixture blob itself would not survive.
    """

    def __init__(self, text_by_width: dict[int, str]):
        self.text_by_width = text_by_width
        self.calls = 0

    def available(self) -> bool:
        return True

    def image_to_text(self, image) -> str:
        self.calls += 1
        return self.text_by_width.get(int(image.width), "")

    def image_bytes_to_text(self, data: bytes) -> str:
        from PIL import Image

        self.calls += 1
        with Image.open(io.BytesIO(data)) as im:
            return self.text_by_width.get(int(im.width), "")


def _marker_names(text: str) -> list[str]:
    """Image names in the order their markers appear in full_text."""
    return [m.group("name") for m in _MARKER_RE.finditer(text)]


def _make_pdf_with_images(path: Path, per_page: list[list[bytes]], with_text: bool = True):
    """A PDF carrying the given images per page (page 1 first)."""
    import fitz

    doc = fitz.open()
    for i, blobs in enumerate(per_page):
        page = doc.new_page()
        if with_text:
            page.insert_text((72, 72), f"Page {i + 1} about billing")
        for j, blob in enumerate(blobs):
            top = 100 + j * 60
            page.insert_image(fitz.Rect(50, top, 250, top + 50), stream=blob)
    doc.save(str(path))
    doc.close()


def _make_vector_only_pdf(path: Path, pages: int = 1):
    """Pages with no text layer and no image XObjects — vector drawing only.

    The shape a CCITT/JBIG2 page scan presents as from PyMuPDF's side: nothing
    for get_text(), nothing for get_images(), yet a page full of content.
    """
    import fitz

    doc = fitz.open()
    for _ in range(pages):
        page = doc.new_page()
        for i in range(200):
            x = 40 + (i * 37) % 500
            y = 40 + (i * 53) % 700
            page.draw_line(fitz.Point(x, y), fitz.Point(x + 40, y + 25), width=1.5)
    doc.save(str(path))
    doc.close()


def test_cap_for_uses_the_pdf_override_only_for_pdfs():
    cfg = MediaConfig(max_per_doc=20, max_per_doc_pdf=40)
    assert cfg.cap_for("pdf") == 40
    assert cfg.cap_for(".PDF") == 40
    assert cfg.cap_for("docx") == 20
    # 0 means "no override", not "no images in PDFs".
    assert MediaConfig(max_per_doc=20, max_per_doc_pdf=0).cap_for("pdf") == 20


def test_an_image_with_ocr_text_outranks_a_bigger_one_without(
    tmp_path,
    parsers,
    media_cfg,
    monkeypatch,
):
    """A screenshot carrying text instructs the reader; a decorative rule twice
    its size does not."""
    parsers.ocr = OcrConfig(enabled=True, min_chars=5)
    engine = WidthOcr({130: "SCREENSHOT: Save button in the billing menu"})
    monkeypatch.setattr(parser_registry, "get_ocr_engine", lambda cfg: engine)
    media_cfg.max_per_doc = 1

    f = tmp_path / "manual.docx"
    _make_docx(
        f,
        ["Text."],
        images=[
            _png_bytes(256, 256),  # biggest, no text
            _png_bytes(130, 130),  # smallest, text
            _png_bytes(200, 200),
        ],
    )  # middle, no text

    parsed = extract_document(str(f), "docx", parsers, media_cfg)

    assert [m["file_name"] for m in parsed.media] == ["image2.png"]
    assert _marker_names(parsed.text) == ["image2.png"]


def test_without_ocr_text_the_larger_image_wins(tmp_path, parsers, media_cfg):
    media_cfg.max_per_doc = 2
    f = tmp_path / "manual.docx"
    _make_docx(
        f, ["Text."], images=[_png_bytes(128, 128), _png_bytes(256, 256), _png_bytes(200, 200)]
    )

    parsed = extract_document(str(f), "docx", parsers, media_cfg)

    assert [m["file_name"] for m in parsed.media] == ["image2.png", "image3.png"]


def test_markers_stay_in_document_order_although_selection_is_ranked(
    tmp_path,
    parsers,
    media_cfg,
    monkeypatch,
):
    """The reader follows the document, not the ranking: the winner of the
    ranking still appears where its image sits."""
    parsers.ocr = OcrConfig(enabled=True, min_chars=5)
    engine = WidthOcr({130: "SCREENSHOT: the field mapping screen"})
    monkeypatch.setattr(parser_registry, "get_ocr_engine", lambda cfg: engine)
    media_cfg.max_per_doc = 2

    f = tmp_path / "manual.docx"
    _make_docx(
        f,
        ["Text."],
        images=[
            _png_bytes(256, 256),  # rank 2 (area)
            _png_bytes(100, 100),  # rank 3, dropped
            _png_bytes(130, 130),
        ],
    )  # rank 1 (OCR)

    parsed = extract_document(str(f), "docx", parsers, media_cfg)

    assert _marker_names(parsed.text) == ["image1.png", "image3.png"]
    # position mirrors the document, so media_refs read in the same order.
    assert [(m["file_name"], m["position"]) for m in parsed.media] == [
        ("image1.png", 0),
        ("image3.png", 1),
    ]


@pytest.mark.agpl
@pytest.mark.usefixtures("require_fitz")
def test_selection_spreads_over_the_pages_of_a_pdf(tmp_path, parsers, media_cfg):
    """Four big images on page 1 must not claim the whole budget of a document
    that also has something to show on pages 2 and 3."""
    media_cfg.max_per_doc_pdf = 3
    f = tmp_path / "dikke-manual.pdf"
    _make_pdf_with_images(
        f,
        [
            [_png_bytes(300, 300) for _ in range(4)],  # page 1: biggest by area
            [_png_bytes(128, 128)],  # page 2
            [_png_bytes(128, 128)],  # page 3
        ],
    )

    parsed = extract_document(str(f), "pdf", parsers, media_cfg)

    assert [m["file_name"] for m in parsed.media] == [
        "page1-image1.png",
        "page2-image1.png",
        "page3-image1.png",
    ]
    assert parsed.media_stats.dropped == {"max_per_doc": 3}


@pytest.mark.agpl
@pytest.mark.usefixtures("require_fitz")
def test_the_per_page_quota_is_relaxed_rather_than_leaving_the_cap_unfilled(
    tmp_path,
    parsers,
    media_cfg,
):
    """ceil(4 / 2 pages) = 2 per page, and page 2 holds only one image — the
    slot that leaves over goes back to page 1 instead of going unused."""
    media_cfg.max_per_doc_pdf = 4
    f = tmp_path / "concentrated.pdf"
    _make_pdf_with_images(
        f,
        [
            [_png_bytes(300, 300) for _ in range(5)],  # page 1
            [_png_bytes(128, 128)],  # page 2
        ],
    )

    parsed = extract_document(str(f), "pdf", parsers, media_cfg)

    names = [m["file_name"] for m in parsed.media]
    assert len(names) == 4
    assert sum(n.startswith("page1-") for n in names) == 3
    assert names[-1] == "page2-image1.png"
    assert parsed.media_stats.dropped == {"max_per_doc": 2}


@pytest.mark.agpl
@pytest.mark.usefixtures("require_fitz")
def test_the_pdf_cap_is_separate_from_the_default_cap(tmp_path, parsers, media_cfg):
    """A PDF manual earns more room than a spreadsheet."""
    media_cfg.max_per_doc = 1
    media_cfg.max_per_doc_pdf = 3

    pdf = tmp_path / "manual.pdf"
    _make_pdf_with_images(pdf, [[_png_bytes()] for _ in range(4)])
    docx_file = tmp_path / "manual.docx"
    _make_docx(docx_file, ["Text."], images=[_png_bytes() for _ in range(4)])

    assert len(extract_document(str(pdf), "pdf", parsers, media_cfg).media) == 3
    assert len(extract_document(str(docx_file), "docx", parsers, media_cfg).media) == 1


def test_candidates_that_lose_the_cap_still_reach_the_store(
    tmp_path,
    parsers,
    media_cfg,
):
    """Deliberate trade-off: the digest is the store's own to compute and the
    OCR text is cached next to it, so a losing candidate is written and left
    for tools/prune-media.py rather than held in worker memory until the cap
    has spoken."""
    media_cfg.max_per_doc = 1
    f = tmp_path / "many-images.docx"
    _make_docx(f, ["Text."], images=[_png_bytes() for _ in range(3)])

    parsed = extract_document(str(f), "docx", parsers, media_cfg)

    assert len(parsed.media) == 1
    assert len([p for p in _stored_files(media_cfg) if p.suffix == ".png"]) == 3


def test_the_same_document_always_produces_the_same_marker_sequence(
    tmp_path,
    parsers,
    media_cfg,
):
    """Determinism is not cosmetic here: a re-parse whose markers came out in a
    different order would read as a content change downstream and cost the index
    its vector reuse — every chunk of an unchanged document re-embedded. The
    fixture is engineered for ties (equal area, no OCR text, more images than
    the cap) so ONLY the tie-breaker decides, and the tie-breaker is document
    order."""
    from dataclasses import replace

    media_cfg.max_per_doc = 3
    docx_file = tmp_path / "manual.docx"
    _make_docx(docx_file, ["Text."], images=[_png_bytes() for _ in range(6)])

    docx_runs = []
    for i in range(3):
        # A fresh store per run: the outcome may not depend on what an earlier
        # run happened to cache.
        cfg = replace(media_cfg, dir=str(tmp_path / f"store{i}"))
        docx_runs.append(extract_document(str(docx_file), "docx", parsers, cfg).text)

    assert docx_runs[0] == docx_runs[1] == docx_runs[2]
    # Pin the tie-breaker itself, not just self-consistency: equal candidates
    # resolve to document order, never to set or hash order.
    assert _marker_names(docx_runs[0]) == ["image1.png", "image2.png", "image3.png"]


@pytest.mark.agpl
@pytest.mark.usefixtures("require_fitz")
def test_the_same_pdf_always_produces_the_same_marker_sequence(
    tmp_path,
    parsers,
    media_cfg,
):
    """Same determinism guarantee for PDFs, where ties between equally sized
    images on different pages are resolved by the per-page spread."""
    from dataclasses import replace

    media_cfg.max_per_doc_pdf = 3
    pdf_file = tmp_path / "manual.pdf"
    _make_pdf_with_images(pdf_file, [[_png_bytes(), _png_bytes()] for _ in range(3)])

    pdf_runs = []
    for i in range(3):
        cfg = replace(media_cfg, dir=str(tmp_path / f"store{i}"))
        pdf_runs.append(extract_document(str(pdf_file), "pdf", parsers, cfg).text)

    assert pdf_runs[0] == pdf_runs[1] == pdf_runs[2]


# --- Pages with neither a text layer nor an extractable image -----------------
# CCITT/JBIG2 page scans that page.get_images() never surfaces would otherwise
# produce no text and no images at all, and be invisible in the index.


@pytest.mark.agpl
@pytest.mark.usefixtures("require_fitz")
def test_a_page_without_text_or_images_is_harvested_as_a_render(
    tmp_path,
    parsers,
    media_cfg,
):
    """Default filters, no loosening: a real page render clears min_bytes and
    the ink threshold on its own."""
    f = tmp_path / "scan.pdf"
    _make_vector_only_pdf(f)

    parsed = extract_document(str(f), "pdf", parsers, media_cfg)

    assert [m["file_name"] for m in parsed.media] == ["page1-scan.png"]
    assert "[image: page1-scan.png]" in parsed.text
    assert len(_stored_files(media_cfg)) == 1


@pytest.mark.agpl
@pytest.mark.usefixtures("require_fitz")
def test_the_page_render_is_ocred_once_and_reused_as_the_page_text(
    tmp_path,
    parsers,
    media_cfg,
    monkeypatch,
):
    """The point of the page-render fallback: the file becomes visible in the
    index. Its text comes
    from OCR of the very render that was harvested, not from a second pass."""
    parsers.ocr = OcrConfig(enabled=True, min_chars=5)
    fake = FakeOcr(text="SCANNED PAGE: access request form")
    monkeypatch.setattr(parser_registry, "get_ocr_engine", lambda cfg: fake)
    f = tmp_path / "scan.pdf"
    _make_vector_only_pdf(f)

    parsed = extract_document(str(f), "pdf", parsers, media_cfg)

    assert "[page 1 (OCR)]" in parsed.text
    assert f"[image: page1-scan.png — {fake.text}]" in parsed.text
    assert fake.calls == 1, "the page must not be rendered and OCR'd twice"


@pytest.mark.agpl
@pytest.mark.usefixtures("require_fitz")
def test_no_page_render_when_the_page_has_a_text_layer(tmp_path, parsers, media_cfg):
    f = tmp_path / "plain.pdf"
    _make_pdf_with_images(f, [[]], with_text=True)  # text, no images

    parsed = extract_document(str(f), "pdf", parsers, media_cfg)

    assert parsed.media == []
    assert "[image:" not in parsed.text


@pytest.mark.agpl
@pytest.mark.usefixtures("require_fitz")
def test_no_page_render_when_the_page_has_an_extractable_image(
    tmp_path,
    parsers,
    media_cfg,
):
    """Rendering a page that already yielded its image would index the same
    content twice."""
    f = tmp_path / "image-only.pdf"
    _make_pdf_with_images(f, [[_png_bytes()]], with_text=False)

    parsed = extract_document(str(f), "pdf", parsers, media_cfg)

    assert [m["file_name"] for m in parsed.media] == ["page1-image1.png"]
    assert "-scan.png" not in parsed.text


@pytest.mark.agpl
@pytest.mark.usefixtures("require_fitz")
def test_a_blank_page_does_not_become_an_image(tmp_path, parsers, media_cfg):
    """A blank page renders to a near-uniform PNG of a few hundred bytes and
    falls through min_bytes on its own — no special case needed."""
    import fitz

    f = tmp_path / "blank-page.pdf"
    doc = fitz.open()
    doc.new_page()
    doc.new_page().insert_text((72, 72), "Introduction")
    doc.save(str(f))
    doc.close()

    parsed = extract_document(str(f), "pdf", parsers, media_cfg)

    assert parsed.media == []
    assert "[image:" not in parsed.text


@pytest.mark.agpl
@pytest.mark.usefixtures("require_fitz")
def test_a_nearly_empty_page_does_not_become_an_image(tmp_path, parsers, media_cfg):
    """A page carrying nothing but a page number is empty for a reader's
    purposes; min_bytes cannot see that (its render is ~16 kB either way), so
    the ink threshold has to."""
    import fitz

    f = tmp_path / "nearly-empty.pdf"
    doc = fitz.open()
    doc.new_page().insert_text((280, 800), "- 12 -", fontsize=10)
    doc.new_page().insert_text((72, 72), "Introduction")
    doc.save(str(f))
    doc.close()

    parsed = extract_document(str(f), "pdf", parsers, media_cfg)

    assert parsed.media == []
    assert "[image:" not in parsed.text


@pytest.mark.agpl
@pytest.mark.usefixtures("require_fitz")
def test_the_page_render_fallback_can_be_switched_off(tmp_path, parsers, media_cfg):
    media_cfg.page_render_fallback = False
    f = tmp_path / "scan.pdf"
    _make_vector_only_pdf(f)

    with pytest.raises(EmptyContentError):
        extract_document(str(f), "pdf", parsers, media_cfg)


@pytest.mark.agpl
@pytest.mark.usefixtures("require_fitz")
def test_page_renders_obey_the_cap(tmp_path, parsers, media_cfg):
    media_cfg.max_per_doc_pdf = 2
    f = tmp_path / "scan.pdf"
    _make_vector_only_pdf(f, pages=5)

    parsed = extract_document(str(f), "pdf", parsers, media_cfg)

    assert [m["file_name"] for m in parsed.media] == ["page1-scan.png", "page2-scan.png"]


# --- Legacy .doc/.xls harvest their images too -------------------------------
# The conversion already produces an OOXML file carrying the images.


def _fake_soffice(images: list[bytes]):
    """A soffice stand-in that writes the OOXML file LibreOffice would."""

    class _Proc:
        returncode = 0
        stdout = b""
        stderr = b""

    def _run(cmd, **_kw):
        outdir = Path(cmd[cmd.index("--outdir") + 1])
        target = cmd[cmd.index("--convert-to") + 1]
        out = outdir / (Path(cmd[-1]).stem + "." + target)
        if target == "docx":
            _make_docx(out, ["Old note about the gateway."], images=images)
        else:
            _make_xlsx_with_image(out, images[0])
        return _Proc()

    return _run


def test_legacy_doc_harvests_its_images(tmp_path, media_cfg, monkeypatch):
    monkeypatch.setattr(parser_registry.libreoffice, "run_tree", _fake_soffice([_png_bytes()]))
    monkeypatch.setattr(parser_registry, "_LO_PROFILE_DIR", None)
    cfg = ParsersConfig(
        extensions={"doc": ParserExtensionConfig(enabled=True, method="libreoffice")},
        libreoffice_path=_fake_soffice_path(tmp_path),
    )
    f = tmp_path / "legacy.doc"
    _legacy_file(f)

    parsed = extract_document(str(f), "doc", cfg, media_cfg)

    assert "Old note about the gateway." in parsed.text
    assert _marker_names(parsed.text) == ["image1.png"]
    assert len(parsed.media) == 1
    assert parsed.media_stats.harvested == 1
    assert len(_stored_files(media_cfg)) == 1


def test_legacy_xls_harvests_its_images(tmp_path, media_cfg, monkeypatch):
    monkeypatch.setattr(parser_registry.libreoffice, "run_tree", _fake_soffice([_png_bytes()]))
    monkeypatch.setattr(parser_registry, "_LO_PROFILE_DIR", None)
    cfg = ParsersConfig(
        extensions={"xls": ParserExtensionConfig(enabled=True, method="libreoffice")},
        libreoffice_path=_fake_soffice_path(tmp_path),
    )
    f = tmp_path / "legacy.xls"
    _legacy_file(f)

    parsed = extract_document(str(f), "xls", cfg, media_cfg)

    assert _marker_names(parsed.text) == ["image1.png"]
    assert len(parsed.media) == 1


def test_legacy_office_without_media_config_still_has_no_markers(
    tmp_path,
    monkeypatch,
):
    """extract_text keeps its pre-harvest output shape for .doc as well."""
    monkeypatch.setattr(parser_registry.libreoffice, "run_tree", _fake_soffice([_png_bytes()]))
    monkeypatch.setattr(parser_registry, "_LO_PROFILE_DIR", None)
    cfg = ParsersConfig(
        extensions={"doc": ParserExtensionConfig(enabled=True, method="libreoffice")},
        libreoffice_path=_fake_soffice_path(tmp_path),
    )
    f = tmp_path / "legacy.doc"
    _legacy_file(f)

    assert "[image:" not in extract_text(str(f), "doc", cfg)
