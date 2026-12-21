"""Period and file-type filters named in a question (#437), by rules only (no model call).

"The PDFs about the lease from 2024" asks for documents of a period and a file type; dense and
keyword search alone rank a 2019 Word file just as high when its text matches. This module
recognizes such a filter in an English or Dutch question, and :mod:`polder_agent_filesystem.rag.
search` applies it to both sides of the search before candidates are counted.

What is recognized:

- **Years**: ``2025``, ``in 2024``, ``van 2023``; several years span from the first to the last
  (``between 2022 and 2024``, ``2023 vs 2024``).
- **Months**, with or without a year: ``March 2025``, ``1 maart 2025``, ``maart``. A month
  without a year is its latest occurrence up to today. Abbreviations (``jan``, ``mrt``) and the
  English ``may`` count only with a year.
- **Quarters**: ``Q3 2025``, ``2025-Q3``, ``third quarter of 2025``, ``derde kwartaal``,
  ``kwartaal 3``; without a year, the latest one that has started.
- **Relative**: ``this year``/``dit jaar``, ``last year``/``vorig jaar`` (the previous calendar
  year), the same for months and quarters.
- **Open ends**: ``since``/``sinds``/``vanaf``/``after``/``na`` make a period open-ended;
  ``before``/``vóór`` end before it, ``until``/``tot``/``t/m`` end after it.
- **File types**: PDF; Excel, spreadsheet, xlsx, xls; Word (``Word``, ``Word file``,
  ``worddocument``), docx; text files (txt); Markdown; HTML; JSON; XML. There is no e-mail type:
  the agent indexes no mail files.

What is deliberately not recognized, so a misparse never narrows a search: a year glued to other
characters (``INV-2024-0042``, ``2024/2025``, ``2.025``), a year next to an amount or unit
(``2025 euro``, ``€ 2025``, ``2000 m2``), a year after a number word (``factuurnummer 2024``),
after a product or model name (``Office 2019``, ``Windows 2000``, a capitalized word inside the
sentence), years outside 1980 to next year, and a file type that is a tool or a conversion target
(``in Excel``, ``convert to PDF``, ``opslaan als PDF``).

A document matches a period when its modification time, its creation date, or a year in its file
name or path falls inside it: an annual report named ``Jaarrekening 2024.pdf`` that was last
saved in 2025 still counts for 2024. The question is data, never logged by this module.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time
from typing import Any

#: Years outside ``[MIN_YEAR, today.year + 1]`` are not read as periods.
MIN_YEAR = 1980

_MONTHS: dict[str, int] = {
    # English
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
    # Dutch
    "januari": 1,
    "februari": 2,
    "maart": 3,
    "mei": 5,
    "juni": 6,
    "juli": 7,
    "augustus": 8,
    "oktober": 10,
}
#: Short forms: they also occur as words or names (``Jan``, ``mar``), so only with a year.
_MONTH_ABBREVIATIONS: dict[str, int] = {
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "mrt": 3,
    "apr": 4,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "sept": 9,
    "oct": 10,
    "okt": 10,
    "nov": 11,
    "dec": 12,
}
#: Full month names that are also common words: only with a year or after a preposition.
_AMBIGUOUS_MONTHS = frozenset({"may"})

_ORDINALS: dict[str, int] = {
    "first": 1,
    "second": 2,
    "third": 3,
    "fourth": 4,
    "1st": 1,
    "2nd": 2,
    "3rd": 3,
    "4th": 4,
    "eerste": 1,
    "tweede": 2,
    "derde": 3,
    "vierde": 4,
    "1e": 1,
    "2e": 2,
    "3e": 3,
    "4e": 4,
    "1ste": 1,
    "2de": 2,
    "3de": 3,
    "4de": 4,
}


def _alternatives(words: Iterable[str]) -> str:
    """A regex alternation of ``words``, longest first so a prefix never wins."""
    return "|".join(sorted((re.escape(w) for w in words), key=len, reverse=True))


_YEAR = r"[0-9]{4}"
_B = r"(?<![\w-])"  # not glued to a word or a hyphen on the left
_E = r"(?![\w-])"  # ... or on the right

_QUARTER_RES = (
    re.compile(_B + r"(?P<year>" + _YEAR + r")\s*[-/ ]\s*q(?P<q>[1-4])" + _E, re.I),
    re.compile(_B + r"q(?P<q>[1-4])(?:\s*[-/']?\s*(?P<year>" + _YEAR + r"))?" + _E, re.I),
    re.compile(
        _B
        + r"(?P<ord>"
        + _alternatives(_ORDINALS)
        + r")\s+(?:quarter|kwartaal)(?:\s+(?:of\s+|van\s+)?(?P<year>"
        + _YEAR
        + r"))?"
        + _E,
        re.I,
    ),
    re.compile(
        _B
        + r"(?:quarter|kwartaal)\s+(?P<q>[1-4])(?:\s+(?:of\s+|van\s+)?(?P<year>"
        + _YEAR
        + r"))?"
        + _E,
        re.I,
    ),
)
_MONTH_RE = re.compile(
    _B
    + r"(?:[0-9]{1,2}(?:e|ste|de|st|nd|rd|th)?\.?\s+)?"
    + r"(?P<month>"
    + _alternatives(list(_MONTHS) + list(_MONTH_ABBREVIATIONS))
    + r")\.?(?:\s+(?:of\s+|van\s+)?(?P<year>"
    + _YEAR
    + r"))?"
    + _E,
    re.I,
)
_RELATIVE_RE = re.compile(
    r"(?<!\w)(?P<which>this|current|dit|deze|huidige|lopende|last|previous|vorig|vorige|verleden)"
    r"\s+(?P<unit>year|jaar|month|maand|quarter|kwartaal)(?!\w)",
    re.I,
)
_YEAR_RE = re.compile(r"(?<![0-9])(?:19|20)[0-9]{2}(?![0-9])")
_PATH_YEAR_RE = re.compile(r"(?<![0-9])(?:19|20)[0-9]{2}(?![0-9])")

_THIS_WORDS = frozenset({"this", "current", "dit", "deze", "huidige", "lopende"})

#: Words before a year that make it a number, a code or a product version, never a period.
_NOT_A_YEAR_BEFORE = frozenset(
    {
        "€",
        "$",
        "£",
        "eur",
        "euro",
        "euros",
        "usd",
        "dollar",
        "dollars",
        "gbp",
        "nr",
        "no",
        "nummer",
        "number",
        "num",
        "id",
        "code",
        "model",
        "type",
        "versie",
        "version",
        "v",
        "artikel",
        "article",
        "item",
        "kamer",
        "room",
        "postcode",
        "huisnummer",
        "office",
        "windows",
        "server",
        "exchange",
        "studio",
        "sql",
        "outlook",
        "word",
        "excel",
        "iso",
        "nen",
        "ongeveer",
        "approximately",
        "about",
        "circa",
        "ca",
        "ruim",
        "bijna",
        "nearly",
        "over",
        "under",
        "onder",
        "boven",
        "above",
        "max",
        "min",
        "maximaal",
        "minimaal",
    }
)
#: Words or signs after a year that make it an amount or a quantity.
_NOT_A_YEAR_AFTER = frozenset(
    {
        "€",
        "$",
        "eur",
        "euro",
        "euros",
        "usd",
        "dollar",
        "dollars",
        "gbp",
        "pond",
        "%",
        "procent",
        "percent",
        "keer",
        "times",
        "x",
        "stuks",
        "stuk",
        "pieces",
        "pcs",
        "units",
        "eenheden",
        "items",
        "artikelen",
        "m",
        "m2",
        "m²",
        "m3",
        "km",
        "kg",
        "g",
        "gram",
        "ton",
        "l",
        "liter",
        "cm",
        "mm",
        "kwh",
        "mwh",
        "w",
        "watt",
        "uur",
        "uren",
        "hours",
        "hrs",
        "minuten",
        "minutes",
        "seconden",
        "seconds",
        "dagen",
        "days",
        "weken",
        "weeks",
        "rows",
        "rijen",
        "regels",
        "lines",
        "words",
        "woorden",
        "pages",
        "pagina's",
        "paginas",
        "medewerkers",
        "employees",
        "mensen",
        "people",
        "klanten",
        "customers",
        "kb",
        "mb",
        "gb",
        "tb",
        "pixels",
        "px",
    }
)
#: Capitalized words inside a sentence before a year that still make it a period.
_YEAR_INTRODUCERS = frozenset(_MONTHS) | {"in", "van", "uit", "of", "from", "q1", "q2", "q3", "q4"}

#: Words before a period that change what it covers. Matched at the end of the text before it.
_SINCE_RE = re.compile(
    r"(?:^|\s)(?:since|sinds|vanaf|after|na|starting(?:\s+(?:in|from))?)\s+(?:(?:the|de|het)\s+)?$",
    re.I,
)
_BEFORE_RE = re.compile(
    r"(?:^|\s)(?:before|vóór|prior\s+to|eerder\s+dan)\s+(?:(?:the|de|het)\s+)?$", re.I
)
_UNTIL_RE = re.compile(
    r"(?:^|\s)(?:until|till|tot\s+en\s+met|t/m|tot|up\s+to|through)\s+(?:(?:the|de|het)\s+)?$",
    re.I,
)
#: ``to`` ends a range only after a period (``from 2022 to 2024``); alone it is a preposition.
_TO_RE = re.compile(r"(?:^|\s)to\s+(?:(?:the)\s+)?$", re.I)
#: A preposition that lets the English ``may`` be a month (``in May``, ``since May``).
_MONTH_PREPOSITION_RE = re.compile(
    r"(?:^|\s)(?:in|of|since|from|before|after|until|during|early|late|mid)\s+$", re.I
)


# --- file types -------------------------------------------------------------------------------

_FILE_NOUN = r"(?:[- ]?(?:files?|documents?|docs?|bestand(?:en)?|documenten))"
_TYPE_RULES: tuple[tuple[re.Pattern[str], frozenset[str], bool], ...] = (
    # (pattern, extensions, is an application: "in Excel" means the tool, not a file)
    (
        re.compile(_B + r"\.?pdf(?:'?s|je|jes)?" + _FILE_NOUN + "?" + _E, re.I),
        frozenset({"pdf"}),
        False,
    ),
    (
        re.compile(
            _B + r"excel(?:[- ]?(?:files?|sheets?|documents?|bestand(?:en)?|documenten|"
            r"lijst(?:en)?|blad(?:en)?))?" + _E,
            re.I,
        ),
        frozenset({"xlsx", "xls"}),
        True,
    ),
    (
        re.compile(_B + r"(?:spreadsheets?|rekenbla(?:d|den)|\.?xlsx?)" + _E, re.I),
        frozenset({"xlsx", "xls"}),
        False,
    ),
    (
        re.compile(
            _B + r"(?:word" + _FILE_NOUN + r"|worddocument(?:en)?|wordbestand(?:en)?|\.?docx|\.doc"
            r"|doc[- ]?(?:files?|bestand(?:en)?))" + _E,
            re.I,
        ),
        frozenset({"docx", "doc"}),
        False,
    ),
    # A bare "Word" counts only capitalized and not first in a sentence: "word" is a common
    # English noun and a Dutch verb form ("hoe word ik...").
    (re.compile(_B + r"Word" + _E), frozenset({"docx", "doc"}), True),
    (
        re.compile(_B + r"(?:\.?txt|tekstbestand(?:en)?|text[- ]?files?)" + _E, re.I),
        frozenset({"txt"}),
        False,
    ),
    (re.compile(_B + r"markdown" + _E, re.I), frozenset({"md"}), False),
    (re.compile(_B + r"\.?html?" + _E, re.I), frozenset({"html", "htm"}), False),
    (re.compile(_B + r"\.?json" + _FILE_NOUN + "?" + _E, re.I), frozenset({"json"}), False),
    (re.compile(_B + r"\.?xml" + _FILE_NOUN + "?" + _E, re.I), frozenset({"xml"}), False),
)
#: A file type right after one of these is a target or a tool, not a filter ("convert to PDF").
_TYPE_TARGET_RE = re.compile(r"(?:^|\s)(?:to|naar|into|as|als)\s+$", re.I)
_TYPE_TOOL_RE = re.compile(r"(?:^|\s)(?:in|met|with|via|using|from|uit)\s+$", re.I)
#: A question about converting or exporting names file types as formats, never as a filter.
_CONVERSION_RE = re.compile(
    r"(?<!\w)(?:convert\w*|conver(?:teer|teren)|omzet\w*|zet(?:\s+\S+){1,4}\s+om|export\w*|import\w*"
    r"|opslaan|sla(?:\s+\S+){1,4}\s+op|save|print\w*|afdrukken)(?!\w)",
    re.I,
)


@dataclass(frozen=True)
class QuestionFilter:
    """A period and file types named in a question; empty when it names neither.

    ``start`` is inclusive and ``end`` exclusive; either may be ``None`` for an open end.
    ``extensions`` are lowercase, without the dot, as the shard records store them.
    """

    start: date | None = None
    end: date | None = None
    extensions: frozenset[str] = field(default_factory=frozenset)

    @property
    def has_period(self) -> bool:
        return self.start is not None or self.end is not None

    def __bool__(self) -> bool:
        return self.has_period or bool(self.extensions)

    def describe(self, *, applied: bool) -> dict[str, Any]:
        """The wire form (contract schema ``QuestionFilter``): inclusive dates, sorted types.

        ``applied`` is false when the filter would have left no hits, so the hits are the
        unfiltered ones.
        """
        last = date.fromordinal(self.end.toordinal() - 1) if self.end is not None else None
        return {
            "applied": applied,
            "date_from": self.start.isoformat() if self.start is not None else None,
            "date_to": last.isoformat() if last is not None else None,
            "file_types": sorted(self.extensions),
        }

    def matcher(self) -> Callable[[Callable[[str], Any]], bool]:
        """A test for one shard record, given as a getter of its fields (no copy per row)."""
        extensions = self.extensions
        has_period = self.has_period
        start, end = self.start, self.end
        start_ts = _local_ts(start) if start is not None else float("-inf")
        end_ts = _local_ts(end) if end is not None else float("inf")
        start_iso = start.isoformat() if start is not None else ""
        end_iso = end.isoformat() if end is not None else "9999-99-99"

        def in_period(get: Callable[[str], Any]) -> bool:
            mtime = get("mtime")
            if _is_number(mtime) and mtime > 0:
                if start_ts <= float(mtime) < end_ts:
                    return True
            elif _iso_in(get("modified_at"), start_iso, end_iso):
                return True
            if _iso_in(get("created_at"), start_iso, end_iso):
                return True
            for key in ("relpath", "title"):
                name = get(key)
                if isinstance(name, str) and any(
                    _year_overlaps(int(m.group()), start, end) for m in _PATH_YEAR_RE.finditer(name)
                ):
                    return True
            return False

        def matches(get: Callable[[str], Any]) -> bool:
            if extensions and record_extension(get) not in extensions:
                return False
            return not has_period or in_period(get)

        return matches


def record_extension(get: Callable[[str], Any]) -> str:
    """The record's extension, lowercase and without the dot; from its name when it has none."""
    ext = get("extension")
    if isinstance(ext, str) and ext.strip():
        return ext.strip().lower().lstrip(".")
    for key in ("relpath", "title", "abspath"):
        name = get(key)
        if isinstance(name, str) and name:
            last = name.replace("\\", "/").rsplit("/", 1)[-1]
            if "." in last:
                return last.rsplit(".", 1)[-1].lower()
    return ""


def _local_ts(day: date) -> float:
    """Midnight of ``day`` on this computer's clock, as a timestamp (mtime is one too).

    Windows cannot convert some local times near or before 1970; UTC midnight is then close
    enough.
    """
    try:
        return datetime.combine(day, time.min).timestamp()
    except (OverflowError, OSError, ValueError):
        return datetime.combine(day, time.min, tzinfo=UTC).timestamp()


def _is_number(value: object) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _iso_in(value: object, start_iso: str, end_iso: str) -> bool:
    if not isinstance(value, str) or len(value) < 10:
        return False
    day = value[:10]
    return day[4] == "-" and day[7] == "-" and start_iso <= day < end_iso


def _year_overlaps(year: int, start: date | None, end: date | None) -> bool:
    if not MIN_YEAR <= year <= 2099:
        return False
    return (start is None or date(year + 1, 1, 1) > start) and (
        end is None or date(year, 1, 1) < end
    )


# --- recognition ------------------------------------------------------------------------------


@dataclass
class _Period:
    start: date
    end: date  # exclusive
    at: int  # where it starts in the question, for the words before it


def _month(year: int, month: int) -> tuple[date, date]:
    return date(year, month, 1), date(year + (month == 12), month % 12 + 1, 1)


def _quarter(year: int, quarter: int) -> tuple[date, date]:
    first = 3 * (quarter - 1) + 1
    return date(year, first, 1), _month(year, first + 2)[1]


def _latest_year(month: int, today: date) -> int:
    """The year of the latest occurrence of ``month`` that has started by ``today``."""
    return today.year if month <= today.month else today.year - 1


def _valid_year(text: str, today: date) -> int | None:
    year = int(text)
    return year if MIN_YEAR <= year <= today.year + 1 else None


def _word_before(question: str, at: int) -> tuple[str, int]:
    """The word right before ``at`` (with its start), skipping spaces; ``("", -1)`` when none."""
    i = at
    while i > 0 and question[i - 1].isspace():
        i -= 1
    j = i
    while j > 0 and not question[j - 1].isspace():
        j -= 1
    return question[j:i], j


def _word_after(question: str, end: int) -> str:
    match = re.match(r"\s*(\S+)", question[end:])
    return match.group(1) if match else ""


#: Straight and typographic quotes and guillemets.
_QUOTES = "\"'\u2018\u2019\u201c\u201d\u00ab\u00bb"


def _bare_word(word: str) -> str:
    return word.strip(_QUOTES + "()[]{},;:!?").rstrip(".").lower()


def _is_sentence_start(question: str, at: int) -> bool:
    before = question[:at].rstrip()
    return not before or before[-1] in ".!?:\n"


def _plain_year(question: str, match: re.Match[str], today: date) -> int | None:
    """``match`` as a year, or ``None`` when it reads as an amount, a code or a version."""
    start, end = match.span()
    before = question[start - 1] if start else ""
    if before and not (before.isspace() or before in "([{" + _QUOTES):
        return None
    after = question[end : end + 2]
    if after:
        first = after[0]
        if first in ".,":
            if len(after) > 1 and after[1].isdigit():
                return None
        elif first in "'\u2019":
            following = question[end + 1 : end + 2]
            if following.isalnum() and following.lower() != "s":
                return None  # "2024's figures" and a quoted '2024' are years; 2024'x is not
        elif not (first.isspace() or first in ")]}?!;:" + _QUOTES):
            return None
    word, word_at = _word_before(question, start)
    bare = _bare_word(word)
    if bare in _NOT_A_YEAR_BEFORE or bare.endswith(("nummer", "number", "nr")):
        return None
    if word and word[0] in "€$£#":
        return None
    if _bare_word(_word_after(question, end)) in _NOT_A_YEAR_AFTER:
        return None
    if (
        word[:1].isupper()
        and bare not in _YEAR_INTRODUCERS
        and not _is_sentence_start(question, word_at)
    ):
        return None  # "Office 2019", "the Budget 2025 of ...": a name, not a period
    return _valid_year(match.group(), today)


def _free(taken: list[tuple[int, int]], span: tuple[int, int]) -> bool:
    return all(span[1] <= s or span[0] >= e for s, e in taken)


def _periods(question: str, today: date) -> Iterator[_Period]:
    taken: list[tuple[int, int]] = []

    def take(match: re.Match[str]) -> bool:
        if not _free(taken, match.span()):
            return False
        taken.append(match.span())
        return True

    for pattern in _QUARTER_RES:
        for m in pattern.finditer(question):
            groups = m.groupdict()
            quarter = int(groups["q"]) if groups.get("q") else _ORDINALS[groups["ord"].lower()]
            if groups.get("year"):
                year = _valid_year(groups["year"], today)
                if year is None:
                    continue
            else:
                year = _latest_year(3 * (quarter - 1) + 1, today)
            if take(m):
                yield _Period(*_quarter(year, quarter), m.start())

    for m in _MONTH_RE.finditer(question):
        name = m.group("month").lower()
        month = _MONTHS.get(name) or _MONTH_ABBREVIATIONS[name]
        if m.group("year"):
            year = _valid_year(m.group("year"), today)
            if year is None:
                continue
        elif name in _MONTH_ABBREVIATIONS or (
            name in _AMBIGUOUS_MONTHS and not _MONTH_PREPOSITION_RE.search(question[: m.start()])
        ):
            continue
        else:
            year = _latest_year(month, today)
        if take(m):
            yield _Period(*_month(year, month), m.start())

    for m in _RELATIVE_RE.finditer(question):
        this = m.group("which").lower() in _THIS_WORDS
        unit = m.group("unit").lower()
        if unit in ("year", "jaar"):
            year = today.year if this else today.year - 1
            start, end = date(year, 1, 1), date(year + 1, 1, 1)
        elif unit in ("month", "maand"):
            index = today.year * 12 + today.month - 1 - (0 if this else 1)
            start, end = _month(index // 12, index % 12 + 1)
        else:
            index = today.year * 4 + (today.month - 1) // 3 - (0 if this else 1)
            start, end = _quarter(index // 4, index % 4 + 1)
        if take(m):
            yield _Period(start, end, m.start())

    for m in _YEAR_RE.finditer(question):
        if not _free(taken, m.span()):
            continue
        year = _plain_year(question, m, today)
        if year is not None and take(m):
            yield _Period(date(year, 1, 1), date(year + 1, 1, 1), m.start())


def _period(question: str, today: date) -> tuple[date | None, date | None]:
    """The one period the question names: the span of all it names, with open ends applied."""
    periods = sorted(_periods(question, today), key=lambda p: p.at)
    if not periods:
        return None, None
    starts: list[date] = []
    ends: list[date] = []
    since = bounded_end = False
    for i, p in enumerate(periods):
        before = question[: p.at]
        if _SINCE_RE.search(before):
            starts.append(p.start)
            since = True
        elif _BEFORE_RE.search(before):
            ends.append(p.start)
            bounded_end = True
        elif _UNTIL_RE.search(before) or (i > 0 and _TO_RE.search(before)):
            ends.append(p.end)
            bounded_end = True
        else:
            starts.append(p.start)
            ends.append(p.end)
    start = min(starts) if starts else None
    end = max(ends) if ends and not (since and not bounded_end) else None
    if start is not None and end is not None and start >= end:
        return None, None  # contradictory ("before 2020 ... since 2024"): no filter
    return start, end


def _file_types(question: str) -> frozenset[str]:
    if _CONVERSION_RE.search(question):
        return frozenset()
    found: set[str] = set()
    for pattern, extensions, is_application in _TYPE_RULES:
        for m in pattern.finditer(question):
            before = question[: m.start()]
            if _TYPE_TARGET_RE.search(before):
                continue
            if is_application and _TYPE_TOOL_RE.search(before):
                continue
            if m.group() == "Word" and _is_sentence_start(question, m.start()):
                continue
            found |= extensions
    return frozenset(found)


def recognize(question: str, today: date | None = None) -> QuestionFilter:
    """The period and file types ``question`` names; an empty filter when it names neither.

    ``today`` (default: this computer's date) anchors months without a year and relative
    periods.
    """
    today = today or date.today()
    start, end = _period(question, today)
    return QuestionFilter(start=start, end=end, extensions=_file_types(question))
