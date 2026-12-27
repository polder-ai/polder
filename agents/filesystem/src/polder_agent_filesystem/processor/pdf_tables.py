"""Tables in PDF pages as rows with their columns (issues #297 and #352).

pypdf stays the reader of a PDF, but its text loses the columns: in ``Example grain A 100001
14.00 350.00`` nothing says which number is the price. For a page that looks like it holds a
table (:func:`has_number_rows`), :func:`add_tables` looks at the positions of the words with
pdfplumber (MIT) and writes the table as a block of its own, one ``a | b`` line per row with
empty cells kept.

**A wrong figure is worse than no table.** So a table is accepted only when nothing about it has
to be guessed:

- its columns come from ruling lines, or from a header and rows that all have the same number of
  cells, every header text over its own values, and x-ranges that do not touch;
- the header has no number, at least :data:`MIN_DATA_ROWS` rows fit, and one column is mostly
  numbers;
- a row *fits* when every cell lies in exactly one column and no cell holds two numbers. A row
  that does not fit (merged cells, ``100001 14.00`` in one cell, a text that runs into the next
  column) keeps its words as a plain line;
- without ruling lines, the numbers of a column share an edge or their middle; one that stands
  apart leaves its row out;
- a line without a figure that does not fit ends the table: it may be the header of another one;
- a second header line above the columns that cannot be placed (a "Price" over "per kg" and "per
  ton") refuses the table.

The table then replaces lines of pypdf's text only where both readers saw the same thing: a run
of whole lines with exactly the same characters and the same numbers, in the order of the table's
rows or of its columns. When that run could also be another table of the page, no table is written
there. All other text of the page stays as pypdf wrote it. When anything differs, the page keeps
pypdf's text.

The numbers below are properties of this method, not settings: a looser value would let a wrong
column through. The text is document content: it is never logged.
"""

from __future__ import annotations

import logging
import re
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path
from statistics import median
from typing import Any

logger = logging.getLogger("filesystem.parser")

#: Rows under the header that must fit before anything counts as a table.
MIN_DATA_ROWS = 3
#: Rows that have a value in every column; the columns' x-ranges come from these.
_MIN_FULL_ROWS = 2
#: A page is looked at when it has this many lines with two numbers or more ...
_MIN_NUMBER_LINES = 3
#: ... or this many lines that are one number (a table drawn column by column).
_MIN_LONE_NUMBERS = 6
#: Share of a column's filled cells that must be a number for a "mostly numeric" column.
_NUMERIC_SHARE = 0.75
#: Letters a number cell may hold next to its number: "EUR", "kg".
_MAX_NUMBER_LETTERS = 3

# Distances, as a share of the text height.
_WORD_GAP = 0.15  # more white than this between two characters starts a new word
_CELL_GAP = 0.8  # more white than this between two words starts a new cell
_RUN_ON = 0.35  # less white than this between two ruled cells: one text that runs over the rule
_OVERLAP = 0.25  # characters that cover each other by more than this are printed over each other
_SAME_LINE = 0.6  # words that share this much of their height are on one line
_ALIGNED = 0.2  # the numbers of a column share an edge or their middle within this
_CLOSE = 1.0  # a line this near above the header may belong to it
#: A distance between two lines of more than this many times the usual one ends a table.
_PITCH_BREAK = 2.5
#: Points a word may stick out of its ruled cell, and cells of one row may differ in height.
_RULE_SLACK = 1.5

#: Above these a page is a drawing or a data dump: too slow to analyze for what it can give.
_MAX_PAGE_CHARS = 30_000
_MAX_PAGE_SHAPES = 4_000
#: Horizontal times vertical ruling lines: the time pdfplumber needs grows faster than this
#: number, to minutes for a page of graph paper. A table of 400 rows and 20 columns fits.
_MAX_RULE_CROSSINGS = 10_000
#: How far apart the pieces of one ruling line may be; the defaults of pdfplumber's find_tables.
_RULE_TOLERANCE = 3

_NUMBER = re.compile(r"\d+(?:[.,'\u2019]\d+)*")
#: One written number: groups of three digits or none, then decimals. Not ``500.63668.43``, two
#: numbers without white between them.
_ONE_NUMBER = re.compile(r"(?:\d{1,3}(?:[.,'\u2019]\d{3})+|\d+)(?:[.,]\d{1,5})?")
_YEAR = re.compile(r"(?:19|20)\d\d")


@dataclass(frozen=True)
class _Word:
    text: str
    x0: float
    x1: float
    top: float
    bottom: float
    #: Characters lie on top of each other: two texts, whose letters are mixed up in ``text``.
    tangled: bool = False

    @property
    def height(self) -> float:
        return self.bottom - self.top


@dataclass(frozen=True)
class _Cell:
    """Words that stand together: a cell of a table, or a piece of a line of text."""

    text: str
    x0: float
    x1: float
    tangled: bool = False


@dataclass(frozen=True)
class _Line:
    words: tuple[_Word, ...]
    cells: tuple[_Cell, ...]
    top: float
    bottom: float

    @property
    def text(self) -> str:
        return " ".join(word.text for word in self.words)

    @property
    def has_number_cell(self) -> bool:
        return any(_is_number(cell.text) for cell in self.cells)


#: A row that fits (one text per column), or the words of one that does not.
_Row = tuple[str, ...] | str


@dataclass(frozen=True)
class _Table:
    rows: tuple[_Row, ...]
    #: The words the rows were made of, to find the same text in pypdf's lines: per row the ways
    #: to read them, line by line and (when that differs) cell by cell.
    source: tuple[tuple[str, ...], ...]

    def render(self) -> str:
        return "\n".join(row if isinstance(row, str) else " | ".join(row) for row in self.rows)

    def by_column(self) -> str | None:
        """The words read column by column, or None when a row has no columns."""
        placed = [row for row in self.rows if not isinstance(row, str)]
        if len(placed) < len(self.rows):
            return None
        return " ".join(cell for column in zip(*placed, strict=True) for cell in column if cell)


def _center(low: float, high: float) -> float:
    return (low + high) / 2


def _is_number(text: str) -> bool:
    """One number and at most a currency or unit: ``14.00``, ``EUR 14.00``, ``5%``, ``3 kg``."""
    found = _NUMBER.findall(text)
    return (
        len(found) == 1
        and _ONE_NUMBER.fullmatch(found[0]) is not None
        and sum(c.isalpha() for c in text) <= _MAX_NUMBER_LETTERS
    )


def _number_words(text: str) -> int:
    return sum(1 for word in text.split() if any(c.isdigit() for c in word))


def _is_crowded(text: str) -> bool:
    """Two numbers and nothing else: two cells in one, or a number with a space in it."""
    return _number_words(text) > 1 and not any(c.isalpha() for c in text)


def _has_figures(text: str, cells: Sequence[_Cell]) -> bool:
    """The line is a row with figures, not a heading that happens to name a year."""
    if any(_is_number(cell.text) for cell in cells):
        return True
    numbers = [n for n in _NUMBER.findall(text) if not _YEAR.fullmatch(n)]
    return _number_words(text) > 1 and bool(numbers)


def _is_label(text: str) -> bool:
    """A header text: it may name one number ("Price 2026", "per 100 kg") but is none."""
    return not _is_number(text) and _number_words(text) < 2


def has_number_rows(text: str) -> bool:
    """True when a page's text may hold a table: cheap, before any layout is read."""
    if len(text) > _MAX_PAGE_CHARS:
        return False
    several = lone = 0
    for line in text.splitlines():
        numbers = _number_words(line)
        several += numbers > 1
        lone += numbers == 1 and _is_number(line)
    return several >= _MIN_NUMBER_LINES or lone >= _MIN_LONE_NUMBERS


# --- lines and cells ------------------------------------------------------------------------


def _page_words(page: Any) -> list[_Word]:
    """The upright words of a pdfplumber page.

    ``size`` splits a word where the font size changes: the cents of a price in small raised
    digits then make two numbers, which no row accepts, instead of ``14`` + ``95`` = ``1495``.
    """
    found = page.extract_words(x_tolerance_ratio=_WORD_GAP, extra_attrs=["size"], return_chars=True)
    return [
        _Word(
            str(w["text"]),
            float(w["x0"]),
            float(w["x1"]),
            float(w["top"]),
            float(w["bottom"]),
            any(b["x0"] < a["x1"] - _OVERLAP * a["size"] for a, b in pairwise(w["chars"])),
        )
        for w in found
        if w.get("upright", True) and str(w["text"]).strip()
    ]


def _cells(words: Sequence[_Word]) -> tuple[_Cell, ...]:
    """The words of one line (left to right), split where the white between them is wide."""
    groups: list[list[_Word]] = []
    for word in words:
        if groups:
            before = groups[-1][-1]
            if word.x0 - before.x1 <= _CELL_GAP * max(word.height, before.height):
                groups[-1].append(word)
                continue
        groups.append([word])
    return tuple(
        _Cell(
            " ".join(w.text for w in g),
            min(w.x0 for w in g),
            max(w.x1 for w in g),
            any(w.tangled for w in g)
            or any(b.x0 < a.x1 - _OVERLAP * a.height for a, b in pairwise(g)),
        )
        for g in groups
    )


def _lines(words: Sequence[_Word]) -> list[_Line]:
    """The words as lines, top to bottom."""
    groups: list[list[_Word]] = []
    for word in sorted(words, key=lambda w: (w.top, w.x0)):
        for group in reversed(groups[-3:]):
            first = group[0]
            shared = min(first.bottom, word.bottom) - max(first.top, word.top)
            if shared >= _SAME_LINE * min(first.height, word.height):
                group.append(word)
                break
        else:
            groups.append([word])
    lines: list[_Line] = []
    for group in groups:
        ordered = tuple(sorted(group, key=lambda w: w.x0))
        top, bottom = min(w.top for w in group), max(w.bottom for w in group)
        lines.append(_Line(ordered, _cells(ordered), top, bottom))
    return lines


# --- what makes a table ---------------------------------------------------------------------


def _filled(row: _Row) -> int:
    return 0 if isinstance(row, str) else sum(bool(cell) for cell in row)


def _numeric_columns(rows: Sequence[tuple[str, ...]]) -> list[int]:
    """The columns that are mostly numbers, by the rows that have more than one cell filled."""
    fitting = [row for row in rows if _filled(row) > 1]
    numeric: list[int] = []
    for column in range(len(fitting[0]) if fitting else 0):
        filled = [row[column] for row in fitting if row[column]]
        numbers = sum(_is_number(text) for text in filled)
        if numbers >= MIN_DATA_ROWS and numbers >= _NUMERIC_SHARE * len(filled):
            numeric.append(column)
    return numeric


def _doubled(row: Sequence[str], columns: Sequence[int], *, ruled: bool) -> list[int]:
    """The columns whose cell seems to hold the values of two columns."""
    if ruled:
        return [c for c in columns if _number_words(row[c]) > 1]
    return [c for c in columns if _number_words(row[c]) and not _is_number(row[c])]


def _table(
    header: tuple[str, ...],
    body: Sequence[tuple[_Row, str]],
    source: Sequence[tuple[str, ...]],
    *,
    ruled: bool,
) -> _Table | None:
    """The rows as a table, or None when they do not make one.

    ``body`` pairs every row with its plain line, which replaces a row that turns out to have two
    values in one cell. Without ruling lines such a cell may also mean that two narrow columns
    were taken for one. Then the header's text names both: with a header of several words, or a
    second such cell, the table is refused.
    """
    # A "|" of the document's own would add a column.
    if any("|" in text or "\t" in text for texts in source for text in texts):
        return None
    placed = [row for row, _ in body if not isinstance(row, str)]
    columns = _numeric_columns(placed)
    if not columns:
        return None
    if not ruled:  # also a column that is not mostly numbers because of such cells
        columns = [c for c in range(len(header)) if any(_is_number(row[c]) for row in placed)]
    rows: list[_Row] = [header]
    odd = data_rows = 0
    for row, plain in body:
        if isinstance(row, str):
            rows.append(row)
            continue
        doubled = _doubled(row, columns, ruled=ruled)
        odd += len(doubled)
        if not ruled and (odd > 1 or any(" " in header[c] for c in doubled)):
            return None
        rows.append(plain if doubled else row)
        data_rows += not doubled and _filled(row) > 1 and any(_is_number(cell) for cell in row)
    return _Table(tuple(rows), tuple(source)) if data_rows >= MIN_DATA_ROWS else None


# --- tables without ruling lines ------------------------------------------------------------


def _columns(header: _Line, rows: Sequence[_Line]) -> list[tuple[float, float]] | None:
    """The x-range of every column, or None when a column cannot be told for certain.

    Only rows with as many cells as the header count: their n-th cell is in the n-th column. Every
    header text must stand over or under its own values, and the ranges must not touch: a header
    without values next to values without a header, or a row with a missing cell and a split one,
    would otherwise move figures to a neighbor's column.
    """
    width = len(header.cells)
    full = [line for line in rows if len(line.cells) == width and line.has_number_cell]
    if len(full) < _MIN_FULL_ROWS:
        return None
    columns: list[tuple[float, float]] = []
    for n, label in enumerate(header.cells):
        x0 = min(line.cells[n].x0 for line in full)
        x1 = max(line.cells[n].x1 for line in full)
        if label.x0 >= x1 or label.x1 <= x0:
            return None
        columns.append((min(x0, label.x0), max(x1, label.x1)))
    if any(right[0] <= left[1] for left, right in pairwise(columns)):
        return None
    return columns


def _place(line: _Line, columns: Sequence[tuple[float, float]]) -> tuple[_Cell | None, ...] | None:
    """The line's cells by column, or None when one lies in no column, in two, or is crowded."""
    row: list[_Cell | None] = [None] * len(columns)
    for cell in line.cells:
        inside = [n for n, (x0, x1) in enumerate(columns) if cell.x0 < x1 and cell.x1 > x0]
        if len(inside) != 1 or row[inside[0]] or cell.tangled or _is_crowded(cell.text):
            return None
        row[inside[0]] = cell
    return tuple(row)


def _texts(row: Sequence[_Cell | None]) -> tuple[str, ...]:
    return tuple(cell.text if cell else "" for cell in row)


def _out_of_line(cells: Sequence[_Cell | None], tolerance: float) -> set[int] | None:
    """The rows whose number stands apart from the others of its column; None when too many do.

    The numbers of a column share their left edge, their right edge, or their middle. One that
    does not may belong to a neighbor with no value of its own on that row.
    """
    numbers = [(n, cell) for n, cell in enumerate(cells) if cell and _is_number(cell.text)]
    if len(numbers) < 2:
        return set()
    apart: list[set[int]] = []
    for edge in (
        [cell.x0 for _, cell in numbers],
        [cell.x1 for _, cell in numbers],
        [_center(cell.x0, cell.x1) for _, cell in numbers],
    ):
        usual = median(edge)
        apart.append(
            {n for (n, _), x in zip(numbers, edge, strict=True) if abs(x - usual) > tolerance}
        )
    fewest = min(apart, key=len)
    return fewest if len(fewest) <= (1 - _NUMERIC_SHARE) * len(numbers) else None


def _body_end(lines: Sequence[_Line], start: int) -> int:
    """The end of the run of evenly spaced lines that follows the header at ``start``."""
    pitches: list[float] = []
    for index in range(start + 1, len(lines)):
        pitch = lines[index].top - lines[index - 1].top
        if pitches and pitch > _PITCH_BREAK * median(pitches):
            return index
        pitches.append(pitch)
    return len(lines)


def _header_above(
    lines: Sequence[_Line], start: int, columns: Sequence[tuple[float, float]]
) -> bool:
    """True when the line right above the header has a text over a column other than the first.

    That is the upper half of a header ("Price" over "per kg" and "per ton"), and which columns
    it covers cannot be told. A title starts at the left edge or stands further away.
    """
    if start == 0:
        return False
    header, above = lines[start], lines[start - 1]
    if header.top - above.bottom > _CLOSE * (header.bottom - header.top):
        return False
    return any(cell.x0 >= columns[0][1] for cell in above.cells)


def _aligned_table(lines: Sequence[_Line], start: int) -> tuple[_Table, int] | None:
    """The table whose header is the line at ``start``, and the index of the line after it."""
    header = lines[start]
    if len(header.cells) < 2 or any(c.tangled or not _is_label(c.text) for c in header.cells):
        return None
    end = _body_end(lines, start)
    first = next((n for n in range(start + 1, end) if lines[n].has_number_cell), end)
    # The columns come from the rows up to the next line that could be another header.
    until = next(
        (n for n in range(first, end) if len(lines[n].cells) > 1 and not lines[n].has_number_cell),
        end,
    )
    columns = _columns(header, lines[first:until])
    if columns is None or _header_above(lines, start, columns):
        return None

    labels = [cell.text for cell in header.cells]
    placed: list[tuple[_Line, tuple[_Cell | None, ...] | None]] = []
    for line in lines[start + 1 : first]:
        row = _place(line, columns)
        if row is None:
            return None
        # A second header line. With a text in the first column it is a row of its own: a group
        # title, or an item without figures.
        if row[0] is None:
            labels = [f"{a} {b}".strip() for a, b in zip(labels, _texts(row), strict=True)]
        else:
            placed.append((line, row))
    if not all(map(_is_label, labels)):
        return None

    stop, kept = first, len(placed)
    for index in range(first, end):
        line = lines[index]
        row = _place(line, columns)
        if row is None and not _has_figures(line.text, line.cells):
            break
        placed.append((line, row))
        if row is not None and sum(cell is not None for cell in row) > 1:
            stop, kept = index + 1, len(placed)
    del placed[kept:]

    tolerance = _ALIGNED * (header.bottom - header.top)
    apart: set[int] = set()
    for column in range(len(columns)):
        found = _out_of_line([row[column] if row else None for _, row in placed], tolerance)
        if found is None:
            return None
        apart |= found
    body: list[tuple[_Row, str]] = [
        (line.text if row is None or n in apart else _texts(row), line.text)
        for n, (line, row) in enumerate(placed)
    ]
    source = [(line.text,) for line in lines[start:stop]]
    table = _table(tuple(labels), body, source, ruled=False)
    return None if table is None else (table, stop)


def _aligned_tables(lines: Sequence[_Line]) -> list[_Table]:
    found: list[_Table] = []
    index = 0
    while index < len(lines) - MIN_DATA_ROWS:
        table = _aligned_table(lines, index)
        if table is None:
            index += 1
        else:
            found.append(table[0])
            index = table[1]
    return found


# --- tables with ruling lines ---------------------------------------------------------------


def _ruled_row(boxes: Sequence[Any], words: Sequence[_Word]) -> tuple[str, ...] | None:
    """The words of one ruled row by cell, or None when cells are merged or a word crosses a rule.

    ``boxes`` holds ``(x0, top, x1, bottom)`` per column, or None where no cell starts.
    """
    if not words or any(box is None for box in boxes):
        return None
    if max(b[3] for b in boxes) - min(b[3] for b in boxes) > _RULE_SLACK:
        return None  # a cell that runs on into the next row
    inside: list[list[_Word]] = [[] for _ in boxes]
    for word in words:
        middle = _center(word.x0, word.x1)
        column = next((n for n, b in enumerate(boxes) if b[0] <= middle < b[2]), None)
        if column is None:
            return None
        box = boxes[column]
        if word.x0 < box[0] - _RULE_SLACK or word.x1 > box[2] + _RULE_SLACK:
            return None
        inside[column].append(word)
    column_of = {id(word): n for n, cell in enumerate(inside) for word in cell}
    for line in _lines(words):
        if any(cell.tangled for cell in line.cells):
            return None
        for left, right in pairwise(line.words):
            gap = right.x0 - left.x1
            if column_of[id(left)] != column_of[id(right)] and gap < _RUN_ON * left.height:
                return None
    row = tuple(" ".join(line.text for line in _lines(cell)) for cell in inside)
    return None if any(_is_crowded(text) for text in row) else row


def _plain(words: Sequence[_Word]) -> str:
    """The words line by line."""
    return " ".join(line.text for line in _lines(words))


def _is_title(boxes: Sequence[Any], table_box: Sequence[float]) -> bool:
    """One cell across the whole table."""
    cells = [box for box in boxes if box is not None]
    return (
        len(cells) == 1
        and cells[0][0] <= table_box[0] + _RULE_SLACK
        and cells[0][2] >= table_box[2] - _RULE_SLACK
    )


def _ruled_table(found: Any, words: Sequence[_Word]) -> tuple[_Table, list[_Word]] | None:
    """A table pdfplumber found by its ruling lines, and the words it used."""
    grid = [list(row.cells) for row in found.rows]
    x0, top, x1, bottom = found.bbox
    if not grid or max(len(boxes) for boxes in grid) < 2:
        return None
    width = max(len(boxes) for boxes in grid)
    tops = [min(box[1] for box in boxes if box is not None) for boxes in grid]
    by_row: list[list[_Word]] = [[] for _ in grid]
    for word in words:
        middle = _center(word.top, word.bottom)
        if top <= middle < bottom and word.x1 > x0 and word.x0 < x1:
            by_row[max(n for n, row_top in enumerate(tops) if row_top <= middle)].append(word)

    start = 0
    while start < len(grid) and (not by_row[start] or _is_title(grid[start], found.bbox)):
        start += 1
    if start == len(grid):
        return None
    header = _ruled_row(grid[start], by_row[start])
    if header is None or len(header) != width or _filled(header) < 2:
        return None
    if not all(map(_is_label, header)):
        return None

    used = list(by_row[start])
    source: list[tuple[str, ...]] = [(_plain(by_row[start]), " ".join(header))]
    body: list[tuple[_Row, str]] = []
    for boxes, row_words in zip(grid[start + 1 :], by_row[start + 1 :], strict=True):
        if not row_words:
            continue
        lines = _lines(row_words)
        plain = _plain(row_words)
        row = _ruled_row(boxes, row_words) if len(boxes) == width else None
        if row is None and not _has_figures(plain, [c for line in lines for c in line.cells]):
            break
        body.append((plain if row is None else row, plain))
        source.append((plain,) if row is None else (plain, " ".join(row)))
        used.extend(row_words)
    table = _table(header, body, source, ruled=True)
    return None if table is None else (table, used)


def _has_too_many_rules(page: Any) -> bool:
    """Whether finding the cells between the page's ruling lines would take too long."""
    from pdfplumber.table import merge_edges

    if len(page.rects) + len(page.lines) + len(page.curves) > _MAX_PAGE_SHAPES:
        return True
    edges = [edge for edge in page.edges if edge["orientation"] in ("h", "v")]
    # Merged first, as pdfplumber does: every cell of a table may be drawn as a box of its own.
    rules = merge_edges(edges, *[_RULE_TOLERANCE] * 4)
    horizontal = sum(rule["orientation"] == "h" for rule in rules)
    return horizontal * (len(rules) - horizontal) > _MAX_RULE_CROSSINGS


def _page_tables(page: Any) -> tuple[list[_Table], list[str]]:
    """The tables of a pdfplumber page, and all its text as lines."""
    words = _page_words(page)
    if not words:
        return [], []
    text = [line.text for line in _lines(words)]
    tables: list[_Table] = []
    if not _has_too_many_rules(page):
        for found in page.find_tables():
            ruled = _ruled_table(found, words)
            if ruled is not None:
                tables.append(ruled[0])
                used = {id(word) for word in ruled[1]}
                words = [word for word in words if id(word) not in used]
    return tables + _aligned_tables(_lines(words)), text


# --- into the page's text -------------------------------------------------------------------


def _characters(text: str) -> str:
    """The text without white space, with ligatures written out."""
    return "".join(unicodedata.normalize("NFKC", text).split())


def _reads_alike(lines: Sequence[str], table: _Table) -> bool:
    """Whether ``lines`` hold the table's characters and numbers, row by row or column by column."""
    text = "".join(map(_characters, lines))
    numbers = _NUMBER.findall(" ".join(lines))
    by_column = table.by_column()
    if by_column is not None and _characters(by_column) == text:
        return _NUMBER.findall(by_column) == numbers
    rows: list[str] = []
    at = 0
    for readings in table.source:
        reading = next((r for r in readings if text.startswith(_characters(r), at)), None)
        if reading is None:
            return False
        rows.append(reading)
        at += len(_characters(reading))
    return at == len(text) and _NUMBER.findall(" ".join(rows)) == numbers


def _find_runs(lines: Sequence[str], table: _Table) -> list[tuple[int, int]]:
    """Every run of whole lines, as (first, end), that reads like ``table``."""
    wanted = sum(len(_characters(readings[0])) for readings in table.source)
    lengths = [len(_characters(line)) for line in lines]
    runs: list[tuple[int, int]] = []
    for start, first in enumerate(lengths):
        if not first:
            continue
        length = 0
        for end in range(start, len(lengths)):
            length += lengths[end]
            if length >= wanted:
                break
        if length == wanted and _reads_alike(lines[start : end + 1], table):
            runs.append((start, end + 1))
    return runs


def _with_tables(text: str, tables: Sequence[_Table], seen: Sequence[str]) -> str:
    """``text`` with the lines of every table that both readers read alike replaced by it.

    Two tables can read alike while a figure stands in another column. So a table is placed only
    when nothing else can be meant: as many runs as tables that could go there, all of them
    written the same, and no more such places in ``seen``, the lines pdfplumber read.
    """
    lines = text.split("\n")
    runs = [_find_runs(lines, table) for table in tables]
    places: dict[tuple[int, int], str] = {}
    for table, own in zip(tables, runs, strict=True):
        rivals = [t for t, others in zip(tables, runs, strict=True) if {*own} & {*others}]
        if (
            len(own) == len(rivals)
            and all(other.rows == table.rows for other in rivals)
            and len(_find_runs(seen, table)) <= len(rivals)
        ):
            places.update(dict.fromkeys(own, table.render()))
    blocks: list[str] = []
    at = 0
    for (start, end), rows in sorted(places.items()):
        if start < at:  # two tables that share lines
            return text
        blocks += ["\n".join(lines[at:start]), rows]
        at = end
    blocks.append("\n".join(lines[at:]))
    return "\n\n".join(stripped for block in blocks if (stripped := block.strip("\n")))


def add_tables(
    path: Path, pages: Mapping[int, str], *, stop: Callable[[], bool] = lambda: False
) -> dict[int, str]:
    """The texts of ``pages`` (by 1-based page number) with their tables written as rows.

    A page without an accepted table keeps its text. ``stop`` is asked before every page: once it
    is True the remaining pages keep theirs. Never raises: a table is an extra.
    """
    result = dict(pages)
    wanted = sorted(number for number, text in pages.items() if has_number_rows(text))
    if not wanted or stop():
        return result
    try:
        import pdfplumber

        # pdfplumber reads the text with pdfminer.six; it calls pdfium only to draw a page.
        with pdfplumber.open(str(path), pages=wanted) as pdf:
            for page in pdf.pages:
                if stop():
                    logger.info("PDF tables: out of time, the other pages keep their plain text")
                    break
                try:
                    tables, seen = _page_tables(page)
                    if tables:
                        number = int(page.page_number)
                        result[number] = _with_tables(pages[number], tables, seen)
                finally:
                    page.close()
    except Exception as e:  # also MemoryError: the text without tables is still there
        logger.info("PDF tables not read (%s): the text keeps its plain lines", type(e).__name__)
    return result
