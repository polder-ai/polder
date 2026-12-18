"""Numbers in document text and spreadsheet cells, as ``Decimal``: notation, currencies, units.

Nothing here ever computes with a ``float``. Text is read from its digits into ``Decimal``; a
spreadsheet cell's float is turned into the shortest decimal that gives it back
(:func:`from_cell`), so ``0.214`` stays ``0.214``.

Text notation, per document::

    1234   0,214   0.214   12,5   1234,567           one reading from the shape alone
    1.234,56   1,234.56   1.234.567                  both marks, or a repeated one: grouping
    1 234,56                                         a no-break space (U+00A0, U+202F) groups
    1.234   1,234                                    ambiguous: other amounts decide
    1.234,-                                          a whole amount: the comma is the decimal mark

Only other amounts decide an ambiguous number (:func:`decimal_mark`): the numbers of the
document that carry a currency or end in ``,-`` (:func:`amount_marks`), and the numbers in the
column the value comes from (:func:`number_marks`). Opening hours ("8.30"), a version ("2.1")
or a size ("1.5 m") elsewhere say nothing about prices. When the amounts disagree, or none
shows a mark, the notation stays undecided and an ambiguous number has no value: the row
matcher then excludes the document (``ambiguous_number``) rather than guess between 1.234 and
1234.

A spreadsheet's number cells are not text: their value is the number itself, always with a
dot (:func:`from_cell`), and the number format adds the currency, the decimals shown, and a
percent sign (:func:`format_currency`, :func:`format_decimals`, :func:`format_is_percent`).

A number is not read inside a word (``A2``, ``P3``) or a date (``28-01-2010``, ``28.01.2010``).
Numbers right after a period word ("period 3", "week 12") are labels
(:attr:`NumberToken.label`), never values.

Negative numbers (:func:`find_numbers`): a minus attached to the number or to its currency
(``-500``, ``-€ 500``, ``€ -500``), a trailing minus (``500-``, accounting) and parentheses
(``(500)``, ``(1.234,50)``, ``€ (500)``) make a number negative. A minus set apart by a space
(``- 500``) at the start of a cell or line could be a dash or a sign, and two signs together
(``-(500)``) contradict each other: such a number is ambiguous (no value), never positive.
After a word, ``Wheat - 500`` is a dash between label and value. A minus set apart after the
value (``500 -``, ``500 EUR -``) is ambiguous too. The Dutch ``12,-`` is a whole amount, not a
negative. A number next to a parenthesis that is never closed or opened
(``500)``, ``(500``) may have lost half of a negative: it is ambiguous too.

An ``M`` right next to a currency (``€m``, ``M€``, ``EUR m``, ``€ 12m``) means millions
(:data:`MILLIONS_MARK`) and is never read as meters; ``(m)``, ``per m`` and ``€/m`` are meters.

A number other than 1 after ``per`` or ``/`` ("per 100 kg", "€/1.000") is a price basis
(:func:`price_bases`): the figure is not the price of one unit. A date ("per 15 March") is not.
A unit after ``per`` or ``/`` alone ("per kg", "€/ton") is what a value is given per
(:func:`per_units`), not a quantity.
"""

from __future__ import annotations

import re
from bisect import bisect_left
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Context, Decimal, InvalidOperation
from typing import Final

from polder_agent_filesystem.projects.calculation.vocabulary import (
    CURRENCY_SYMBOLS,
    CURRENCY_WORDS,
    MONETARY_WORDS,
    MONTH_WORDS,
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
    r"(?!\d|[.,/\-\u2212]\d)"  # not the start of a date or a version string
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
#: The ",-" of a whole amount ("1.250,-"), which shows that the comma is the decimal mark.
_WHOLE_AMOUNT = re.compile(r",(?:-{1,2}|[\u2013\u2014])(?!\w)")
#: A number right after a currency: the currency is that number's ("1.5 € 20").
_AMOUNT_NEXT = re.compile(r"\.?\s*[(\-\u2212]?\s*\d")
#: The end of a number right before a currency ("15,00 EUR", "12,- EUR", "(5) EUR").
_AMOUNT_ENDS = re.compile(r"\d(?:,(?:-{1,2}|[\u2013\u2014]))?[\s)]*$")
#: "M" (or "MM") for millions: right after a currency, with or without an amount between
#: ("€m", "EUR 12 M"), or right before one ("M€", "12m EUR"). Not after "per" or "/".
MILLIONS_MARK: Final = re.compile(
    rf"(?:[{_SYMBOLS}]|(?<![^\W\d_])(?:{_CURRENCY_WORDS}))"
    r"\s?(?:[-\u2212]?\d[\d.,\u00a0\u202f]*\s?)?(?P<after>mm?)(?![^\W_])"
    r"|(?<![^\W\d_])(?<!/)(?<!/ )(?<!per )(?P<before>mm?)"
    rf"\s?(?:[{_SYMBOLS}]|(?:{_CURRENCY_WORDS})(?![^\W_]))",
    re.IGNORECASE,
)
_UNIT_MARKED = re.compile(rf"(?:/\s*|(?<![^\W_])per\s+|\(\s*)({_UNITS})(?![^\W_])", re.IGNORECASE)
#: A unit after "per" or "/": what a price is given per ("per kg", "/ton", "€/kg").
_UNIT_PER = re.compile(rf"(?:/\s*|(?<![^\W_])per\s+)({_UNITS})(?![^\W_])", re.IGNORECASE)
_UNIT_WORD = re.compile(rf"(?<![^\W_])({_UNITS})(?![^\W_])", re.IGNORECASE)
_LABEL_BEFORE = re.compile(r"([^\W\d_]+)\.?\s*[:#]?\s*$")
#: A number after "per" or "/": "per 100", "/ 1.000", "per € 100".
_BASIS = re.compile(
    rf"(?:(?<![^\W_])per(?![^\W\d_])|(?P<slash>/))\s*"
    rf"(?:(?:[{_SYMBOLS}]|(?:{_CURRENCY_WORDS})(?![^\W\d_]))\s*)?"
    r"(?P<number>\d{1,3}(?:[.,\u00a0\u202f ]\d{3}(?!\d))+(?:[.,]\d+)?|\d+(?:[.,]\d+)?)",
    re.IGNORECASE,
)
_ONE = re.compile(r"0*1(?:[.,]0{1,2})?")
#: A quantity with its unit: "100 kg", "500g", "1.000 stuks".
_QUANTITY = re.compile(
    r"(?<![\w.,])"
    r"(?P<number>\d{1,3}(?:[.,\u00a0\u202f ]\d{3}(?!\d))+(?:[.,]\d+)?|\d+(?:[.,]\d+)?)"
    rf"\s*(?:{_UNITS})(?![^\W_])",
    re.IGNORECASE,
)
_QUANTITY_PREFIX = re.compile(r"(?:per(?![^\W\d_])|/)?\s*", re.IGNORECASE)
#: A count with at most one word after it, known as a unit or not: "100", "100 zakken".
_COUNT = re.compile(
    r"(?:per(?![^\W\d_])|/)?\s*"
    r"(?P<number>\d{1,3}(?:[.,\u00a0\u202f ]\d{3}(?!\d))+(?:[.,]\d+)?|\d+(?:[.,]\d+)?)"
    r"(?:\s*[^\W\d_]+\.?)?",
    re.IGNORECASE,
)
_YEAR = re.compile(r"(?:19|20)\d\d")
_DATE_REST = re.compile(r"[.\-/]\d")
_MONTH_REST = re.compile(rf"\s*(?:{'|'.join(MONTH_WORDS)})(?![^\W\d_])", re.IGNORECASE)
_UNIT_NEXT = re.compile(rf"\s*(?:{_UNITS})(?![^\W_])", re.IGNORECASE)
#: "per ton" or "/kg" right after a number, which makes it a value: "250 per ton".
_PER_UNIT_NEXT = re.compile(rf"\s*(?:/|per(?![^\W_]))\s*(?:{_UNITS})(?![^\W_])", re.IGNORECASE)
#: What stands before the "/" of a price basis without a unit: "€/100", "Prijs/100".
_PRICE_BEFORE = re.compile(
    rf"(?:[{_SYMBOLS}]|(?<![^\W_])(?:{_CURRENCY_WORDS}|{_UNITS}|{'|'.join(MONETARY_WORDS)}))"
    r"\s*\)?\s*$",
    re.IGNORECASE,
)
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

#: Minus signs.
_MINUS: Final = "-\u2212"
#: Text between a sign or parenthesis and its number: white space and a currency.
_CURRENCY_GAP = re.compile(
    rf"\s*(?:(?:[{_SYMBOLS}]|(?<![^\W\d_])(?:{_CURRENCY_WORDS})(?![^\W_]))\.?\s*)?",
    re.IGNORECASE,
)
_GAP_BEFORE = re.compile(
    rf"\s*(?:(?:[{_SYMBOLS}]|(?<![^\W\d_])(?:{_CURRENCY_WORDS})(?![^\W_]))\.?\s*)?$",
    re.IGNORECASE,
)

#: A minus set apart after a value: "500 -", "500 EUR -", "500 EUR-".
_DECORATION_AFTER = rf"(?:[{_SYMBOLS}%/]|(?:{_CURRENCY_WORDS}|{_UNITS}|per)(?![^\W_]))"
_DETACHED_MINUS = re.compile(
    rf"(?:(?:\s*{_DECORATION_AFTER})+\s*|\s+)"
    r"[-\u2212\u2013\u2014]\s*(?=$|[);|])",
    re.IGNORECASE,
)
#: Characters before a number in which its sign can stand (a run of white space counts as one).
_SIGN_WINDOW: Final = 32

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


def number_marks(texts: Iterable[str]) -> frozenset[str]:
    """The decimal marks the unambiguous numbers in ``texts`` show.

    For texts whose numbers are all amounts like the one to read: the column it comes from.
    """
    found = (notation_of(m.group(2)) for text in texts for m in _NUMBER.finditer(text))
    return frozenset(mark for mark in found if mark is not None)


def _is_whole_amount(text: str, match: re.Match[str]) -> bool:
    """True for a number written as a whole amount, ``1.250,-``."""
    return COMMA not in match.group(2) and _WHOLE_AMOUNT.match(text, match.end()) is not None


def _has_own_currency(text: str, match: re.Match[str]) -> bool:
    """True when a currency stands before the number, or after it and before no other number."""
    start, end = match.span()
    before = re.sub(r"[\s(\-\u2212]+$", "", text[max(0, start - _WINDOW) : start])
    if _CURRENCY_BEFORE.search(before):
        return True
    after = text[end : end + _WINDOW]
    found = _CURRENCY_AFTER.match(after)
    return found is not None and _AMOUNT_NEXT.match(after, found.end()) is None


def _currency_between_numbers(text: str, match: re.Match[str]) -> bool:
    """True when the currency right before the number comes right after another number.

    In "15,00 EUR 8.30" the currency may end the first amount as well as start the second:
    neither number is then known to be an amount.
    """
    start = match.start()
    offset = max(0, start - _WINDOW)
    before = re.sub(r"[\s(\-\u2212]+$", "", text[offset:start])
    found = _CURRENCY_BEFORE.search(before)
    return found is not None and _AMOUNT_ENDS.search(text, 0, offset + found.start()) is not None


def amount_marks(texts: Iterable[str]) -> frozenset[str]:
    """The decimal marks the amounts in ``texts`` show: ``€ 12,50``, ``1.250,-``.

    Each text is one cell or line. A number without a currency (a time, a version, a size)
    is no amount and shows nothing; nor does a number whose currency has another number
    right before it ("15,00 EUR 8.30 uur"), for that currency may be the other number's.
    """
    seen: set[str] = set()
    for text in texts:
        for match in _NUMBER.finditer(text):
            if _is_whole_amount(text, match):
                seen.add(COMMA)
                continue
            mark = notation_of(match.group(2))
            if (
                mark is not None
                and _has_own_currency(text, match)
                and not _currency_between_numbers(text, match)
            ):
                seen.add(mark)
    return frozenset(seen)


def decimal_mark(marks: frozenset[str]) -> str | None:
    """The one decimal mark in ``marks``; None when there is none, or both.

    Unanimity, not a majority: when one amount reads Dutch and another English, an ambiguous
    number is read neither way.
    """
    return next(iter(marks)) if len(marks) == 1 else None


def price_bases(text: str) -> list[tuple[int, int]]:
    """Where ``text`` gives a price basis: the numbers other than 1 after ``per`` or ``/``.

    "per 100 kg", "per 1.000 stuks", "€/100". Not a date ("per 15 March", "per 01-03-2026",
    "per 2026"), an ordinal, or a "/" inside a code ("KS/200").
    """
    found: list[tuple[int, int]] = []
    for match in _BASIS.finditer(text):
        number, end = match.group("number"), match.end("number")
        if _ONE.fullmatch(number) or _DATE_REST.match(text, end):
            continue
        if not _UNIT_NEXT.match(text, end):
            if text[end : end + 1].isalpha() or _MONTH_REST.match(text, end):
                continue
            if _YEAR.fullmatch(number):
                continue
            before = text[max(0, match.start() - _WINDOW) : match.start()]
            if match.group("slash") and not _PRICE_BEFORE.search(before):
                continue
        found.append(match.span("number"))
    return found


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


def _without_millions(text: str) -> str:
    """``text`` with every "M" that means millions blanked out, at the same length."""
    chars = list(text)
    for match in MILLIONS_MARK.finditer(text):
        group = "after" if match.group("after") else "before"
        for index in range(*match.span(group)):
            chars[index] = "\0"
    return "".join(chars)


def marked_units(text: str) -> set[str]:
    """The units ``text`` gives something in: after ``/`` or ``per``, or in parentheses."""
    matches = _UNIT_MARKED.finditer(_without_millions(text))
    return {code for m in matches if (code := _unit_code(m.group(1)))}


def per_units(text: str) -> set[str]:
    """The units ``text`` gives something per: after ``/`` or ``per`` ("Prijs per kg", "€/ton").

    A unit in parentheses ("Gewicht (kg)") or right after a number ("12,5 kg") is not one.
    """
    matches = _UNIT_PER.finditer(_without_millions(text))
    return {code for m in matches if (code := _unit_code(m.group(1)))}


def units_in(text: str) -> set[str]:
    """The units a label names: after ``/`` or ``per``, in parentheses, or as a longer word."""
    found = marked_units(text)
    for match in _UNIT_WORD.finditer(_without_millions(text)):
        word = match.group(1)
        if word.lower() in SHORT_UNITS:
            continue
        code = _unit_code(word)
        if code:
            found.add(code)
    return found


def _token(text: str, unit_text: str, start: int, end: int, value: Decimal | None) -> NumberToken:
    """The token at ``start:end``; ``unit_text`` is ``text`` without its millions marks."""
    # A sign or an opening parenthesis between the currency and the number: "€ (500)".
    before = re.sub(r"[\s(\-\u2212]+$", "", text[max(0, start - _WINDOW) : start])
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
        found = _UNIT_AFTER.match(unit_text[end : end + _WINDOW])
        if found:
            unit = _unit_code(found.group(1))
    label_match = _LABEL_BEFORE.search(text[max(0, start - 24) : start])
    label = bool(label_match and label_match.group(1).lower() in PERIOD_WORDS)
    return NumberToken(start, end, value, currency, unit, label)


def _unpaired_parentheses(text: str) -> tuple[list[int], list[int]]:
    """The positions of every "(" never closed, and of every ")" never opened, in order."""
    opened: list[int] = []
    unopened: list[int] = []
    for index, char in enumerate(text):
        if char == "(":
            opened.append(index)
        elif char == ")":
            if opened:
                opened.pop()
            else:
                unopened.append(index)
    return opened, unopened


def _unbalanced(text: str, match: re.Match[str], unpaired: tuple[list[int], list[int]]) -> bool:
    """True when the number stands next to a parenthesis without a partner.

    That is an unclosed "(" before it, or an unopened ")" after it, with no other digit
    between: "(500", "500)", "(\u20ac 500".
    """
    opened, unopened = unpaired
    before = bisect_left(opened, match.start()) - 1
    if before >= 0:
        position = match.start() - 1
        while position > opened[before] and not text[position].isdigit():
            position -= 1
        if position == opened[before]:
            return True
    after = bisect_left(unopened, match.end())
    if after < len(unopened):
        position = match.end()
        while position < unopened[after] and not text[position].isdigit():
            position += 1
        return position == unopened[after]
    return False


def _before(text: str, end: int) -> str:
    """The last :data:`_SIGN_WINDOW` characters before ``end``, runs of white space as one.

    Looking no further back keeps reading a long line linear.
    """
    found: list[str] = []
    position = end - 1
    while position >= 0 and len(found) < _SIGN_WINDOW:
        if not text[position].isspace():
            found.append(text[position])
        elif not found or found[-1] != " ":
            found.append(" ")
        position -= 1
    return "".join(reversed(found))


def _sign(text: str, match: re.Match[str], unpaired: tuple[list[int], list[int]]) -> int | None:
    """-1 or 1 for the number ``match`` in ``text``; None when the sign is unclear.

    See the module docstring: an attached minus, a minus before the currency, a trailing
    minus and parentheses are negative; a minus set apart by a space (before or after), two
    signs, or half a pair of parentheses, unclear.
    """
    if _unbalanced(text, match, unpaired):
        return None
    negative = 0
    unclear = _DETACHED_MINUS.match(text, match.end()) is not None  # "500 -"
    if match.group(1) and match.group(1) in _MINUS:
        negative += 1
    end = match.end()
    if text[end : end + 1] in tuple(_MINUS) and not text[end + 1 : end + 2].isalnum():
        negative += 1  # "500-"

    def strip_gap(before: str) -> tuple[str, str]:
        gap = _GAP_BEFORE.search(before)
        return (before[: gap.start()], before[gap.start() :]) if gap else (before, "")

    rest, between = strip_gap(_before(text, match.start()))
    gap = _CURRENCY_GAP.match(text, end)
    if rest.endswith("(") and text.startswith(")", gap.end() if gap else end):
        negative += 1  # "(500)", "€ (500)", "(€ 500)"
        rest, between = strip_gap(rest[:-1])
    if rest.endswith(tuple(_MINUS)):
        word_before = rest[:-1].rstrip()
        if not between or not between[0].isspace():
            negative += 1  # "-500", "-€ 500", "-(500)"
        elif word_before and (word_before[-1].isalnum() or word_before[-1] in ")%"):
            pass  # "Wheat - 500": a dash between a label and its value
        else:
            unclear = True  # "- 500": a dash or a sign
    if unclear or negative > 1:
        return None
    return -1 if negative else 1


def find_numbers(text: str, mark: str | None) -> list[NumberToken]:
    """Every number in ``text`` (a line, or one cell), in order; ``mark`` is the notation.

    A whole amount (``1.250,-``) shows its own notation. A number whose sign is unclear (see
    the module docstring) has no value, like an ambiguous one.
    """
    tokens: list[NumberToken] = []
    unpaired = _unpaired_parentheses(text)
    unit_text = _without_millions(text)
    for match in _NUMBER.finditer(text):
        own = COMMA if _is_whole_amount(text, match) else mark
        read = read_digits(match.group(2), own)
        if read is None:
            continue
        value: Decimal | None = None
        if isinstance(read, Decimal):
            sign = _sign(text, match, unpaired)
            if sign is not None:
                value = -read if sign < 0 else read
        tokens.append(_token(text, unit_text, match.start(), match.end(), value))
    return tokens


def has_quantity(text: str) -> bool:
    """True when ``text`` names a quantity other than 1 with a unit: "Bag 25 kg"."""
    return any(not _ONE.fullmatch(m.group("number")) for m in _QUANTITY.finditer(text))


def is_quantity(text: str) -> bool:
    """True when ``text`` is such a quantity and nothing else: "100 kg", "per 500 g"."""
    text = text.strip().rstrip(".")
    prefix = _QUANTITY_PREFIX.match(text)
    found = _QUANTITY.fullmatch(text, prefix.end() if prefix else 0)
    return found is not None and not _ONE.fullmatch(found.group("number"))


def is_count(text: str) -> bool:
    """True when ``text`` is a number other than 1, alone or with one word after it.

    "100", "1.000 st", "100 zakken", "per 100": in a unit column, a price basis whether or
    not its word is a known unit. "1", "1 kg" and "kg" are not.
    """
    found = _COUNT.fullmatch(text.strip().rstrip("."))
    return found is not None and not _ONE.fullmatch(found.group("number"))


def states_value(text: str) -> bool:
    """True when a line gives a figure of its own, so it is no title.

    A number with a currency, at the end of the line ("price per ton 250"), or before a unit
    ("250 per ton"). Not a year, a period number, or the number after ``per``.
    """
    if any(_has_own_currency(text, m) for m in _NUMBER.finditer(text)):
        return True
    after_per = {m.start("number") for m in _BASIS.finditer(text)}
    for token in find_numbers(text, None):
        if token.label or token.start in after_per:
            continue
        if _YEAR.fullmatch(text[token.start : token.end]):
            continue
        if not text[token.end :].strip(" .;:)") or _PER_UNIT_NEXT.match(text, token.end):
            return True
    return False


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


#: Literal text in a number format that shows thousands or millions: ``0.0"k"``.
_FORMAT_SCALE_WORDS: Final = frozenset(
    {"k", "m", "mn", "mln", "mio", "bn", "mrd", "t", "thousand", "duizend", "million", "miljoen"}
)
#: Commas after the last digit placeholder divide by 1,000 each: ``#,##0,`` and ``0.0,,``.
_FORMAT_SCALE_COMMAS = re.compile(r"[0#?](?:\.[0#?]*)?,+(?![0#?,])")


def format_is_scaled(number_format: str) -> bool:
    """True when a number format shows the value in thousands or millions (see above)."""
    section = _positive_section(number_format)
    for match in _FORMAT_QUOTED.finditer(section):
        if match.group(1).strip().lower().strip(".") in _FORMAT_SCALE_WORDS:
            return True
    plain = re.sub(r"\[[^\]]*\]", "", _FORMAT_QUOTED.sub("", section))
    plain = re.sub(r"\\.", "", plain)
    return bool(_FORMAT_SCALE_COMMAS.search(plain))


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
