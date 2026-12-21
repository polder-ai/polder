"""Which documents a calculation question selects by their periods (#353, ADR 0023).

A question may limit a calculation to some periods: "in March", "in Q3 2026", "in 2025",
"from March to June", "in the first six periods", "the last two lists", "except the first",
"period 3 to 5". :func:`period_selection` reads that from the question by rules, in English
and Dutch, without a model; :func:`select` then says for each document whether it is in the
selection, out of it, or cannot be told.

Reading the question
--------------------

The question is read without the item (as whole words), and without the span "from the first
period to the last", which covers every period. What it can say:

- calendar periods: month names in full ("march", "maart"; "may" only after "in", "from",
  "to" and the like, or before a year), quarters ("q3", "kw3", "quarter 3", "third quarter",
  "derde kwartaal"), and years ("2026"); a month or quarter takes the year written after it
  ("March 2026", "Q3 of 2026"), or the one year the question names elsewhere;
- positions in the order of the periods: "the first six periods", "de laatste twee
  prijslijsten", "the latest list", and after "except" / "behalve" also a bare "the first";
- period numbers: "period 3", "periode drie", "week 12", "P3";
- ranges, inclusive: "from March to June", "March through June", "maart t/m juni",
  "van maart tot en met juni", "between March and June", "period 3 to 5", "2024-2026";
  a bare "tot" or "until" may or may not include its end, so it is not read as a range;
- unions: "March and April", "Q1 or Q3";
- one exclusion: "except March", "behalve de eerste twee", "all lists but the last".

When the question names a period and something else that may narrow it, which these rules do
not read ("since", "the summer", "the first half", "the past three months", a period and an
exclusion together, a month name abbreviated, a date such as "2026-03"), the result is
:data:`UNRESOLVED`: the calculation asks back instead of guessing (#460). A wrong figure is
worse than a refusal.

Telling a document's period
---------------------------

The agent never knows a document's name (ADR 0017). The gateway sends, per document, the key
it reads from the name for the order of the periods (``apps/api/src/chat/calculation-order.ts``):
a ``date`` (year, month, day or 0), or a period word with a number and a year when the name
holds one (``period:year``, ``week:none``, ``quarter:year``, ``month:none``). :func:`select`
compares the months a document may cover with the months asked for:

- a date covers its month, a quarter its three months, a month key its month; a period or
  week with a year lies somewhere in that year, and without a year anywhere;
- all of a document's months inside the selection: in; none of them: out; some, or a document
  without a year when the selection names one: cannot be told.

Positions need the documents in one order of periods (``ordered``); without it no document's
position can be told. Period numbers need a key of the same word ("period 3" and the name
"P3"). A document without a key cannot be told for any selection.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from typing import Final

from polder_agent_filesystem.projects.calculation.rows import words
from polder_agent_filesystem.projects.calculation.vocabulary import (
    DOCUMENT_NOUNS,
    NUMBER_WORDS,
    TIME_NOUNS,
)

#: :func:`period_selection`: the question names periods these rules cannot read for sure.
UNRESOLVED: Final = "unresolved"

#: What :func:`select` says of one document.
IN: Final = "in"
OUT: Final = "out"
UNKNOWN: Final = "unknown"

#: Selection kinds.
KIND_MONTHS: Final = "months"
KIND_FIRST: Final = "first"
KIND_LAST: Final = "last"
KIND_NUMBERS: Final = "numbers"

#: Key kinds the gateway sends (calculation-order.ts ``periodKey``).
KEY_DATE: Final = "date"
KEY_NOUNS: Final = frozenset({"period", "week", "quarter", "month"})

_MONTHS: Final[dict[str, int]] = {
    # en
    "january": 1,
    "february": 2,
    "march": 3,
    "april": 4,
    "may": 5,
    "june": 6,
    "july": 7,
    "august": 8,
    "september": 9,
    "october": 10,
    "november": 11,
    "december": 12,
    # nl
    "januari": 1,
    "februari": 2,
    "maart": 3,
    "mei": 5,
    "juni": 6,
    "juli": 7,
    "augustus": 8,
    "oktober": 10,
}
#: "may" is a month only after one of these words, or before a year ("what may it be" is not).
_MAY_BEFORE: Final = frozenset(
    {"in", "of", "from", "to", "through", "thru", "and", "or", "between", "except", "during"}
)
_QUARTER_NOUNS: Final = frozenset({"quarter", "kwartaal"})
_QUARTER_ORDINALS: Final[dict[str, int]] = {
    "first": 1,
    "second": 2,
    "third": 3,
    "fourth": 4,
    "eerste": 1,
    "tweede": 2,
    "derde": 3,
    "vierde": 4,
}
_QUARTER_TOKEN = re.compile(r"(?:q|kw)([1-4])")
_ORDINAL_DIGIT = re.compile(r"([1-4])(?:st|nd|rd|th|e|de|ste)")
#: Words that number a period ("period 3", "week 12"), and the key word they match.
_NUMBER_NOUNS: Final[dict[str, str]] = {
    "period": "period",
    "periods": "period",
    "periode": "period",
    "periodes": "period",
    "perioden": "period",
    "week": "week",
    "weeks": "week",
    "weken": "week",
    "wk": "week",
}
_NUMBER_TOKEN = re.compile(r"(p|wk)(\d{1,3})")
_FIRST: Final = frozenset({"first", "eerste"})
_LAST: Final = frozenset({"last", "latest", "laatste"})
_EXCEPT: Final = frozenset(
    {
        "except",
        "excluding",
        "exclude",
        "without",
        "but",
        "behalve",
        "zonder",
        "uitgezonderd",
        "exclusief",
        "excl",
    }
)
_ONLY: Final = frozenset({"only", "alleen", "enkel"})
_UNION: Final = frozenset({"and", "or", "en", "of"})
_FROM: Final = frozenset({"from", "van"})
_BETWEEN: Final = frozenset({"between", "tussen"})
_BETWEEN_AND: Final = frozenset({"and", "en"})
_ARTICLES: Final = frozenset({"the", "de", "het"})
_YEAR_LINK: Final = frozenset({"of", "in", "van"})
#: Inclusive range words, as word sequences ("t/m" is two words). Not "tot" or "until".
_RANGE_TO: Final[tuple[tuple[str, ...], ...]] = (
    ("tot", "en", "met"),
    ("t", "m"),
    ("tm",),
    ("to",),
    ("through",),
    ("thru",),
)
_NOUN_MODIFIERS: Final = frozenset({"price", "prijs"})
_BOTH: Final = frozenset({"both", "beide"})
_YEAR = re.compile(r"(?:19|20)\d\d")
_YEAR_MONTHS: Final = range(1, 13)
#: A date written in digits ("2026-03", "03/2026"): not read, asked back.
_DIGIT_DATE = re.compile(
    r"(?:19|20)\d\d\s*[-/.]\s*\d{1,2}(?!\d)|(?<!\d)\d{1,2}\s*[-/.]\s*(?:19|20)\d\d"
)
#: A dash between words is a range ("March-June", "periods 3-5").
_DASH = re.compile(r"\s*[\u2010-\u2015-]\s*")
#: Stands for a dash between words.
_DASH_WORD: Final = "thru"


@dataclass(frozen=True)
class PeriodKey:
    """A document's period as the gateway read it from the name: a kind and its numbers."""

    kind: str
    parts: tuple[int, ...]


@dataclass(frozen=True)
class PeriodSelection:
    """The periods a question asks for (see the module docstring)."""

    kind: str
    #: :data:`KIND_MONTHS`: (year or None, month) pairs; either every year is None or none is.
    months: frozenset[tuple[int | None, int]] = frozenset()
    #: :data:`KIND_FIRST`, :data:`KIND_LAST`: how many documents.
    count: int = 0
    #: :data:`KIND_NUMBERS`: the key word ("period", "week"), the numbers, and a year or None.
    noun: str = ""
    numbers: frozenset[int] = frozenset()
    year: int | None = None
    #: Every document except these.
    exclude: bool = False


@dataclass(frozen=True)
class _Atom:
    """One period the question names, from word ``start`` up to ``end`` (exclusive)."""

    kind: str  # "cal", "year", "first", "last", "number"
    start: int
    end: int
    months: tuple[int, ...] = ()
    year: int | None = None
    count: int = 0
    counted: bool = False  # "first six", not "first"
    noun: str = ""
    numbers: tuple[int, ...] = ()
    #: A range over years: every (year, month) it covers; ``months`` and ``year`` are unused.
    pairs: tuple[tuple[int, int], ...] = ()


class _Unresolved(Exception):
    """The question names periods in a way these rules do not read."""


def _count(word: str) -> int | None:
    if word.isdigit() and len(word) <= 3 and int(word) > 0:
        return int(word)
    if word in _BOTH:
        return None
    return NUMBER_WORDS.get(word)


def _is_year(word: str) -> bool:
    return _YEAR.fullmatch(word) is not None


class _Reader:
    """Reads the periods of one question's words (see :func:`period_selection`)."""

    def __init__(self, found: list[str]) -> None:
        self.found = found

    def at(self, index: int) -> str:
        return self.found[index] if 0 <= index < len(self.found) else ""

    def skip_articles(self, index: int) -> int:
        while self.at(index) in _ARTICLES:
            index += 1
        return index

    def with_year(self, atom: _Atom) -> _Atom:
        """``atom`` with the year written right after it ("March 2026", "Q3 of 2026")."""
        end = atom.end
        if _is_year(self.at(end)):
            return replace(atom, end=end + 1, year=int(self.at(end)))
        if self.at(end) in _YEAR_LINK and _is_year(self.at(end + 1)):
            return replace(atom, end=end + 2, year=int(self.at(end + 1)))
        return atom

    def atom(self, index: int, *, bare_position: bool = False) -> _Atom | None:
        """The period that starts at word ``index``; None when none does."""
        word, nxt = self.at(index), self.at(index + 1)
        if word in _MONTHS and (
            word != "may" or self.at(index - 1) in _MAY_BEFORE or _is_year(nxt)
        ):
            return self.with_year(_Atom("cal", index, index + 1, months=(_MONTHS[word],)))
        quarter: int | None = None
        width = 1
        if match := _QUARTER_TOKEN.fullmatch(word):
            quarter = int(match.group(1))
        elif word in _QUARTER_NOUNS and nxt.isdigit() and 1 <= int(nxt) <= 4 and len(nxt) == 1:
            quarter, width = int(nxt), 2
        elif nxt in _QUARTER_NOUNS and (
            word in _QUARTER_ORDINALS or _ORDINAL_DIGIT.fullmatch(word)
        ):
            ordinal = _ORDINAL_DIGIT.fullmatch(word)
            quarter = int(ordinal.group(1)) if ordinal else _QUARTER_ORDINALS[word]
            width = 2
        if quarter is not None:
            months = tuple(range(3 * quarter - 2, 3 * quarter + 1))
            return self.with_year(_Atom("cal", index, index + width, months=months))
        if _is_year(word):
            return _Atom("year", index, index + 1, year=int(word))
        if match := _NUMBER_TOKEN.fullmatch(word):
            noun = "period" if match.group(1) == "p" else "week"
            return self.with_year(
                _Atom("number", index, index + 1, noun=noun, numbers=(int(match.group(2)),))
            )
        if word in _NUMBER_NOUNS and (count := _count(nxt)) is not None:
            return self.with_year(
                _Atom("number", index, index + 2, noun=_NUMBER_NOUNS[word], numbers=(count,))
            )
        if word in _FIRST or word in _LAST:
            return self.position(index, bare=bare_position)
        return None

    def position(self, index: int, *, bare: bool) -> _Atom | None:
        """ "the first six periods", "de laatste lijst"; with ``bare`` also "the first"."""
        kind = "first" if self.found[index] in _FIRST else "last"
        at = index + 1
        count = _count(self.at(at))
        if count is not None:
            at += 1
        if self.at(at) in _NOUN_MODIFIERS and self.at(at + 1) in DOCUMENT_NOUNS:
            at += 1
        noun = self.at(at) in DOCUMENT_NOUNS
        if noun:
            at += 1
        elif self.at(at) in TIME_NOUNS:
            return None  # "the first three months" of four-weekly lists: not read
        if not noun and count is None and not bare:
            return None
        return _Atom(kind, index, at, count=count or 1, counted=count is not None or noun)

    def range_end(self, index: int) -> int | None:
        """The index after an inclusive range word at ``index``; None without one."""
        for words_ in _RANGE_TO:
            if tuple(self.found[index : index + len(words_)]) == words_:
                return index + len(words_)
        return None

    def end_atom(self, first: _Atom, index: int) -> _Atom | None:
        """The end of a range that starts with ``first``: "period 3 to 5" may leave the noun."""
        index = self.skip_articles(index)
        if first.kind == "number" and (count := _count(self.at(index))) is not None:
            return self.with_year(
                _Atom("number", index, index + 1, noun=first.noun, numbers=(count,))
            )
        return self.atom(index)


def _span(first: _Atom, last: _Atom) -> _Atom:
    """The inclusive range from ``first`` to ``last``."""
    if first.kind == "number" and last.kind == "number" and first.noun == last.noun:
        low, high = first.numbers[0], last.numbers[-1]
        if low > high or (first.year != last.year and None not in (first.year, last.year)):
            raise _Unresolved
        year = first.year if first.year is not None else last.year
        numbers = tuple(range(low, high + 1))
        return _Atom("number", first.start, last.end, noun=first.noun, numbers=numbers, year=year)
    if first.kind == "year" and last.kind == "year":
        assert first.year is not None
        assert last.year is not None
        if first.year > last.year:
            raise _Unresolved
        years = range(first.year, last.year + 1)
        return _Atom(
            "cal", first.start, last.end, pairs=tuple((y, m) for y in years for m in _YEAR_MONTHS)
        )
    if first.kind == "cal" and last.kind == "cal" and first.months and last.months:
        start_year = first.year if first.year is not None else last.year
        end_year = last.year if last.year is not None else first.year
        low, high = first.months[0], last.months[-1]
        if start_year is None or end_year is None:
            if low > high:
                raise _Unresolved
            return _Atom("cal", first.start, last.end, months=tuple(range(low, high + 1)))
        if (start_year, low) > (end_year, high):
            raise _Unresolved
        pairs = []
        year, month = start_year, low
        while (year, month) <= (end_year, high):
            pairs.append((year, month))
            year, month = (year + 1, 1) if month == 12 else (year, month + 1)
        return _Atom("cal", first.start, last.end, pairs=tuple(pairs))
    raise _Unresolved


def _read(found: list[str]) -> tuple[list[_Atom], int | None, set[int]]:
    """The periods in ``found``, the index of the first excluded one, and the words used."""
    reader = _Reader(found)
    atoms: list[_Atom] = []
    used: set[int] = set()
    except_at: int | None = None
    bare_at = -1  # "except the first": a bare position right after an exclusion word
    index = 0

    def take(atom: _Atom, start: int) -> int:
        atoms.append(atom)
        used.update(range(start, atom.end))
        return atom.end

    while index < len(found):
        word = found[index]
        if word in _EXCEPT:
            at = reader.skip_articles(index + 1)
            if reader.atom(at, bare_position=True) is not None:
                if except_at is not None:
                    raise _Unresolved  # two exclusions
                except_at = len(atoms)
                used.update(range(index, at))
                index = bare_at = at
                continue
        if word in _BETWEEN:
            at = reader.skip_articles(index + 1)
            first = reader.atom(at)
            if first is not None and reader.at(first.end) in _BETWEEN_AND:
                last = reader.end_atom(first, first.end + 1)
                if last is not None:
                    index = take(_span(first, last), index)
                    continue
        start = index
        if word in _FROM:
            at = reader.skip_articles(index + 1)
            first = reader.atom(at)
            if first is None or reader.range_end(first.end) is None:
                index += 1
                continue
            index = at
        first = reader.atom(index, bare_position=index == bare_at)
        if first is None:
            index += 1
            continue
        after = reader.range_end(first.end)
        if after is not None and first.kind not in ("first", "last"):
            last = reader.end_atom(first, after)
            if last is None:
                raise _Unresolved  # "from March to the summer"
            index = take(_span(first, last), start)
            continue
        index = take(first, start)
        # "March and April", "Q1 or Q3": the word between two periods is used too.
        if reader.at(index) in _UNION and reader.atom(reader.skip_articles(index + 1)):
            used.add(index)
            index += 1
    return atoms, except_at, used


def _calendar(atoms: list[_Atom]) -> frozenset[tuple[int | None, int]]:
    """The months of calendar and year periods, each with the year that goes with it."""
    years = {a.year for a in atoms if a.year is not None and not a.pairs}
    yearless = any(a.kind == "cal" and a.year is None and not a.pairs for a in atoms)
    if yearless and len(years) > 1:
        raise _Unresolved  # "March, 2025 and 2026": which March?
    if not yearless and any(a.kind == "year" for a in atoms) and any(a.months for a in atoms):
        raise _Unresolved  # "March 2025 and 2026": March of both, or all of 2026?
    # The one year the question names goes with every month ("March and April 2026", "in 2026
    # from March to June"); a year then names no whole year of its own.
    shared = next(iter(years), None) if yearless else None
    months: set[tuple[int | None, int]] = set()
    for atom in atoms:
        if atom.pairs:
            months.update(atom.pairs)
        elif atom.kind == "year":
            if not yearless:
                assert atom.year is not None
                months.update((atom.year, m) for m in range(1, 13))
        else:
            year = atom.year if atom.year is not None else shared
            months.update((year, m) for m in atom.months)
    if len({year is None for year, _ in months}) > 1:
        raise _Unresolved
    return frozenset(months)


def _selection(atoms: list[_Atom], exclude: bool) -> PeriodSelection:
    kinds = {a.kind for a in atoms}
    if kinds & {"first", "last"}:
        if len(atoms) != 1:
            raise _Unresolved  # "the first and the last period"
        atom = atoms[0]
        if not exclude and not atom.counted:
            raise _Unresolved
        kind = KIND_FIRST if atom.kind == "first" else KIND_LAST
        return PeriodSelection(kind, count=atom.count, exclude=exclude)
    if "number" in kinds:
        numbers = [a for a in atoms if a.kind == "number"]
        others = [a for a in atoms if a.kind != "number"]
        nouns = {a.noun for a in numbers}
        years = {a.year for a in numbers if a.year is not None} | {
            a.year for a in others if a.kind == "year"
        }
        if len(nouns) > 1 or len(years) > 1 or any(a.kind != "year" for a in others):
            raise _Unresolved
        values = frozenset(n for a in numbers for n in a.numbers)
        return PeriodSelection(
            KIND_NUMBERS,
            noun=next(iter(nouns)),
            numbers=values,
            year=next(iter(years), None),
            exclude=exclude,
        )
    return PeriodSelection(KIND_MONTHS, months=_calendar(atoms), exclude=exclude)


def question_words(text: str) -> list[str] | None:
    """The words of normalized ``text`` for :func:`period_selection`; None for a digit date.

    A dash between words becomes a range word ("March-June", "periods 3-5"). A date written in
    digits ("2026-03", "03/2026") is not read: None, which :func:`period_selection` takes as
    :data:`UNRESOLVED`.
    """
    if _DIGIT_DATE.search(text):
        return None
    return words(_DASH.sub(f" {_DASH_WORD} ", text))


def period_selection(
    found: list[str] | None,
    *,
    leftover_narrows: Callable[[list[str]], bool] | None = None,
) -> PeriodSelection | str | None:
    """The periods the words ``found`` select; None when they name none; :data:`UNRESOLVED`.

    :data:`UNRESOLVED` too when no period is read but a word may narrow the question ("since
    the 2nd list", "the summer", "jan"): asked back as before (#460).

    ``found`` comes from :func:`question_words`, without the item and without the span "from
    the first period to the last" (``model`` leaves both out). ``leftover_narrows`` says
    whether the words not read as a period still name one or may narrow the question
    (``model`` passes its own check): the selection then is :data:`UNRESOLVED`.
    """
    if found is None:
        return UNRESOLVED
    try:
        atoms, except_at, used = _read(found)
    except _Unresolved:
        return UNRESOLVED
    # "may" not read as a month is the verb ("what may it be"); "only" goes with a period.
    left = [
        w
        for i, w in enumerate(found)
        if i not in used and w != "may" and (not atoms or w not in _ONLY)
    ]
    if leftover_narrows is not None and leftover_narrows(left):
        return UNRESOLVED
    if not atoms:
        return None
    if except_at is not None and except_at > 0:
        return UNRESOLVED  # "Q3 except August": one selection at a time
    try:
        return _selection(atoms, exclude=except_at is not None)
    except _Unresolved:
        return UNRESOLVED


# --- the documents ----------------------------------------------------------------------------


def _key_months(key: PeriodKey | None) -> frozenset[tuple[int | None, int]] | None:
    """The months a document may cover, by its key; None when its key tells none."""
    if key is None or not key.parts:
        return None
    if key.kind == KEY_DATE:
        if len(key.parts) < 2 or not 1 <= key.parts[1] <= 12:
            return None
        return frozenset({(key.parts[0], key.parts[1])})
    noun, _, with_year = key.kind.partition(":")
    if len(key.parts) < 2 or noun not in KEY_NOUNS:
        return None
    year = key.parts[0] if with_year == "year" else None
    number = key.parts[1]
    if noun == "month" and 1 <= number <= 12:
        return frozenset({(year, number)})
    if noun == "quarter" and 1 <= number <= 4:
        return frozenset((year, m) for m in range(3 * number - 2, 3 * number + 1))
    if noun in ("period", "week") and year is not None:
        return frozenset((year, m) for m in range(1, 13))  # somewhere in that year
    return None


def _months_status(selection: PeriodSelection, key: PeriodKey | None) -> str:
    covered = _key_months(key)
    if covered is None:
        return UNKNOWN
    asked: set[tuple[int | None, int]] | set[int]
    has: set[tuple[int | None, int]] | set[int]
    if any(year is not None for year, _ in selection.months):
        if any(year is None for year, _ in covered):
            return UNKNOWN
        asked, has = set(selection.months), set(covered)
    else:
        asked = {m for _, m in selection.months}
        has = {m for _, m in covered}
    if has <= asked:
        return IN
    if not has & asked:
        return OUT
    return UNKNOWN


def _number_status(selection: PeriodSelection, key: PeriodKey | None) -> str:
    if key is None or len(key.parts) < 2:
        return UNKNOWN
    noun, _, with_year = key.kind.partition(":")
    if noun != selection.noun:
        return UNKNOWN
    year = key.parts[0] if with_year == "year" else None
    if selection.year is not None:
        if year is None:
            return UNKNOWN
        if year != selection.year:
            return OUT
    return IN if key.parts[1] in selection.numbers else OUT


def select(
    selection: PeriodSelection, keys: Sequence[PeriodKey | None], *, ordered: bool
) -> list[str] | None:
    """:data:`IN`, :data:`OUT` or :data:`UNKNOWN` per document, in the order of ``keys``.

    None when the selection asks for more positions than there are documents ("the first six
    periods" of four): the question then counts periods the project does not hold.
    """
    total = len(keys)
    if selection.kind in (KIND_FIRST, KIND_LAST):
        if selection.count > total:
            return None
        if not ordered:
            return [UNKNOWN] * total
        chosen = (
            range(selection.count)
            if selection.kind == KIND_FIRST
            else range(total - selection.count, total)
        )
        statuses = [IN if index in chosen else OUT for index in range(total)]
    elif selection.kind == KIND_NUMBERS:
        statuses = [_number_status(selection, key) for key in keys]
    else:
        statuses = [_months_status(selection, key) for key in keys]
    if selection.exclude:
        flip = {IN: OUT, OUT: IN, UNKNOWN: UNKNOWN}
        statuses = [flip[s] for s in statuses]
    return statuses
