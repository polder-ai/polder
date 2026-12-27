"""Headings and table columns in the text of PDF, Word, Excel, and HTML files (#297)."""

from __future__ import annotations

from pathlib import Path

import pytest

from polder_agent_filesystem.config import ParserExtensionConfig, ParsersConfig
from polder_agent_filesystem.processor.parser_registry import extract_text


@pytest.fixture
def parsers() -> ParsersConfig:
    return ParsersConfig(
        extensions={
            "pdf": ParserExtensionConfig(enabled=True, max_pages=10),
            "docx": ParserExtensionConfig(enabled=True),
            "xlsx": ParserExtensionConfig(enabled=True, max_rows_per_sheet=100),
            "html": ParserExtensionConfig(enabled=True),
        }
    )


# --- PDF bookmarks ------------------------------------------------------------------------------


def _bookmarked(path: Path, pages: list[list[str]], bookmarks: list[tuple[int, int, str]]) -> str:
    """A PDF with lines of text per page, and bookmarks as (0-based page, level, title)."""
    from reportlab.pdfgen import canvas

    c = canvas.Canvas(str(path))
    for number, lines in enumerate(pages):
        for n, line in enumerate(lines):
            c.drawString(72, 750 - 20 * n, line)
        for index, (page, level, title) in enumerate(bookmarks):
            if page == number:
                c.bookmarkPage(f"b{index}")
                c.addOutlineEntry(title, f"b{index}", level)
        c.showPage()
    c.save()
    return str(path)


def test_a_line_that_is_a_bookmark_title_becomes_a_heading(tmp_path, parsers):
    path = _bookmarked(
        tmp_path / "a.pdf",
        [["Chapter 1  Prices", "Some text.", "Grains", "More text."], ["OILS", "Last text."]],
        [(0, 0, "Chapter 1 Prices"), (0, 1, "Grains"), (1, 1, "Oils")],
    )

    assert extract_text(path, "pdf", parsers) == (
        "[page 1]\n# Chapter 1  Prices\nSome text.\n## Grains\nMore text.\n\n"
        "[page 2]\n## OILS\nLast text."
    )


def test_a_title_that_is_no_line_of_its_page_follows_the_page_marker(tmp_path, parsers):
    path = _bookmarked(
        tmp_path / "a.pdf",
        [["The Grains of this year.", "Text."], []],
        [(0, 0, "Grains"), (1, 0, "Appendix")],
    )

    assert extract_text(path, "pdf", parsers) == (
        "[page 1]\n# Grains\nThe Grains of this year.\nText.\n\n[page 2]\n# Appendix"
    )


def test_a_pdf_without_bookmarks_gets_no_headings(tmp_path, parsers):
    path = _bookmarked(tmp_path / "a.pdf", [["PRICES", "Text."]], [])

    assert extract_text(path, "pdf", parsers) == "[page 1]\nPRICES\nText."


def test_a_damaged_outline_does_not_cost_the_text(tmp_path, parsers, monkeypatch):
    import pypdf

    def broken(_self):
        raise ValueError("bad outline")

    monkeypatch.setattr(pypdf.PdfReader, "outline", property(broken))
    path = _bookmarked(tmp_path / "a.pdf", [["Prices", "Text."]], [(0, 0, "Prices")])

    assert extract_text(path, "pdf", parsers) == "[page 1]\nPrices\nText."


# --- Excel --------------------------------------------------------------------------------------


def _workbook(path: Path, rows: list[list]) -> str:
    from openpyxl import Workbook

    wb = Workbook()
    wb.active.title = "S"
    for row in rows:
        wb.active.append(row)
    wb.save(str(path))
    return str(path)


def test_an_empty_cell_keeps_its_place_and_an_unused_column_has_none(tmp_path, parsers):
    path = _workbook(
        tmp_path / "a.xlsx",
        [
            ["Item", None, "Code", "Price"],
            ["Example grain A", None, None, 14],
            [None, None, None, None],
            ["Example grain B", None, "100002", " "],
        ],
    )

    assert extract_text(path, "xlsx", parsers) == (
        "[sheet: S]\nItem | Code | Price\nExample grain A |  | 14\nExample grain B | 100002 |"
    )


def test_a_mostly_empty_sheet_is_written_without_its_empty_cells(tmp_path, parsers):
    path = _workbook(tmp_path / "a.xlsx", [[None] * n + [f"note {n}"] for n in range(8)])

    assert extract_text(path, "xlsx", parsers) == "[sheet: S]\n" + "\n".join(
        f"note {n}" for n in range(8)
    )


# --- HTML ---------------------------------------------------------------------------------------


def _html(tmp_path: Path, body: str, parsers: ParsersConfig) -> str:
    f = tmp_path / "a.html"
    f.write_text(f"<html><body>{body}</body></html>", encoding="utf-8")
    return extract_text(str(f), "html", parsers)


def test_an_html_heading_starts_a_block_and_a_table_is_one_block_of_rows(tmp_path, parsers):
    parsers.extensions["html"].block_max_chars = 30  # a table is not cut at this size
    text = _html(
        tmp_path,
        "<h1>Prices</h1><p>Valid now.</p><h2>Grains</h2>"
        "<table><caption>Per kg</caption><tr><th>Item</th><th>Code</th><th>Price</th></tr>"
        "<tr><td><p>Example grain A</p></td><td></td><td>14.00</td></tr>"
        "<tr><td> </td><td></td><td></td></tr>"
        "<tr><td>Example grain B</td><td>100002</td><td>15.25</td></tr></table><p>End.</p>",
        parsers,
    )

    assert text == (
        "[h1] Prices\nValid now.\n\n[h2] Grains\nPer kg\n\n"
        "Item | Code | Price\nExample grain A |  | 14.00\nExample grain B | 100002 | 15.25\n\nEnd."
    )


def test_an_html_cell_that_spans_is_repeated_so_columns_stay_in_place(tmp_path, parsers):
    text = _html(
        tmp_path,
        "<table><tr><th>Group</th><th>Item</th><th colspan=2>Price</th></tr>"
        "<tr><td rowspan=2>Grains</td><td>A</td><td>1</td><td>2</td></tr>"
        "<tr><td>B</td><td>3</td><td>4</td></tr>"
        "<tr><td>Oils</td><td>C</td><td>5</td><td>6</td></tr></table>",
        parsers,
    )

    assert text == (
        "Group | Item | Price | Price\nGrains | A | 1 | 2\nGrains | B | 3 | 4\nOils | C | 5 | 6"
    )


def test_a_table_that_lays_out_the_page_is_read_as_its_content(tmp_path, parsers):
    text = _html(
        tmp_path,
        "<table><tr><td><!-- hidden --><b>Loose</b> text<h2>Title</h2><p>Body.</p>"
        "<table><tr><td>a</td><td>b</td></tr></table></td></tr></table>",
        parsers,
    )

    assert text == "Loose text\n\n[h2] Title\nBody.\n\na | b"


def test_a_huge_colspan_does_not_blow_up_a_row(tmp_path, parsers):
    text = _html(tmp_path, "<table><tr><td colspan=999999999>x</td></tr></table>", parsers)

    assert text.count("x") == 200


# --- Word ---------------------------------------------------------------------------------------


def test_word_headings_are_heading_lines_and_a_calculation_still_reads_them(tmp_path, parsers):
    import docx

    from polder_agent_filesystem.projects.calculation.rows import USED, RowMatcher

    d = docx.Document()
    d.add_heading("Prices", level=1)
    d.add_heading("All prices in EUR per kg", level=2)
    table = d.add_table(rows=2, cols=2)
    for r, row in enumerate([["Item", "Price"], ["Example grain A", "14.00"]]):
        for c, value in enumerate(row):
            table.cell(r, c).text = value
    f = tmp_path / "a.docx"
    d.save(str(f))

    text = extract_text(str(f), "docx", parsers)

    assert text == (
        "# Prices\n\n## All prices in EUR per kg\n\nItem | Price\nExample grain A | 14.00"
    )
    found = RowMatcher("Example grain A", "price", max_matches=5).extract_text(text)
    assert (found.status, str(found.value), found.currency, found.unit) == (
        USED,
        "14.00",
        "EUR",
        "kg",
    )
