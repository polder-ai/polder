"""Numbers in document text and spreadsheet cells, as ``Decimal``: notation, currencies, units.

Nothing here ever computes with a ``float``. Text is read from its digits into ``Decimal``; a
spreadsheet cell's float is turned into the shortest decimal that gives it back
(:func:`from_cell`), so ``0.214`` stays ``0.214``.

Text notation, per document::

    1234   0,214   0.214   12,5   1234,567           one reading from the shape alone
    1.234,56   1,234.56   1.234.567                  both marks, or a repeated one: grouping
    1 234,56                                         a no-break space (U+00A0, U+202F) groups
    1.234   1,234                                    ambiguous: the document's notation decides

The notation of a document (:func:`decimal_mark`) is the decimal mark its unambiguous numbers
show. When they disagree, or none shows one, the notation stays undecided and an ambiguous
number has no value: the row matcher then excludes the document (``ambiguous_number``) rather
than guess between 1.234 and 1234.

A spreadsheet's number cells are not text: their value is the number itself, always with a
dot (:func:`from_cell`), and the number format adds the currency, the decimals shown, and a
percent sign (:func:`format_currency`, :func:`format_decimals`, :func:`format_is_percent`).

A number is not read inside a word (``A2``, ``P3``) or a date (``28-01-2010``, ``28.01.2010``).
Numbers right after a period word ("period 3", "week 12") are labels
(:attr:`NumberToken.label`), never values.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Context, Decimal, InvalidOperation
from typing import Final

from polder_agent_filesystem.projects.calculation.vocabulary import (
    CURRENCY_SYMBOLS,
    CURRENCY_WORDS,
    PERIOD_WORDS,
    SHORT_UNITS,
    UNIT_WORDS,
)

#: A number: an optional sign, then digits with separators. Not inside a word, a date, a path,
#: or a version string; a letter may follow (``12kg``).
_NUMBER = re.compile(
    r"(?<![\w.,/\-\u2212+])"  # not inside a word, a date, a path
    r"([-+\u2212]?)"  # the sign
    r"(\d(?:[\d.,\u00a0\u202f]*\d)?)"  # digits and separators
    r"(?!\d|[.,/\-]\d)"  # not the start of a date or a version string
)
_SPACE_GROUPED = re.compile(r"\d{1,3}(?:[\u00a0\u202f]\d{3})+(?:[.,]\d+)?")

_SYMBOLS = "".join(re.escape(s) for s in CURRENCY_SYMBOLS)
_CURRENCY_WORDS = "|".join(sorted(CURRENCY_WORDS, key=len, reverse=True))
_CURRENCY_BEFORE = re.compile(
    rf"(?:([{_SYMBOLS}])|(?<![^\W\d_])({_CURRENCY_WORDS})\.?)\s*$", re.IGNORECASE
)
_CURRENCY_AFTER = re.compile(
    rf"^\s*(?:([{_SYMBOLS}])|({_CURRENCY_WORDS})(?![^\W_]))", re.IGNORECASE
)
_CURRENCY_ANY = re.compile(
    rf"([{_SYMBOLS}])|(?<![^\W_])({_CURRENCY_WORDS})(?![^\W_])", re.IGNORECASE
)
_UNITS = "|".join(re.escape(u) for u in sorted(UNIT_WORDS, key=len, reverse=True))
_UNIT_AFTER = re.compile(
    rf"^\s*(?:[{_SYMBOLS}]|(?:{_CURRENCY_WORDS})(?![^\W_]))?\s*(?:/\s*|per\s+)?({_UNITS})(?![^\W_])",
    re.IGNORECASE,
)
_PERCENT_AFTER = re.compile(r"^\s*%")
_UNIT_MARKED = re.compile(rf"(?:/\s*|(?<![^\W_])per\s+|\(\s*)({_UNITS})(?![^\W_])", re.IGNORECASE)
_UNIT_WORD = re.compile(rf"(?<![^\W_])({_UNITS})(?![^\W_])", re.IGNORECASE)
_LABEL_BEFORE = re.compile(r"([^\W\d_]+)\.?\s*[:#]?\s*$")
#: What may stand around the one number of a cell that is "a number": currencies, units, signs.
_CELL_DECORATION = re.compile(
    rf"[{_SYMBOLS}%()/\s]|(?<![^\W_])(?:{_CURRENCY_WORDS}|{_UNITS}|per)(?![^\W_])",
    re.IGNORECASE,
)

#: Number formats: a currency in ``[$EUR]`` or ``[$€-413]``, or in quotes, or a bare symbol.
_FORMAT_LOCALE_CURRENCY = re.compile(r"\[\$([^\]-]*)(?:-[0-9A-Fa-f]+)?\]")
_FORMAT_QUOTED = re.compile(r'"([^"]*)"')
_FORMAT_DECIMALS = re.compile(r"\.([0#?]+)")
_ISO_CODE = re.compile(r"[A-Z]{3}")

#: Turns English grouping and decimal marks into Dutch ones.
_SWAP_MARKS: Final = str.maketrans(",.", ".,")

#: Window around a number in which a currency or unit still belongs to it.
_WINDOW = 16

#: Significant digits a spreadsheet float always keeps (an IEEE 754 double keeps 15).
FLOAT_DIGITS: Final = 15

#: Decimal marks.
DOT: Final = "."
COMMA: Final = ","


class Ambiguous:
    """A number that reads as two values (``1.234``) in a document without a notation."""

    __slots__ = ()

    def __repr__(self) -> str:
        return "AMBIGUOUS"


#: The one :class:`Ambiguous` value.
AMBIGUOUS: Final = Ambiguous()


@dataclass(frozen=True)
class NumberToken:
    """One number found in a text.

    ``value`` is None when the number is ambiguous (see the module docstring); ``currency``
    and ``unit`` come from the text right around it; ``label`` is true right after a period
    word.
    """

    start: int
    end: int
    value: Decimal | None
    currency: str | None = None
    unit: str | None = None
    label: bool = False

    @property
    def ambiguous(self) -> bool:
        return self.value is None


def _other(mark: str) -> str:
    return COMMA if mark == DOT else DOT


def read_digits(body: str, mark: str | None) -> Decimal | Ambiguous | None:
    """The value of the digits and separators in ``body``, without a sign.

    ``mark`` is the document's decimal mark (``"."``, ``","`` or None, see
    :func:`decimal_mark`). Returns :data:`AMBIGUOUS` when only that mark could tell, and None
    when ``body`` is no number at all (``1.2.3``, ``12,34,5``).
    """
    if "\u00a0" in body or "\u202f" in body:
        if not _SPACE_GROUPED.fullmatch(body):
            return None
        plain = body.replace("\u00a0", "").replace("\u202f", "")
        return Decimal(plain.replace(",", "."))
    dots, commas = body.count(DOT), body.count(COMMA)
    if not dots and not commas:
        return Decimal(body)
    if dots and commas:
        decimal = DOT if body.rfind(DOT) > body.rfind(COMMA) else COMMA
        grouping = _other(decimal)
        if body.count(decimal) != 1:
            return None
        pattern = rf"\d{{1,3}}(?:{re.escape(grouping)}\d{{3}})+{re.escape(decimal)}\d+"
        if not re.fullmatch(pattern, body):
            return None
        return Decimal(body.replace(grouping, "").replace(decimal, "."))
    separator = DOT if dots else COMMA
    if body.count(separator) > 1:
        if not re.fullmatch(rf"\d{{1,3}}(?:{re.escape(separator)}\d{{3}})+", body):
            return None
        return Decimal(body.replace(separator, ""))
    whole, fraction = body.split(separator)
    if len(fraction) != 3 or whole.startswith("0") or len(whole) > 3:
        return Decimal(f"{whole}.{fraction}")
    if mark == separator:
        return Decimal(f"{whole}.{fraction}")
    if mark == _other(separator):
        return Decimal(whole + fraction)
    return AMBIGUOUS


def notation_of(body: str) -> str | None:
    """The decimal mark ``body`` shows by its shape alone; None when it shows none.

    Only a valid number counts: ``28.01.2010`` or ``1.2.3`` shows nothing.
    """
    if read_digits(body, None) is None:
        return None
    if "\u00a0" in body or "\u202f" in body:
        return COMMA if COMMA in body else (DOT if DOT in body else None)
    dots, commas = body.count(DOT), body.count(COMMA)
    if dots and commas:
        return DOT if body.rfind(DOT) > body.rfind(COMMA) else COMMA
    if dots + commas == 0:
        return None
    separator = DOT if dots else COMMA
    if dots + commas > 1:
        return _other(separator)  # a repeated separator groups digits
    whole, fraction = body.split(separator)
    if len(fraction) != 3 or whole.startswith("0") or len(whole) > 3:
        return separator
    return None


def decimal_mark(texts: list[str]) -> str | None:
    """The decimal mark every unambiguous number in ``texts`` shows; None when they disagree.

    None also when no number shows a mark. Unanimity, not a majority: a document in which one
    number reads Dutch and another English has no notation, so an ambiguous number in it is
    read neither way.
    """
    seen: set[str] = set()
    for text in texts:
        for match in _NUMBER.finditer(text):
            mark = notation_of(match.group(2))
            if mark is not None:
                seen.add(mark)
                if len(seen) > 1:
                    return None
    return next(iter(seen)) if seen else None


def _currency_code(symbol: str | None, word: str | None) -> str | None:
    if symbol:
        return CURRENCY_SYMBOLS.get(symbol)
    if word:
        return CURRENCY_WORDS.get(word.lower())
    return None


def _unit_code(word: str) -> str | None:
    return UNIT_WORDS.get(word.lower())


def currencies_in(text: str) -> set[str]:
    """The currencies ``text`` names (symbols and words), as ISO codes."""
    found: set[str] = set()
    for match in _CURRENCY_ANY.finditer(text):
        code = _currency_code(match.group(1), match.group(2))
        if code:
            found.add(code)
    return found


def units_in(text: str) -> set[str]:
    """The units a label names: after ``/`` or ``per``, in parentheses, or as a longer word."""
    found: set[str] = set()
    for match in _UNIT_MARKED.finditer(text):
        code = _unit_code(match.group(1))
        if code:
            found.add(code)
    for match in _UNIT_WORD.finditer(text):
        word = match.group(1)
        if word.lower() in SHORT_UNITS:
            continue
        code = _unit_code(word)
        if code:
            found.add(code)
    return found


def _token(text: str, start: int, end: int, value: Decimal | None) -> NumberToken:
    before = text[max(0, start - _WINDOW) : start]
    after = text[end : end + _WINDOW]
    currency = None
    found = _CURRENCY_BEFORE.search(before)
    if found:
        currency = _currency_code(found.group(1), found.group(2))
    if currency is None:
        found = _CURRENCY_AFTER.match(after)
        if found:
            currency = _currency_code(found.group(1), found.group(2))
    unit = None
    if _PERCENT_AFTER.match(after):
        unit = "%"
    else:
        found = _UNIT_AFTER.match(after)
        if found:
            unit = _unit_code(found.group(1))
    label_match = _LABEL_BEFORE.search(text[max(0, start - 24) : start])
    label = bool(label_match and label_match.group(1).lower() in PERIOD_WORDS)
    return NumberToken(start, end, value, currency, unit, label)


def find_numbers(text: str, mark: str | None) -> list[NumberToken]:
    """Every number in ``text`` (a line, or one cell), in order; ``mark`` is the notation."""
    tokens: list[NumberToken] = []
    for match in _NUMBER.finditer(text):
        read = read_digits(match.group(2), mark)
        if read is None:
            continue
        value: Decimal | None = None
        if isinstance(read, Decimal):
            value = -read if match.group(1) in ("-", "\u2212") else read
        tokens.append(_token(text, match.start(), match.end(), value))
    return tokens


def cell_number(text: str, mark: str | None) -> NumberToken | None:
    """The number of a text cell that holds one number and nothing else; None otherwise.

    Around the number only a currency, a unit, ``%``, ``/``, ``per`` and parentheses may stand:
    ``€ 0,214``, ``0,214 / kg`` and ``12 %`` are numbers; ``Period 3`` and ``2 x 0,5`` are not.
    """
    tokens = find_numbers(text, mark)
    if len(tokens) != 1 or tokens[0].label:
        return None
    token = tokens[0]
    rest = text[: token.start] + " " + text[token.end :]
    if _CELL_DECORATION.sub("", rest).strip(" -\u2212+.,:"):
        return None
    return token


def from_cell(value: float | int) -> Decimal:
    """A spreadsheet cell's number as the shortest ``Decimal`` that gives the same float.

    A value past :data:`FLOAT_DIGITS` significant digits is a float artifact of a formula
    (``0.30000000000000004``) and is rounded back to them (``0.3``).
    """
    if isinstance(value, int):
        return Decimal(value)
    result = Decimal(repr(value))
    if len(result.as_tuple().digits) > FLOAT_DIGITS:
        result = Context(prec=FLOAT_DIGITS, rounding=ROUND_HALF_UP).plus(result).normalize()
        if result == result.to_integral_value():
            result = result.quantize(Decimal(1))
    return result


def _positive_section(number_format: str) -> str:
    """The part of a number format for positive values (before the first ``;``)."""
    return (number_format or "").split(";", 1)[0]


def format_currency(number_format: str) -> str | None:
    """The currency a spreadsheet number format shows, as an ISO code; None for none or two."""
    section = _positive_section(number_format)
    found: set[str] = set()
    for pattern in (_FORMAT_LOCALE_CURRENCY, _FORMAT_QUOTED):
        for match in pattern.finditer(section):
            text = match.group(1).strip()
            if _ISO_CODE.fullmatch(text):
                found.add(text)
            found |= currencies_in(text)
    plain = _FORMAT_QUOTED.sub("", _FORMAT_LOCALE_CURRENCY.sub("", section))
    for symbol, code in CURRENCY_SYMBOLS.items():
        if symbol in plain:
            found.add(code)
    return next(iter(found)) if len(found) == 1 else None


def format_decimals(number_format: str) -> int | None:
    """How many decimals a spreadsheet number format shows; None for ``General``."""
    section = _FORMAT_QUOTED.sub(
        "", _FORMAT_LOCALE_CURRENCY.sub("", _positive_section(number_format))
    )
    if not section.strip() or section.strip().lower() == "general":
        return None
    match = _FORMAT_DECIMALS.search(section)
    return len(match.group(1)) if match else 0


def format_is_percent(number_format: str) -> bool:
    """True when a spreadsheet number format shows the value as a percentage."""
    return "%" in _FORMAT_QUOTED.sub("", _positive_section(number_format))


def exact(value: Decimal) -> str:
    """``value`` as a plain decimal string (never an exponent): ``0.214``, ``1234.5``."""
    text = format(value, "f")
    return "0" if text in ("-0", "+0") else text


def decimals_of(value: Decimal) -> int:
    """How many decimals ``value`` was written with (``0.214`` has 3, ``12`` has 0)."""
    exponent = value.as_tuple().exponent
    return -exponent if isinstance(exponent, int) and exponent < 0 else 0


def with_decimals(value: Decimal, decimals: int | None) -> Decimal:
    """``value`` written with at least ``decimals`` decimals (``0.21`` and 3 give ``0.210``).

    Only zeros are added, so the value stays the same; a value written with more keeps them.
    """
    if decimals is None or decimals <= decimals_of(value):
        return value
    try:
        return value.quantize(Decimal(1).scaleb(-decimals))
    except InvalidOperation:  # pragma: no cover - only past the context's precision
        return value


def display(value: Decimal, decimals: int, language: str, *, signed: bool = False) -> str:
    """``value`` rounded half-up to ``decimals``, grouped, in the notation of ``language``.

    English: ``1,234.56``; Dutch: ``1.234,56``. ``signed`` adds ``+`` to a positive value.
    """
    quantum = Decimal(1).scaleb(-decimals)
    rounded = value.quantize(quantum, rounding=ROUND_HALF_UP)
    if rounded == 0:
        rounded = abs(rounded)
    text = f"{rounded:,.{decimals}f}"
    if language == "nl":
        text = text.translate(_SWAP_MARKS)
    if signed and rounded > 0:
        text = "+" + text
    return text
