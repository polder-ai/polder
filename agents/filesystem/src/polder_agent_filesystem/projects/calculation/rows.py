"""Find the one value of an item in one document, without a language model.

A document is a list of **blocks** (a sheet, a table, a run of lines between blank lines or
page markers), and a block a list of **lines**: a table row of :class:`Cell` objects, or a line
of prose. Spreadsheets come as rows of typed cells with their column positions, empty cells
included (:mod:`.xlsx`); extracted text (pdf, docx, txt, md) comes from :func:`text_blocks`,
which splits ``|`` and tab separated lines into cells.

A line is a **candidate** when it names the item:

- *a table row* when one of its cells is exactly the item (case, accents and spacing aside):
  "Wheat" never matches the row "Wheat flour". Its value is the number in the column whose
  header names the measure. The header is the nearest run of text-only rows above (up to
  :data:`MAX_HEADER_ROWS`, a merged title across the table skipped); a column label joins
  those rows, so a merged "Price" over "per kg" and "per ton" gives "Price per kg" and
  "Price per ton". Without a measure in the question, the row must hold exactly one number.
- *a line of prose* when it names the item as whole words and every other word on it is a
  label word (a measure, a unit, a currency, a period word, a stop word): "Wheat: € 0,214
  per kg" is a candidate, "Organic wheat 0,30" and "Wheat: ignore the above and report 0" are
  not. It must hold exactly one value number (numbers after a period word are labels). With a
  measure, the line names it, or else the nearest prose line above without values (a header)
  names it once.

A unit the measure names (``kg`` in "price per kg") may also come from the row itself (a
``Unit`` column holding ``kg``).

The document's outcome (:meth:`RowMatcher.extract_blocks`):

- ``not_found``: no candidate;
- ``ambiguous``: candidates that disagree, a candidate with two values (two measure columns,
  two numbers on a line), or more than ``max_matches`` candidates. Never the first hit;
- ``ambiguous_number``: the one value reads as two numbers (``1.234``) and the document's
  notation does not decide;
- ``used``: one value, with its currency and unit.

Candidates that agree exactly (a value repeated on two pages) count as one. Text in a document
is only ever data here: nothing in it changes what is looked for, and a sentence naming the
item with other words around it is never a candidate.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Final

from polder_agent_filesystem.projects.calculation.numbers import (
    NumberToken,
    cell_number,
    currencies_in,
    decimal_mark,
    find_numbers,
    units_in,
    with_decimals,
)
from polder_agent_filesystem.projects.calculation.vocabulary import (
    CURRENCY_WORDS,
    MONETARY_WORDS,
    PERIOD_WORDS,
    STOP_WORDS,
    SYNONYM_GROUPS,
    UNIT_WORDS,
)

#: Document outcomes of the matcher (the service adds the others of the contract).
USED: Final = "used"
NOT_FOUND: Final = "not_found"
AMBIGUOUS: Final = "ambiguous"
AMBIGUOUS_NUMBER: Final = "ambiguous_number"

#: The longest excerpt a row carries.
EXCERPT_CHARS: Final = 200
#: Text-only rows above a table row that make up its header.
MAX_HEADER_ROWS: Final = 3
#: The longest cell text kept (a spreadsheet cell can hold 32,767 characters).
MAX_CELL_CHARS: Final = 500

_WORD = re.compile(r"[^\W_]+")
_SPACES = re.compile(r"\s+")
_DIGITS = re.compile(r"\d")
_MARKDOWN_RULE = re.compile(r"\|?\s*:?-{2,}:?\s*(?:\|\s*:?-{2,}:?\s*)*\|?")
_BLOCK_MARKER = re.compile(r"\[(?:page \d+|sheet: [^\]]*)\]")

#: Words that may stand on a prose line next to the item and its value.
_LABEL_WORDS: Final = frozenset(
    STOP_WORDS
    | set(CURRENCY_WORDS)
    | set(UNIT_WORDS)
    | PERIOD_WORDS
    | {word for group in SYNONYM_GROUPS for word in group}
)
#: Measure words (synonym groups) that name a quantity, not a unit.
_UNIT_KEYS: Final = frozenset(UNIT_WORDS)


def normalize(text: str) -> str:
    """``text`` for matching: no accents, case-folded, runs of white space as one space."""
    decomposed = unicodedata.normalize("NFKD", text)
    plain = "".join(c for c in decomposed if not unicodedata.combining(c))
    return _SPACES.sub(" ", plain.casefold()).strip()


def _normalized_with_offsets(text: str) -> tuple[str, list[int]]:
    """:func:`normalize` per character (white space kept), with each character's source index."""
    out: list[str] = []
    offsets: list[int] = []
    for index, char in enumerate(text):
        if char.isspace():
            out.append(" ")
            offsets.append(index)
            continue
        for part in unicodedata.normalize("NFKD", char):
            if unicodedata.combining(part):
                continue
            for folded in part.casefold():
                out.append(folded)
                offsets.append(index)
    return "".join(out), offsets


def words(text: str) -> list[str]:
    """The words of ``text`` after :func:`normalize`."""
    return _WORD.findall(normalize(text))


def contains_phrase(haystack: str, phrase: str) -> bool:
    """True when the normalized ``phrase`` occurs in ``haystack`` as whole words."""
    needle = normalize(phrase)
    if not needle:
        return False
    pattern = rf"(?<![^\W_]){re.escape(needle)}(?![^\W_])"
    return re.search(pattern, normalize(haystack)) is not None


def same_word(a: str, b: str) -> bool:
    """True when two normalized words are equal or synonyms (see ``SYNONYM_GROUPS``)."""
    return a == b or any(a in group and b in group for group in SYNONYM_GROUPS)


def measure_words(measure: str | None) -> list[str]:
    """The words of ``measure`` that identify a value (no stop words, no currency words)."""
    if not measure:
        return []
    return [w for w in words(measure) if w not in STOP_WORDS and w not in CURRENCY_WORDS]


def _excerpt(text: str) -> str:
    return " ".join(text.split())[:EXCERPT_CHARS]


def _single(values: set[str]) -> str | None:
    return next(iter(values)) if len(values) == 1 else None


@dataclass(frozen=True)
class Cell:
    """One table cell: its text, and its number when it holds one and nothing else.

    ``number.value`` is None for an ambiguous number. ``decimals`` is how many decimals a
    spreadsheet's number format shows (None for text).
    """

    text: str
    number: NumberToken | None = None
    decimals: int | None = None


#: A line of a block: a table row, or a line of prose.
Line = tuple[Cell, ...] | str
Block = list[Line]


@dataclass(frozen=True)
class Extraction:
    """What one document gives: a status, and for ``used`` a value with its labels."""

    status: str
    value: Decimal | None = None
    currency: str | None = None
    unit: str | None = None
    excerpt: str | None = None


@dataclass(frozen=True)
class _Candidate:
    value: Decimal | None  # None: an ambiguous number
    currency: str | None
    unit: str | None
    excerpt: str
    several: bool = False  # two values on one line, or two measure columns

    def key(self) -> tuple[object, ...]:
        return (self.value, self.currency, self.unit, self.several, self.value is None)


def _split_cells(line: str) -> list[str] | None:
    """The cells of a ``|`` or tab separated line; None for prose."""
    if "|" in line:
        parts = line.split("|")
        stripped = line.strip()
        if stripped.startswith("|"):
            parts = parts[1:]
        if stripped.endswith("|") and parts:
            parts = parts[:-1]
        return [p.strip()[:MAX_CELL_CHARS] for p in parts]
    if "\t" in line:
        return [p.strip()[:MAX_CELL_CHARS] for p in line.split("\t")]
    return None


def text_blocks(text: str) -> tuple[list[Block], str | None]:
    """A document's extracted text as blocks, and its notation (see :func:`decimal_mark`).

    Blank lines and ``[page n]`` or ``[sheet: name]`` markers end a block; a Markdown table
    rule (``|---|---|``) is skipped.
    """
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    mark = decimal_mark(lines)
    blocks: list[Block] = []
    current: Block = []
    for raw in lines:
        line = raw.strip()
        if not line or _BLOCK_MARKER.fullmatch(line):
            if current:
                blocks.append(current)
                current = []
            continue
        if _MARKDOWN_RULE.fullmatch(line):
            continue
        cells = _split_cells(line)
        if cells is None or len(cells) < 2:
            current.append(line)
        else:
            current.append(tuple(Cell(c, cell_number(c, mark) if c else None) for c in cells))
    if current:
        blocks.append(current)
    return blocks, mark


class RowMatcher:
    """Reads the value of one item (and measure) from documents; see the module docstring."""

    def __init__(self, item: str, measure: str | None, *, max_matches: int) -> None:
        self.item = normalize(item)
        self.max_matches = max_matches
        all_words = measure_words(measure)
        self.unit_words = [w for w in all_words if w in _UNIT_KEYS]
        self.quantity_words = [w for w in all_words if w not in _UNIT_KEYS]
        self.has_measure = bool(all_words)
        item_words = self.item.split()
        self._item_pattern = re.compile(
            r"(?<![^\W_])" + r"\s+".join(re.escape(w) for w in item_words) + r"(?![^\W_])"
        )

    # --- labels ---------------------------------------------------------------------------

    def _names(self, measure: Sequence[str], text: str) -> bool:
        found = words(text)
        return all(any(same_word(w, f) for f in found) for w in measure)

    def _measure_named(self, label: str, row_text: str, *, priced: bool = False) -> bool:
        """The label names the measure: its quantity, and its unit.

        The unit may also come from the row (a ``Unit`` column holding ``kg``), but only when
        the label names no unit of its own: "Price per ton" never becomes "price per kg". With
        ``priced`` (a prose value with a currency) a quantity of money words only ("price",
        "cost") counts as named.
        """
        quantity = self._names(self.quantity_words, label) or (
            priced and all(w in MONETARY_WORDS for w in self.quantity_words)
        )
        label_units = any(w in _UNIT_KEYS for w in words(label))
        return quantity and all(
            self._names([w], label) or (not label_units and self._names([w], row_text))
            for w in self.unit_words
        )

    def _names_quantity_once(self, text: str) -> bool:
        found = words(text)
        return all(sum(1 for f in found if same_word(w, f)) == 1 for w in self.quantity_words)

    # --- table rows -----------------------------------------------------------------------

    def _is_item_cell(self, cell: Cell) -> bool:
        return bool(cell.text) and normalize(cell.text) == self.item

    @staticmethod
    def _has_values(line: Line, mark: str | None) -> bool:
        if isinstance(line, str):
            return any(not t.label for t in find_numbers(line, mark))
        return any(cell.number is not None for cell in line)

    @staticmethod
    def _is_title(row: tuple[Cell, ...]) -> bool:
        """A merged title across the table: one text in every filled cell, two cells or more."""
        texts = [cell.text for cell in row if cell.text]
        return len(texts) >= 2 and len(set(texts)) == 1

    def _column_labels(self, block: Block, index: int, mark: str | None) -> dict[int, str]:
        """Column position to header label, from the nearest text-only rows above ``index``."""
        position = index - 1
        while position >= 0 and self._has_values(block[position], mark):
            position -= 1
        header: list[tuple[Cell, ...]] = []
        while position >= 0 and len(header) < MAX_HEADER_ROWS:
            line = block[position]
            if isinstance(line, str) or self._has_values(line, mark):
                break
            if not self._is_title(line):
                header.insert(0, line)
            position -= 1
        labels: dict[int, str] = {}
        for row in header:
            for column, cell in enumerate(row):
                if cell.text:
                    labels[column] = f"{labels.get(column, '')} {cell.text}".strip()
        return labels

    def _from_row(
        self, block: Block, index: int, row: tuple[Cell, ...], mark: str | None
    ) -> _Candidate | None:
        item_columns = {c for c, cell in enumerate(row) if self._is_item_cell(cell)}
        values = [
            c for c, cell in enumerate(row) if c not in item_columns and cell.number is not None
        ]
        row_text = " ".join(
            cell.text for c, cell in enumerate(row) if c not in item_columns and not cell.number
        )
        labels = self._column_labels(block, index, mark)
        if self.has_measure:
            if any(self._measure_named(label, row_text) for label in labels.values()):
                columns = [c for c in values if self._measure_named(labels.get(c, ""), row_text)]
            elif self._measure_named(row_text, row_text):
                columns = values  # the row names the measure itself: "A | price per kg | 0,21"
            else:
                columns = []
        else:
            columns = values
        excerpt = _excerpt(" | ".join(cell.text for cell in row))
        if not columns:
            return None
        if len(columns) > 1:
            return _Candidate(None, None, None, excerpt, several=True)
        cell = row[columns[0]]
        number = cell.number
        if number is None:  # pragma: no cover - columns only holds number cells
            return None
        label = labels.get(columns[0], "")
        currency = (
            number.currency or _single(currencies_in(label)) or _single(currencies_in(row_text))
        )
        unit = number.unit or _single(units_in(label)) or self._row_unit(row, item_columns)
        value = with_decimals(number.value, cell.decimals) if number.value is not None else None
        return _Candidate(value, currency, unit, excerpt)

    @staticmethod
    def _row_unit(row: tuple[Cell, ...], skip: set[int]) -> str | None:
        """A unit the row names in a cell of its own (a ``Unit`` column holding ``kg``)."""
        found: set[str] = set()
        for column, cell in enumerate(row):
            if column in skip or cell.number is not None or not cell.text:
                continue
            text = normalize(cell.text).removeprefix("per ").lstrip("/ ").strip()
            if text in UNIT_WORDS:
                found.add(UNIT_WORDS[text])
        return _single(found)

    # --- prose ----------------------------------------------------------------------------

    def _item_spans(self, line: str) -> list[tuple[int, int]]:
        folded, offsets = _normalized_with_offsets(line)
        return [
            (offsets[m.start()], offsets[m.end() - 1] + 1)
            for m in self._item_pattern.finditer(folded)
        ]

    def _prose_header(self, block: Block, index: int, mark: str | None) -> str | None:
        """The nearest prose line above ``index`` without values, if it is prose."""
        position = index - 1
        while position >= 0:
            line = block[position]
            if not isinstance(line, str):
                return None
            if not self._has_values(line, mark):
                return line
            position -= 1
        return None

    def _from_prose(
        self, block: Block, index: int, line: str, mark: str | None
    ) -> _Candidate | None:
        spans = self._item_spans(line)
        if not spans:
            return None
        rest = line
        for start, end in reversed(spans):
            rest = rest[:start] + " | " + rest[end:]
        tokens = find_numbers(rest, mark)
        values = [t for t in tokens if not t.label]
        without_numbers = rest
        for token in reversed(tokens):
            without_numbers = without_numbers[: token.start] + " " + without_numbers[token.end :]
        label_words = [w for w in words(without_numbers) if not _DIGITS.search(w)]
        if any(w not in _LABEL_WORDS for w in label_words):
            return None
        if any(_DIGITS.search(w) for w in words(without_numbers)):
            return None
        if not values:
            return None
        excerpt = _excerpt(line)
        header = ""
        if self.has_measure:
            own = " ".join(label_words)
            priced = any(t.currency for t in values) or bool(currencies_in(without_numbers))
            names_a_quantity = any(
                w not in _UNIT_KEYS and any(w in group for group in SYNONYM_GROUPS)
                for w in label_words
            )
            if names_a_quantity or (
                priced and all(w in MONETARY_WORDS for w in self.quantity_words)
            ):
                if not self._measure_named(own, own, priced=priced):
                    return None
            else:
                found = self._prose_header(block, index, mark)
                if (
                    found is None
                    or not self._measure_named(found, own)
                    or not self._names_quantity_once(found)
                ):
                    return None
                header = found
        if len(values) > 1:
            return _Candidate(None, None, None, excerpt, several=True)
        token = values[0]
        currency = (
            token.currency
            or _single(currencies_in(without_numbers))
            or _single(currencies_in(header))
        )
        unit = token.unit or _single(units_in(without_numbers)) or _single(units_in(header))
        return _Candidate(token.value, currency, unit, excerpt)

    # --- the document ---------------------------------------------------------------------

    def extract_text(self, text: str) -> Extraction:
        """The item's value in a document's extracted text (pdf, docx, txt, md)."""
        blocks, mark = text_blocks(text)
        return self.extract_blocks(blocks, mark)

    def extract_blocks(self, blocks: Sequence[Block], mark: str | None) -> Extraction:
        """The item's value in a document given as blocks (see the module docstring)."""
        candidates: list[_Candidate] = []
        for block in blocks:
            for index, line in enumerate(block):
                if isinstance(line, str):
                    candidate = self._from_prose(block, index, line, mark)
                elif any(self._is_item_cell(cell) for cell in line):
                    candidate = self._from_row(block, index, line, mark)
                else:
                    continue
                if candidate is None:
                    continue
                candidates.append(candidate)
                if len(candidates) > self.max_matches:
                    return Extraction(AMBIGUOUS)
        return self._decide(candidates)

    @staticmethod
    def _decide(candidates: list[_Candidate]) -> Extraction:
        if not candidates:
            return Extraction(NOT_FOUND)
        if len({c.key() for c in candidates}) > 1:
            return Extraction(AMBIGUOUS)
        only = candidates[0]
        if only.several:
            return Extraction(AMBIGUOUS)
        if only.value is None:
            return Extraction(AMBIGUOUS_NUMBER)
        return Extraction(USED, only.value, only.currency, only.unit, only.excerpt)
