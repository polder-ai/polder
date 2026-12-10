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
- a text cell is read like text: the workbook's notation (the decimal mark its text numbers
  show) decides an ambiguous ``1.234``; without one it stays ambiguous;
- dates and booleans are text, never numbers; formulas give their cached value (a workbook
  saved without one has an empty cell there).

An empty row ends a block. The :class:`~.rows.RowMatcher` then finds the one value. The outcome
is plain data (strings), so the parse process can send it back.
"""

from __future__ import annotations

import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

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
    cell_number,
    decimal_mark,
    exact,
    format_currency,
    format_decimals,
    format_is_percent,
    from_cell,
    with_decimals,
)
from polder_agent_filesystem.projects.calculation.rows import (
    MAX_CELL_CHARS,
    Block,
    Cell,
    RowMatcher,
)

#: Outcome a parse process sends back that the matcher does not give: the file is not readable.
UNREADABLE = "unreadable"

#: (path, item, measure, max_matches)
XlsxTask = tuple[str, str, str | None, int]
#: (status, exact value, currency, unit, excerpt); the last four are None unless ``used``.
XlsxOutcome = tuple[str, str | None, str | None, str | None, str | None]

#: The largest merged range spread over its cells; a larger one only keeps its first cell.
_MAX_MERGED_CELLS = 10_000

_Raw = tuple[Any, str]  # (openpyxl value, number format)


def _number_cell(value: float | int, number_format: str) -> Cell:
    number = from_cell(value)
    unit = None
    if format_is_percent(number_format):
        number = number * 100
        unit = "%"
    decimals = format_decimals(number_format)
    shown = with_decimals(number, decimals)
    text = exact(shown) + (" %" if unit else "")
    token = NumberToken(0, len(text), shown, format_currency(number_format), unit)
    return Cell(text, token, decimals)


def _text(value: Any) -> str:
    if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
        return value.isoformat()
    return str(value).strip()[:MAX_CELL_CHARS]


def _cell(raw: _Raw | None, mark: str | None) -> Cell:
    if raw is None:
        return Cell("")
    value, number_format = raw
    if value is None:
        return Cell("")
    if isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
        return _number_cell(float(value) if isinstance(value, Decimal) else value, number_format)
    text = _text(value)
    if not text:
        return Cell("")
    if isinstance(value, str):
        return Cell(text, cell_number(text, mark))
    return Cell(text)


def _sheet_rows(sheet: Any, max_rows: int, max_columns: int) -> list[list[_Raw | None]]:
    """Every row of ``sheet`` (bounded) as (value, number format) per column, merges spread."""
    last_row = min(sheet.max_row or 0, max_rows)
    last_column = min(sheet.max_column or 0, max_columns)
    if last_row < 1 or last_column < 1:
        return []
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
        cells: list[_Raw | None] = []
        for column_number, cell in enumerate(row, start=1):
            spread = merged.get((row_number, column_number))
            if spread is not None:
                cells.append(spread)
            else:
                cells.append((getattr(cell, "value", None), getattr(cell, "number_format", "")))
        out.append(cells)
    return out


def workbook_blocks(path: Path, max_rows: int, max_columns: int) -> tuple[list[Block], str | None]:
    """The blocks of every sheet of the workbook at ``path``, and its text notation."""
    from openpyxl import load_workbook

    # A file object, not a path: openpyxl refuses a path by its extension.
    with open(path, "rb") as source:
        workbook = load_workbook(source, read_only=False, data_only=True)
        try:
            sheets = [_sheet_rows(ws, max_rows, max_columns) for ws in workbook.worksheets]
        finally:
            workbook.close()
    texts = [
        value
        for sheet in sheets
        for row in sheet
        for raw in row
        if raw is not None and isinstance(value := raw[0], str)
    ]
    mark = decimal_mark(texts)
    blocks: list[Block] = []
    for sheet in sheets:
        current: Block = []
        for raw_row in sheet:
            row = tuple(_cell(raw, mark) for raw in raw_row)
            if not any(cell.text for cell in row):
                if current:
                    blocks.append(current)
                    current = []
                continue
            current.append(row)
        if current:
            blocks.append(current)
    return blocks, mark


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
        blocks, mark = workbook_blocks(path, cfg.max_rows_per_sheet, max_columns)
    except MemoryError:
        raise
    except Exception as exc:  # one bad workbook must never end the calculation
        reraise_memory_error(exc)
        return (UNREADABLE, None, None, None, None)
    found = RowMatcher(item, measure, max_matches=max_matches).extract_blocks(blocks, mark)
    return (
        found.status,
        exact(found.value) if found.value is not None else None,
        found.currency,
        found.unit,
        found.excerpt,
    )
