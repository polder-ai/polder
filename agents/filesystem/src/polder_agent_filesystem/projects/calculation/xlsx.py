"""Read one item's value from a stored ``.xlsx``, in a parse process.

The extracted text of a workbook drops empty cells and merged headers and keeps no number
formats, so a value's column cannot be told from it. A calculation therefore reads the original
upload (``files/<document id>.xlsx``) with openpyxl, and does so in the agent's parse processes
(:class:`~polder_agent_filesystem.processor.isolation.ParseProcesses`, with the time limit and
memory cap of ``parsers``), never in the server process.

:func:`read_xlsx_value` is the task: it runs the same guards as the parser (an OOXML package
with ``xl/``, not encrypted, the zip-bomb limits, worksheets included because it loads them
whole), then turns every sheet into rows of :class:`~.rows.Cell` objects in column order,
empty cells included:

- a number cell keeps its value (always dot-decimal, :func:`~.numbers.from_cell`), the decimals
  and currency of its number format, and ``%`` for a percentage (the value times 100, as shown);
- a merged range gives its value to every cell it covers, so a merged header names each column
  below it;
- a text cell is read like text: only other amounts in text cells (with a currency, or in the
  same column) decide an ambiguous ``1.234``; without them it stays ambiguous;
- dates and booleans are text, never numbers; formulas give their cached value, and a formula
  without one (a workbook written by a program that does not calculate) is marked, which makes
  the item's row ``unreadable`` instead of empty when the value would come from it;
- a number format that shows thousands or millions (``#,##0,``, ``0.0"k"``) marks the cell
  ``scaled``;
- hidden sheets, rows and columns are not read: a hidden column's cells are empty, so its
  header names nothing.

A visible sheet with more rows or columns than the limits (``parsers`` ``max_rows_per_sheet``,
``projects.calculation.max_columns_per_sheet``) is not read in part: the document is
``truncated``. A sheet ends at its last cell with content; styled but empty cells do not count.

An empty row ends a block, and an empty block separates two sheets (no title of one sheet
reaches into the next). The :class:`~.rows.RowMatcher` then finds the one value. The outcome is
plain data (strings), so the parse process can send it back.
"""

from __future__ import annotations

import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Final

from polder_agent_filesystem.config import ParserExtensionConfig
from polder_agent_filesystem.processor.isolation import reraise_memory_error
from polder_agent_filesystem.processor.parser_registry import (
    ParseError,
    _check_ooxml_expansion,
    _refuse_encrypted_package,
    _sniff_ooxml,
)
from polder_agent_filesystem.projects.calculation.numbers import (
    NumberToken,
    amount_marks,
    cell_number,
    exact,
    format_currency,
    format_decimals,
    format_is_percent,
    format_is_scaled,
    from_cell,
    with_decimals,
)
from polder_agent_filesystem.projects.calculation.rows import (
    MAX_CELL_CHARS,
    UNREADABLE,
    Block,
    Cell,
    RowMatcher,
)

#: Outcome the matcher does not give: a sheet is larger than the limits.
TRUNCATED = "truncated"

#: (path, item, measure, max_matches)
XlsxTask = tuple[str, str, str | None, int]
#: (status, exact value, currency, unit, excerpt, unit kind); the last five are None unless
#: ``used``.
XlsxOutcome = tuple[str, str | None, str | None, str | None, str | None, str | None]

#: The largest merged range spread over its cells; a larger one only keeps its first cell.
_MAX_MERGED_CELLS = 10_000

_Raw = tuple[Any, str]  # (openpyxl value, number format)
#: A formula cell without a saved result.
_UNCACHED: Final = object()


class _Truncated(Exception):
    """A visible sheet is larger than the limits."""


def _number_cell(value: float | int, number_format: str) -> Cell:
    scaled = format_is_scaled(number_format)
    number = from_cell(value)
    unit = None
    if format_is_percent(number_format):
        number = number * 100
        unit = "%"
    decimals = format_decimals(number_format)
    shown = with_decimals(number, decimals)
    text = exact(shown) + (" %" if unit else "")
    token = NumberToken(0, len(text), shown, format_currency(number_format), unit)
    return Cell(text, token, decimals, scaled=scaled, typed=True)


def _text(value: Any) -> str:
    if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
        return value.isoformat()
    return str(value).strip()[:MAX_CELL_CHARS]


def _cell(raw: _Raw | None) -> Cell:
    if raw is None:
        return Cell("")
    value, number_format = raw
    if value is _UNCACHED:
        return Cell("", uncached=True)
    if value is None:
        return Cell("")
    if isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
        return _number_cell(float(value) if isinstance(value, Decimal) else value, number_format)
    text = _text(value)
    if not text:
        return Cell("")
    if isinstance(value, str):
        return Cell(text, cell_number(text, None))
    return Cell(text)


def _hidden_columns(sheet: Any) -> set[int]:
    hidden: set[int] = set()
    for dimension in sheet.column_dimensions.values():
        if getattr(dimension, "hidden", False):
            low, high = dimension.min or 0, dimension.max or 0
            hidden.update(range(low, min(high, 1_000_000) + 1))
    return hidden


def _extent(sheet: Any, formulas: set[tuple[int, int]]) -> tuple[int, int]:
    """The last row and the last column of ``sheet`` with content (0, 0 when it has none).

    openpyxl's ``max_row`` and ``max_column`` also count cells that only carry a style. A cell
    has content when it holds a value other than blank text, or a formula; a merged range
    with content reaches to its last cell.
    """
    filled = set(formulas)
    # openpyxl has no public way to visit only the cells a sheet really stores.
    for position, cell in sheet._cells.items():
        value = cell.value
        if value is not None and (not isinstance(value, str) or value.strip()):
            filled.add(position)
    ends = list(filled)
    ends.extend(
        (area.max_row, area.max_col)
        for area in sheet.merged_cells.ranges
        if (area.min_row, area.min_col) in filled
    )
    return max((r for r, _ in ends), default=0), max((c for _, c in ends), default=0)


def _sheet_rows(
    sheet: Any, formulas: set[tuple[int, int]], max_rows: int, max_columns: int
) -> list[list[_Raw | None]]:
    """The visible rows of ``sheet`` as (value, number format) per column, merges spread.

    Hidden rows are left out and hidden columns are empty. ``formulas`` holds the (row,
    column) of every formula cell; one without a cached value becomes ``_UNCACHED``.

    Raises:
        _Truncated: the sheet has more rows or columns than the limits.
    """
    last_row, last_column = _extent(sheet, formulas)
    if last_row > max_rows or last_column > max_columns:
        raise _Truncated
    if last_row < 1 or last_column < 1:
        return []
    hidden_columns = _hidden_columns(sheet)
    merged: dict[tuple[int, int], _Raw] = {}
    for area in sheet.merged_cells.ranges:
        rows = range(area.min_row, min(area.max_row, last_row) + 1)
        columns = range(area.min_col, min(area.max_col, last_column) + 1)
        if len(rows) * len(columns) > _MAX_MERGED_CELLS:
            continue
        top = sheet.cell(area.min_row, area.min_col)
        for row in rows:
            for column in columns:
                merged[(row, column)] = (top.value, top.number_format or "")
    out: list[list[_Raw | None]] = []
    for row_number, row in enumerate(
        sheet.iter_rows(min_row=1, max_row=last_row, max_col=last_column), start=1
    ):
        dimension = sheet.row_dimensions.get(row_number)
        if dimension is not None and dimension.hidden:
            continue
        cells: list[_Raw | None] = []
        for column_number, cell in enumerate(row, start=1):
            if column_number in hidden_columns:
                cells.append(None)
                continue
            spread = merged.get((row_number, column_number))
            if spread is not None:
                cells.append(spread)
                continue
            value = getattr(cell, "value", None)
            if value is None and (row_number, column_number) in formulas:
                value = _UNCACHED
            cells.append((value, getattr(cell, "number_format", "")))
        out.append(cells)
    return out


def _formula_cells(source: Any, names: set[str]) -> dict[str, set[tuple[int, int]]]:
    """The (row, column) of every formula cell per visible sheet, read in streaming mode."""
    from openpyxl import load_workbook

    found: dict[str, set[tuple[int, int]]] = {}
    workbook = load_workbook(source, read_only=True, data_only=False)
    try:
        for sheet in workbook.worksheets:
            if sheet.title not in names:
                continue
            cells: set[tuple[int, int]] = set()
            for row in sheet.iter_rows():
                for cell in row:
                    if getattr(cell, "data_type", None) == "f":
                        cells.add((cell.row, cell.column))
            found[sheet.title] = cells
    finally:
        workbook.close()
    return found


def workbook_blocks(
    path: Path, max_rows: int, max_columns: int
) -> tuple[list[Block], frozenset[str]]:
    """The blocks of every visible sheet of the workbook at ``path``, and its amounts' marks.

    An empty block separates two sheets, so no title of one sheet reaches into the next. The
    marks are those of the amounts in text cells (:func:`~.numbers.amount_marks`).

    Raises:
        _Truncated: a visible sheet is larger than ``max_rows`` or ``max_columns``.
    """
    from openpyxl import load_workbook

    # A file object, not a path: openpyxl refuses a path by its extension.
    with open(path, "rb") as source:
        workbook = load_workbook(source, read_only=False, data_only=True)
        try:
            visible = [ws for ws in workbook.worksheets if ws.sheet_state == "visible"]
            source.seek(0)
            formulas = _formula_cells(source, {ws.title for ws in visible})
            sheets = [
                _sheet_rows(ws, formulas.get(ws.title, set()), max_rows, max_columns)
                for ws in visible
            ]
        finally:
            workbook.close()
    texts = [
        value
        for sheet in sheets
        for row in sheet
        for raw in row
        if raw is not None and isinstance(value := raw[0], str)
    ]
    marks = amount_marks(texts)
    blocks: list[Block] = []
    for sheet in sheets:
        if blocks:
            blocks.append([])  # the next sheet
        current: Block = []
        for raw_row in sheet:
            row = tuple(_cell(raw) for raw in raw_row)
            if not any(cell.text or cell.uncached for cell in row):
                if current:
                    blocks.append(current)
                    current = []
                continue
            current.append(row)
        if current:
            blocks.append(current)
    return blocks, marks


def read_xlsx_value(
    task: XlsxTask, cfg: ParserExtensionConfig, max_file_size_mb: int, max_columns: int
) -> XlsxOutcome:
    """The item's value in the stored workbook ``task[0]`` (runs in a parse process).

    Never quotes the document in an error: an unreadable workbook is just ``unreadable``. A
    ``MemoryError``, also one openpyxl wrapped, is raised for the parse process to report.
    """
    path_text, item, measure, max_matches = task
    path = Path(path_text)
    try:
        if not _sniff_ooxml(path, "xl/"):
            _refuse_encrypted_package(path)
            raise ParseError("not a XLSX")
        _check_ooxml_expansion(path, cfg, max_file_size_mb)
        blocks, marks = workbook_blocks(path, cfg.max_rows_per_sheet, max_columns)
    except _Truncated:
        return (TRUNCATED, None, None, None, None, None)
    except MemoryError:
        raise
    except Exception as exc:  # one bad workbook must never end the calculation
        reraise_memory_error(exc)
        return (UNREADABLE, None, None, None, None, None)
    found = RowMatcher(item, measure, max_matches=max_matches).extract_blocks(
        blocks, marks, positional=True
    )
    return (
        found.status,
        exact(found.value) if found.value is not None else None,
        found.currency,
        found.unit,
        found.excerpt,
        found.unit_kind,
    )
