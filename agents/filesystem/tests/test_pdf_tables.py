"""Tables in PDFs: the right figure in the right column, or no table at all (#297, #352).

The price lists are drawn in the test with reportlab. Most tests check two things: the text the
parser writes, and what a project calculation (``RowMatcher``) reads from it.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import pytest

from polder_agent_filesystem.config import ParserExtensionConfig, ParsersConfig
from polder_agent_filesystem.processor import pdf_tables
from polder_agent_filesystem.processor.parser_registry import extract_text
from polder_agent_filesystem.projects.calculation.rows import USED, RowMatcher

HEADER = ["Item", "Code", "Price (EUR)", "Total (EUR)"]
ROWS = [
    ["Example grain A", "100001", "14.00", "350.00"],
    ["Example grain B", "100002", "15.25", "381.25"],
    ["Example grain C", "100003", "9.80", "1,245.00"],
    ["Example grain D", "100004", "21.40", "535.00"],
]
#: Left edges of the columns of a table without ruling lines.
LEFT = (72, 220, 300, 420)


@pytest.fixture
def parsers() -> ParsersConfig:
    return ParsersConfig(extensions={"pdf": ParserExtensionConfig(enabled=True, max_pages=10)})


def _lines(rows: Sequence[Sequence[str]]) -> str:
    return "\n".join(" | ".join(row) for row in rows)


def _draw(
    path: Path,
    rows: Sequence[Sequence[str | tuple[float, str]]],
    *,
    above: Sequence[tuple[float, float, str]] = (),
    by_column: bool = False,
    pitch: float = 18,
) -> str:
    """A page with ``rows`` at the LEFT edges (or at a cell's own x) and no ruling lines."""
    from reportlab.pdfgen import canvas

    c = canvas.Canvas(str(path))
    c.setFont("Helvetica", 10)
    for x, y, text in above:
        c.drawString(x, y, text)
    cells = [
        (column, 700 - n * pitch, cell)
        for n, row in enumerate(rows)
        for column, cell in enumerate(row)
    ]
    for column, y, cell in sorted(cells, key=lambda c: c[0]) if by_column else cells:
        x, text = cell if isinstance(cell, tuple) else (LEFT[column], cell)
        c.drawString(x, y, text)
    c.save()
    return str(path)


def _ruled(path: Path, rows: Sequence[Sequence[str]], *style: tuple) -> str:
    """A page with a table drawn with ruling lines, between two paragraphs."""
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Table, TableStyle

    normal = getSampleStyleSheet()["Normal"]
    grid = ("GRID", (0, 0), (-1, -1), 0.5, "black")
    right = ("ALIGN", (2, 0), (-1, -1), "RIGHT")
    SimpleDocTemplate(str(path)).build(
        [
            Paragraph("Price list of Example Company", normal),
            Table(rows, style=TableStyle([grid, right, *style])),
            Paragraph("Prices exclude VAT.", normal),
        ]
    )
    return str(path)


def _price(text: str, item: str, measure: str = "price") -> str | None:
    """The figure a calculation reads for ``item``, None when it leaves the document out."""
    found = RowMatcher(item, measure, max_matches=5).extract_text(text)
    return str(found.value) if found.status == USED else None


# --- tables that are read -----------------------------------------------------------------------


def test_a_ruled_price_list_gives_the_exact_figures(tmp_path, parsers):
    text = extract_text(_ruled(tmp_path / "a.pdf", [HEADER, *ROWS]), "pdf", parsers)

    assert text == (
        "[page 1]\nPrice list of Example Company\n\n"
        f"{_lines([HEADER, *ROWS])}\n\nPrices exclude VAT."
    )
    assert [_price(text, row[0]) for row in ROWS] == ["14.00", "15.25", "9.80", "21.40"]
    assert _price(text, "Example grain C", "total") == "1245.00"


@pytest.mark.parametrize("by_column", [False, True], ids=["row by row", "column by column"])
def test_a_price_list_without_lines_gives_the_exact_figures(tmp_path, parsers, by_column):
    """Some programs draw a table one column at a time; pypdf then gives one cell per line."""
    rows = [HEADER, *ROWS, ["Example grain E", "100005", "7.10", "71.00"]]
    text = extract_text(_draw(tmp_path / "a.pdf", rows, by_column=by_column), "pdf", parsers)

    assert text == f"[page 1]\n{_lines(rows)}"
    assert [_price(text, row[0]) for row in rows[1:]] == ["14.00", "15.25", "9.80", "21.40", "7.10"]


def test_before_the_change_the_row_was_ambiguous():
    """What pypdf gives for the same page: no figure can be taken from it."""
    flat = "\n".join(" ".join(row) for row in [HEADER, *ROWS])

    assert pdf_tables.has_number_rows(flat)
    assert _price(flat, "Example grain A") is None


def test_a_header_on_two_lines_is_one_row(tmp_path, parsers):
    rows = [["Item", "Code", "Price", "Total"], [(300, "per kg"), (420, "(EUR)")], *ROWS]
    text = extract_text(_draw(tmp_path / "a.pdf", rows, pitch=14), "pdf", parsers)

    assert "Item | Code | Price per kg | Total (EUR)\nExample grain A | 100001" in text
    assert _price(text, "Example grain B", "price per kg") == "15.25"


def test_text_that_wraps_in_a_ruled_cell_stays_in_its_row(tmp_path, parsers):
    rows = [HEADER, ["Example\ngrain A", "100001", "14.00", "350.00"], *ROWS[1:]]
    text = extract_text(_ruled(tmp_path / "a.pdf", rows), "pdf", parsers)

    assert _lines([HEADER, *ROWS]) in text


def test_only_the_pages_with_number_rows_are_opened(tmp_path, monkeypatch):
    import pdfplumber

    opened: list[list[int]] = []
    original = pdfplumber.open

    def spy(path, pages=None, **kwargs):
        opened.append(list(pages))
        return original(path, pages=pages, **kwargs)

    monkeypatch.setattr(pdfplumber, "open", spy)
    path = Path(_draw(tmp_path / "a.pdf", [HEADER, *ROWS]))
    flat = "\n".join(" ".join(row) for row in [HEADER, *ROWS])

    result = pdf_tables.add_tables(path, {1: flat, 2: "Prose with one number, 12."})
    assert result == {1: _lines([HEADER, *ROWS]), 2: "Prose with one number, 12."}
    assert pdf_tables.add_tables(path, {1: "Only prose."}) == {1: "Only prose."}
    assert opened == [[1]]


# --- cells that are missing or merged -----------------------------------------------------------


@pytest.mark.parametrize("ruled", [True, False])
def test_a_missing_price_stays_empty_and_takes_no_neighbor(tmp_path, parsers, ruled):
    rows = [HEADER, *ROWS[:2], ["Example grain C", "100003", "", "1,245.00"], ROWS[3]]
    path = tmp_path / "a.pdf"
    text = extract_text(_ruled(path, rows) if ruled else _draw(path, rows), "pdf", parsers)

    assert "Example grain C | 100003 |  | 1,245.00" in text
    assert _price(text, "Example grain C") is None
    assert _price(text, "Example grain C", "total") == "1245.00"
    assert _price(text, "Example grain D") == "21.40"


@pytest.mark.parametrize("ruled", [True, False])
def test_two_numbers_in_one_cell_leave_that_row_out(tmp_path, parsers, ruled):
    crowded = ["Example grain B", "100002 15.25", "", "381.25"]
    rows = [HEADER, ROWS[0], crowded, *ROWS[2:]]
    path = tmp_path / "a.pdf"
    text = extract_text(_ruled(path, rows) if ruled else _draw(path, rows), "pdf", parsers)

    assert "\nExample grain B 100002 15.25 381.25\n" in text  # its plain line
    assert _price(text, "Example grain B") is None
    assert _price(text, "Example grain B", "total") is None
    assert _price(text, "Example grain A") == "14.00"
    assert _price(text, "Example grain D") == "21.40"


def test_two_numbers_in_every_cell_give_no_table(tmp_path, parsers):
    rows = [
        ["Item", "Code Price", "Total"],
        *([item, f"{code} {price}", total] for item, code, price, total in ROWS),
    ]
    text = extract_text(_ruled(tmp_path / "a.pdf", rows), "pdf", parsers)

    assert " | " not in text
    assert _price(text, "Example grain A") is None


def test_a_merged_cell_leaves_its_row_out(tmp_path, parsers):
    rows = [HEADER, ROWS[0], ["Example grain B", "100002", "15.25", ""], *ROWS[2:]]
    path = _ruled(tmp_path / "a.pdf", rows, ("SPAN", (2, 2), (3, 2)))
    text = extract_text(path, "pdf", parsers)

    assert "\nExample grain B 100002 15.25\n" in text
    assert _price(text, "Example grain B") is None
    assert _price(text, "Example grain C") == "9.80"


@pytest.mark.parametrize("ruled", [True, False])
def test_a_merged_header_gives_no_table(tmp_path, parsers, ruled):
    """ "Price" over "per kg" and "per ton": which columns it covers is not certain."""
    path = tmp_path / "a.pdf"
    if ruled:
        rows = [["Item", "Code", "Price", ""], ["", "", "per kg", "per ton"], *ROWS]
        spans = [("SPAN", (2, 0), (3, 0)), ("SPAN", (0, 0), (0, 1)), ("SPAN", (1, 0), (1, 1))]
        text = extract_text(_ruled(path, rows, *spans), "pdf", parsers)
    else:
        rows = [["Item", "Code", "per kg", "per ton"], *ROWS]
        text = extract_text(_draw(path, rows, above=[(360, 714, "Price")]), "pdf", parsers)

    assert " | " not in text
    assert _price(text, "Example grain A") is None


# --- columns that are not certain ---------------------------------------------------------------


def test_values_beside_their_header_give_no_table(tmp_path, parsers):
    """The code column is empty and a column without a header sits next to the price: counting
    cells would put the discount under "Price"."""
    rows = [
        ["Item", "Code", (300, "Price"), (420, "Total")],
        *([item, (330, price), (365, "5.00"), (420, total)] for item, _code, price, total in ROWS),
    ]
    text = extract_text(_draw(tmp_path / "a.pdf", rows), "pdf", parsers)

    assert " | " not in text
    assert _price(text, "Example grain A") is None


def test_a_text_that_runs_into_the_next_column_leaves_its_row_out(tmp_path, parsers):
    long = ["Example grain B with a very long description", (300, "15.25"), (420, "381.25")]
    text = extract_text(
        _draw(tmp_path / "a.pdf", [HEADER, ROWS[0], long, *ROWS[2:]]), "pdf", parsers
    )

    assert "\nExample grain B with a very long description 15.25 381.25\n" in text
    assert _price(text, "Example grain C") == "9.80"


@pytest.mark.parametrize(
    ("second_header", "is_row"),
    [([(270, "Cost price"), (380, "Sales price")], True), ([(240, "Cost price per kg")], False)],
    ids=["fits the columns", "does not fit"],
)
def test_a_second_table_does_not_get_the_first_header(tmp_path, parsers, second_header, is_row):
    """A header that fits is a header row again; one that does not ends the table above it."""
    second = [["Item", *second_header]]
    second += [[f"Example oil {c}", (300, "3.00"), (420, "8.00")] for c in "ABCD"]
    text = extract_text(_draw(tmp_path / "a.pdf", [HEADER, *ROWS, *second]), "pdf", parsers)

    assert _price(text, "Example grain A") == "14.00"
    assert _price(text, "Example oil A") is None
    assert ("Item |  | Cost price | Sales price\nExample oil A |  | 3.00 | 8.00" in text) is is_row
    assert ("Example oil A | " in text) is is_row


@pytest.mark.parametrize(
    "rows",
    [
        [["Item", "Code", "2025", "2026"], *ROWS],
        ROWS,
        [HEADER, *ROWS[:2]],
        [["Name", "Role", "Town", "Since"]]
        + [[f"Example {c}", "tester", "Example city", "May 1 2 3"] for c in "ABCD"],
    ],
    ids=["header with numbers", "no header", "two rows", "no number column"],
)
def test_no_table_without_a_text_header_three_rows_and_a_number_column(tmp_path, parsers, rows):
    assert " | " not in extract_text(_draw(tmp_path / "a.pdf", rows), "pdf", parsers)


def test_a_bar_in_the_text_gives_no_table(tmp_path, parsers):
    rows = [HEADER, ["Example | grain A", *ROWS[0][1:]], *ROWS[1:]]
    text = extract_text(_draw(tmp_path / "a.pdf", rows), "pdf", parsers)

    assert "Example | grain A 100001 14.00 350.00" in text
    assert "Example grain B 100002" in text


# --- the rest of the page -----------------------------------------------------------------------


def test_prose_in_two_columns_is_unchanged(tmp_path, parsers):
    from pypdf import PdfReader

    left = [f"In 20{n} the example mill ground {n * 7} tons" for n in range(10, 22)]
    right = [f"and {n} of its {n + 3} stones were replaced" for n in range(10, 22)]
    rows = [[(72, a), (320, b)] for a, b in zip(left, right, strict=True)]
    path = _draw(tmp_path / "a.pdf", [[(72, "The mill"), (320, "The stones")], *rows])
    plain = PdfReader(path).pages[0].extract_text().strip()

    assert pdf_tables.has_number_rows(plain)
    assert extract_text(path, "pdf", parsers) == f"[page 1]\n{plain}"


@pytest.mark.parametrize(
    "seen",
    [
        lambda flat: flat.replace("14.00", "14.80"),
        lambda flat: flat.replace("100001 14.00", "10000114.00"),
        lambda flat: flat.replace("Example grain D", "Example grain"),
    ],
    ids=["another digit", "numbers run together", "less text"],
)
def test_a_page_the_two_readers_see_differently_keeps_its_text(tmp_path, seen):
    path = Path(_draw(tmp_path / "a.pdf", [HEADER, *ROWS]))
    text = seen("\n".join(" ".join(row) for row in [HEADER, *ROWS]))

    assert pdf_tables.add_tables(path, {1: text}) == {1: text}


def test_out_of_time_or_unreadable_keeps_the_text(tmp_path, monkeypatch):
    import pdfplumber

    path = Path(_draw(tmp_path / "a.pdf", [HEADER, *ROWS]))
    pages = {1: "\n".join(" ".join(row) for row in [HEADER, *ROWS])}

    assert pdf_tables.add_tables(path, pages, stop=lambda: True) == pages

    def broken(*_args, **_kwargs):
        raise MemoryError

    monkeypatch.setattr(pdfplumber, "open", broken)
    assert pdf_tables.add_tables(path, pages) == pages
