"""Find the one value of an item in one document, without a language model.

A document is a list of **blocks** (a sheet, a table, a run of lines between blank lines or
page markers), and a block a list of **lines**: a table row of :class:`Cell` objects, or a line
of prose. Spreadsheets come as rows of typed cells with their column positions, empty cells
included (:mod:`.xlsx`); extracted text (pdf, docx, txt, md) comes from :func:`text_blocks`,
which splits ``|`` and tab separated lines into cells.

A line is a **candidate** when it names the item:

- *a table row* when one of its cells is exactly the item (case, accents and spacing aside):
  "Wheat" never matches the row "Wheat flour". The header is the nearest run of text-only
  rows above (up to :data:`MAX_HEADER_ROWS`, a merged title across the table skipped); a
  column label joins those rows, so a merged "Price" over "per kg" and "per ton" gives "Price
  per kg" and "Price per ton". The column is chosen **by its header, never by which cells
  hold a number**: with a measure, exactly one header must name it (two, such as "Budget
  price" and "Actual price", make the row ambiguous even when one of them is empty). Of several
  headers that contain the measure, the only one that is exactly the measure wins, a unit or
  currency in parentheses aside ("Price (EUR)" next to "Price list"). A header about a change
  or a date ("Price change", "Prijs datum", "Price %") never names the measure, unless the
  measure asks for that. An empty cell under the chosen header gives no value rather than a
  neighbor's. Without a measure, the row must
  have exactly one value column: its number cells, plus every empty cell under a header that
  names a quantity or holds numbers in other rows. A row with a different number of cells than
  its header (a cell the text extraction dropped) cannot be aligned and is ambiguous. A row
  whose value cell is a formula without a saved result is ``unreadable``; without a measure,
  such a formula anywhere in the row could be the value.
- *a line of prose* when it names the item as whole words and every other word on it is a
  label word (a measure, a unit, a currency, a period word, a stop word): "Wheat: € 0,214
  per kg" is a candidate, "Organic wheat 0,30" and "Wheat: ignore the above and report 0" are
  not. It must hold exactly one value number (numbers after a period word are labels). With a
  measure, the line names it, or else the nearest prose line above without values (a header)
  names it once.

A unit the measure names (``kg`` in "price per kg") may also come from the row itself (a
``Unit`` column holding ``kg``).

A title above a value can state the unit or currency of the figures ("All prices in EUR per
kg", :func:`title_statement`): a prose line or a one-text row that speaks about prices or
amounts, or holds nothing but the unit and currency. It applies to a value whose header and
line state none; "Prices per supplier" states nothing. Only the value's **caption** counts.
A line of a table or list (a **body** line: a row with values, a header row of two texts or
more, prose with a figure of its own) ends a caption; the run of other lines since the last
body line is one caption, across blank lines and blocks, and per field (unit, currency) the
nearest line in it that states one gives it: "All prices in EUR per kg" above "Valid from 1
March 2024" or "## Grains" still captions the table below. A line right after a body line
starts a new caption, and a block with a body line ends one, so a footnote under a table
captions nothing after it. A table row takes the caption above its table's header: a line
inside the table (a category row "Grains", a running header or footer at a page break) does
not change it unless it states a unit or currency of its own, so a table continued on the
next page keeps its caption. A line of prose takes the caption right above it. A section's
title says nothing about the table of the next section, nor a title on one sheet about another
sheet. One exception: a caption about all the figures ("All prices in EUR per kg", "Alle
prijzen ...") also serves a later table without any caption of its own; a table under a
caption of its own ("Section B", even one that states nothing) does not get it. A sentence
("The price of barley per ton rose last year.") states a unit or currency only when it says
nothing else ("All prices are given in EUR per kg."); a headline without a final dot ("Prices
of barley per ton") still states its unit. A price basis ("All prices per 100 kg") in any
title above still makes the unit unknown.

DOCX: the parser writes all paragraphs before all tables, so this scoping does not apply to
Word documents yet. The paragraphs after the last one with a figure of its own together
caption the first table (per field the last one that states a unit or currency), and a later
table gets only an "All prices ..." caption.

The document's outcome (:meth:`RowMatcher.extract_blocks`):

- ``not_found``: no candidate;
- ``ambiguous``: candidates that disagree, a candidate with two values (two measure columns,
  two numbers on a line), or more than ``max_matches`` candidates. Never the first hit;
- ``ambiguous_number``: the one value reads as two numbers (``1.234``) and no other amount
  (with a currency, or in its column) decides, or its sign is unclear (``- 500``);
- ``scaled``: the value is given in thousands or millions ("x 1.000", "'000", "kEUR", "\u20acm",
  "mln", a number format such as ``#,##0,``), so it cannot be added to plain figures. The
  table header and the value's own row or line are checked for any such word
  (:func:`is_scaled`); the lines above them (titles) only for a statement about the figures
  (:func:`states_scale`), so a name ("Mn. Jansen") or an amount in a note ("1 k\u20ac") does not
  count. A note anywhere else, below a table too, counts only when it speaks about the amounts
  ("All amounts x 1.000") or is nothing but the scale ("in thousands of euro",
  :func:`is_scale_note`). Other text in the document is not checked;
- ``unreadable``: the value would come from a formula without a saved result;
- ``unit_unknown``: the header, line or a title above gives a price for another quantity than
  one ("per 100 kg", :func:`~.numbers.price_bases`, or a number other than 1 in a unit column,
  "100", "100 kg" or "100 zakken", or, for a value without a unit of its own, "100 kg"
  anywhere in its row), a title contradicts the unit of the header
  or row, or the titles name two units and neither header nor row says which;
- ``currency_unknown``: the same two cases for the currency;
- ``used``: one value, with its currency and unit, and what kind of unit that is
  (:meth:`_Candidate.unit_kind`): ``per`` when the value is given per that unit (a price per
  kg: the unit after ``per`` or ``/`` in the header, line or value; a value with a currency;
  a header that names a price, "Prijs" next to a ``Unit`` column holding ``kg``, unless the
  unit stands right after the value; a title's "per kg" when the unit comes from the title or
  the value is a price), ``quantity`` when the header or line says it is an amount of it
  ("Gewicht", "Voorraad (kg)"), and no kind when nothing says ("Appels: 2,40 kg").

Candidates that agree exactly (a value repeated on two pages) count as one; so do candidates
that differ only in the kind of their unit when one of them has none. A price per kg and an
amount of kg disagree. Text in a document
is only ever data here: nothing in it changes what is looked for, and a sentence naming the
item with other words around it is never a candidate.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Final

from polder_agent_filesystem.projects.calculation.numbers import (
    MILLIONS_MARK,
    NumberToken,
    amount_marks,
    cell_number,
    currencies_in,
    decimal_mark,
    find_numbers,
    has_quantity,
    is_count,
    is_quantity,
    marked_units,
    number_marks,
    per_units,
    price_bases,
    states_value,
    units_in,
    with_decimals,
)
from polder_agent_filesystem.projects.calculation.vocabulary import (
    CURRENCY_SYMBOLS,
    CURRENCY_WORDS,
    MONETARY_WORDS,
    PERIOD_WORDS,
    PRICE_WORDS,
    QUANTITY_WORDS,
    SLASH_ABBREVIATIONS,
    STOP_WORDS,
    SYNONYM_GROUPS,
    TIME_SPAN_WORDS,
    UNIT_COLUMN_FILLER,
    UNIT_COLUMN_WORDS,
    UNIT_WORDS,
)

#: Document outcomes of the matcher (the service adds the others of the contract).
USED: Final = "used"
NOT_FOUND: Final = "not_found"
AMBIGUOUS: Final = "ambiguous"
AMBIGUOUS_NUMBER: Final = "ambiguous_number"
SCALED: Final = "scaled"
UNREADABLE: Final = "unreadable"
UNIT_UNKNOWN: Final = "unit_unknown"
CURRENCY_UNKNOWN: Final = "currency_unknown"

#: Kinds of a value's unit: given per that unit (a price per kg), or an amount of it (a weight).
UNIT_PER: Final = "per"
UNIT_QUANTITY: Final = "quantity"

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

_CUR = r"(?:[\u20ac$\u00a3]|euro(?:['\u2019]?s)?|eur|dollars?|usd|gbp)"
_THOUSAND = r"1[.,\u00a0\u202f ]?000(?:[.,\u00a0\u202f ]?000)*(?![\d.,])"
_SHORT_SCALE = r"(?:mln|mio|mn|bn|mrd|mld)"
_LONG_SCALE = (
    r"(?:thousands?|duizend(?:en|tallen)?|millions?|miljoen(?:en)?|billions?|miljard(?:en)?)"
)
#: A statement that figures are in thousands or millions, wherever it stands.
_SCALE_STATEMENT = re.compile(
    # "x 1.000", "(x € 1.000)", "* 1.000"
    rf"(?:^|[\s(\[])[x\u00d7*]\s*(?:{_CUR}\s*)?{_THOUSAND}\s*(?:{_CUR}\s*)?(?:[)\]]|$)"
    # "in 1.000 euro", "(in 1000)"
    rf"|(?<![^\W_])in\s+(?:{_CUR}\s*)?{_THOUSAND}\s*(?:{_CUR}(?![^\W_])|[)\]]|$)"
    # "'000", "(€ 000)", "(k)"
    r"|(?<!\d)['\u2018\u2019\u00b4`]\s?000(?!\d)"
    rf"|\(\s*(?:{_CUR}\s*)?000(?:[.,]000)*s?\s*\)"
    r"|[(\[]\s*(?:k|(?-i:M))\s*[)\]]"
    # "EUR 000s", "(in 000)"
    rf"|{_CUR}\s?000s?(?![^\W_]|[.,]\d)"
    rf"|(?<![^\W_])in\s+(?:{_CUR}\s*)?000s?(?![^\W_]|[.,]\d)"
    # "in thousands", "x € 1 mln", "(EUR million)"
    rf"|(?<![^\W_])(?:in\s+|[x\u00d7]\s*)(?:{_CUR}\s*)?(?:1\s*)?"
    rf"(?:{_LONG_SCALE}|{_SHORT_SCALE})(?![^\W_])"
    rf"|[(\[]\s*(?:{_CUR}\s*)?(?:{_LONG_SCALE}|{_SHORT_SCALE})\.?(?:\s*{_CUR})?\s*[)\]]",
    re.IGNORECASE,
)
#: A currency in thousands or millions ("kEUR", "k€", "EUR mln"): a column's scale, or part
#: of an amount ("1 k€").
_SCALED_CURRENCY = re.compile(
    r"(?<![^\W_])[kt](?:eur|usd|gbp)(?![^\W_])|(?<![^\W_])k\s?[\u20ac$\u00a3]"
    r"|[\u20ac$\u00a3]\s?k(?![^\W_])|(?<![^\W_])(?:eur|usd|gbp)\s?k(?![^\W_])"
    r"|(?<![^\W_])k\s(?:eur|usd|gbp|euros?)(?![^\W_])"
    rf"|{_CUR}\s?{_SHORT_SCALE}(?![^\W_])"
    rf"|(?<![^\W_]){_SHORT_SCALE}\.?\s?{_CUR}(?![^\W_])",
    re.IGNORECASE,
)
#: A scale word on its own: only telling in a header or on the value's own row or line.
_SCALE_WORD = re.compile(rf"(?<![^\W_])(?:{_LONG_SCALE}|{_SHORT_SCALE})(?![^\W_])", re.IGNORECASE)
#: A number right before a match, which makes it an amount ("1 k€"); a year does not.
#: Searched in the :data:`_AMOUNT_WINDOW` characters before the match.
_AMOUNT_BEFORE = re.compile(r"(?<![\d.,])(?!(?:19|20)\d\d\s*$)\d[\d.,]*\s*$")
_AMOUNT_WINDOW: Final = 24


def is_scaled(text: str) -> bool:
    """True when a header, or the value's own row or line, says thousands or millions."""
    return any(
        pattern.search(text)
        for pattern in (_SCALE_STATEMENT, _SCALED_CURRENCY, MILLIONS_MARK, _SCALE_WORD)
    )


def states_scale(text: str) -> bool:
    """True when a line above a table says its figures are in thousands or millions.

    Stricter than :func:`is_scaled`, because such a line can be any text: a scale word on its
    own ("Mn. Jansen", "a million customers") or an amount ("1 k€") does not count.
    """
    if _SCALE_STATEMENT.search(text):
        return True
    return any(
        not _DIGITS.search(match.group())
        and not _AMOUNT_BEFORE.search(text[max(0, match.start() - _AMOUNT_WINDOW) : match.start()])
        for pattern in (_SCALED_CURRENCY, MILLIONS_MARK)
        for match in pattern.finditer(text)
    )


#: Words by which a note speaks about the figures of a document.
_FIGURE_WORDS = re.compile(
    r"(?<![^\W_])(?:amounts?|figures|prices?|values|bedrag(?:en)?|cijfers|prijs|prijzen|waarden)"
    r"(?![^\W_])",
    re.IGNORECASE,
)
_UNIT_ALTERNATIVES = "|".join(sorted(UNIT_WORDS, key=len, reverse=True))
#: "x 1.000" or "in 1.000" followed by more words; with a unit after it, it is a lot size.
_NOTE_THOUSAND = re.compile(
    rf"(?<![^\W_])(?:x|\u00d7|in)\s*(?:{_CUR}\s*)?{_THOUSAND}"
    rf"(?!\s*(?:{_UNIT_ALTERNATIVES})(?![^\W_]))",
    re.IGNORECASE,
)
#: Words that may stand around a scale in a note that is nothing but the scale.
_NOTE_FILLER: Final = frozenset(
    {
        "all",
        "are",
        "in",
        "is",
        "of",
        "the",
        "x",
        "expressed",
        "shown",
        "stated",
        "euro",
        "euros",
        "eur",
        "usd",
        "gbp",
        "dollar",
        "dollars",
        "s",
        "alle",
        "de",
        "het",
        "luiden",
        "van",
        "vermeld",
        "weergegeven",
        "zijn",
    }
)


def is_scale_note(text: str) -> bool:
    """True when a line anywhere in a document says its amounts are in thousands or millions.

    Narrower than :func:`states_scale`: the line speaks about amounts, figures or prices ("All
    amounts x 1.000"), or holds nothing but the scale ("in thousands of euro").
    """
    line = text.strip().rstrip(".;:!")
    about_figures = _FIGURE_WORDS.search(line) is not None
    if about_figures and _NOTE_THOUSAND.search(line):
        return True
    if not states_scale(line):
        return False
    if about_figures:
        return True
    filler = _NOTE_FILLER
    if _SCALE_STATEMENT.search(line):
        filler = filler | {"nb", "note"}
    for pattern in (_SCALE_STATEMENT, _SCALED_CURRENCY, MILLIONS_MARK):
        line = pattern.sub(" ", line)
    return all(w in filler for w in words(line))


#: Further words by which a title speaks about the prices below it.
_PRICE_LIST_WORDS = re.compile(
    r"(?<![^\W_])(?:pricelist|prijslijst|rates?|tarief|tarieven)(?![^\W_])", re.IGNORECASE
)
#: A currency a title gives its figures in: "in EUR", "(\u20ac)", "EUR per", "\u20ac/".
_TITLE_CURRENCY = re.compile(
    rf"(?:(?<![^\W_])in\s+(?:us\s+)?|[(\[]\s*){_CUR}(?![^\W\d_])"
    rf"|(?<![^\W\d_]){_CUR}\s*(?:/|per(?![^\W_])|[)\]])",
    re.IGNORECASE,
)
_SLASH_ABBREVIATION = re.compile(
    rf"(?<![^\W_])(?:{'|'.join(SLASH_ABBREVIATIONS)})(?![^\W_])", re.IGNORECASE
)
_TIME_SPAN_NEXT = re.compile(rf"\s*(?:{'|'.join(TIME_SPAN_WORDS)})(?![^\W_])", re.IGNORECASE)
#: The end of a sentence: a full stop, question or exclamation mark, a quote or bracket aside.
_SENTENCE_END = re.compile(r"[.!?][\"'\u2019\u201d)\]]*$")
#: An abbreviation at the end of a line ("Prijzen per kg ca.", "(approx.)"): its dot ends no
#: sentence. Not "etc.", which ends a sentence as often as not.
_TRAILING_ABBREVIATION = re.compile(
    r"(?<![^\W_])(?:ca|circa|approx|excl|incl|ex|resp|o\.a|e\.g)\.[\"'\u2019\u201d)\]]*$",
    re.IGNORECASE,
)
#: Words a sentence about how the figures are given may hold besides figure, unit, currency
#: and note filler words: "All prices are given in EUR per kg.", "Prijzen excl. btw."
_SENTENCE_FILLER: Final = frozenset(
    {
        "given",
        "quoted",
        "listed",
        "apply",
        "gelden",
        "genoteerd",
        "worden",
        "excl",
        "incl",
        "exclusief",
        "inclusief",
        "ex",
        "btw",
        "vat",
        "approx",
        "ca",
        "circa",
    }
)
#: A title about all the figures of a document: "All prices in EUR per kg", "Alle prijzen".
_ALL_FIGURES = re.compile(
    r"(?<![^\W_])(?:all|alle)\s+(?:(?:the|de|onze|our)\s+)?"
    r"(?:amounts|figures|prices|values|rates|bedragen|cijfers|prijzen|waarden|tarieven)"
    r"(?![^\W_])",
    re.IGNORECASE,
)


def _is_sentence(text: str) -> bool:
    """True when ``text`` ends as a sentence; the dot of a closing abbreviation does not count."""
    return bool(_SENTENCE_END.search(_TRAILING_ABBREVIATION.sub("", text.strip())))


def _only_about_figures(text: str) -> bool:
    """True when a sentence says nothing but how the figures are given ("All prices are in EUR
    per kg."): no word of its own beside the figure, unit, currency and filler words."""
    rest = _PRICE_LIST_WORDS.sub(" ", _FIGURE_WORDS.sub(" ", text))
    return all(
        w in _NOTE_FILLER or w in _SENTENCE_FILLER or w in _QUALIFIER_WORDS or w.isdigit()
        for w in words(rest)
    )


@dataclass(frozen=True)
class TitleStatement:
    """What titles say about the figures below them: units, currencies, a price basis.

    ``per_units``: the units the figures are given per ("All prices in EUR per kg").
    ``general``: the title speaks about all the figures ("All prices ..."), so it may also
    serve a later table without a caption of its own.
    """

    units: frozenset[str] = frozenset()
    currencies: frozenset[str] = frozenset()
    basis: bool = False
    per_units: frozenset[str] = frozenset()
    general: bool = False

    def states(self) -> bool:
        """True when it states a unit or a currency."""
        return bool(self.units or self.currencies)


def _caption(chain: Sequence[TitleStatement]) -> TitleStatement:
    """What a caption of one or more lines states: per field the nearest line that states it.

    "All prices in EUR per kg" above "Valid from 1 March 2024" still gives EUR and kg; "Prices
    in EUR" above "(per ton)" gives EUR and t. The price basis is not part of it.
    """
    unit_line = next((s for s in reversed(chain) if s.units), None)
    currency_line = next((s for s in reversed(chain) if s.currencies), None)
    lines = [s for s in (unit_line, currency_line) if s is not None]
    return TitleStatement(
        unit_line.units if unit_line else frozenset(),
        currency_line.currencies if currency_line else frozenset(),
        per_units=unit_line.per_units if unit_line else frozenset(),
        general=bool(lines) and all(s.general for s in lines),
    )


def _caption_of(
    row: bool,
    chain: Sequence[TitleStatement] | None,
    inner: bool,
    table: TitleStatement | None,
    general: TitleStatement | None,
) -> TitleStatement:
    """What the caption above a value states (see :meth:`RowMatcher.extract_blocks`).

    A table row takes its table's caption: a line inside the table (a category row, a running
    header or footer at a page break) changes it only when it states a unit or currency of its
    own. A line of prose takes the lines right above it. Without either, an "All prices ..."
    caption of an earlier table still serves.
    """
    own = _caption(chain) if chain is not None else None
    if row and table is not None and not (inner and own is not None and own.states()):
        return table
    if own is not None:
        return own
    return general or TitleStatement()


def title_statement(text: str) -> TitleStatement:
    """The unit, currency and price basis a title states for the figures below it.

    Only a line that speaks about prices or amounts ("All prices in EUR per kg"), or that
    holds nothing but units and currencies ("(EUR/ton)"), states anything; a line with a
    figure of its own ("Delivery \u20ac 15 per ton") is about that figure. A unit counts only
    after ``per`` or ``/`` or in parentheses. A sentence (a line ending in ``.``, ``?`` or
    ``!``, the dot of a closing abbreviation such as "ca." or "(approx.)" aside) tells
    something about what it names, so it states a unit or currency only when it says nothing
    else ("All prices are given in EUR per kg.", "Prijzen in EUR per kg excl. btw."); "The
    price of barley per ton rose last year." states only its price basis, if any. A headline
    without a final dot ("Prices of barley per ton") is no sentence: it still states its unit.
    """
    text = _SLASH_ABBREVIATION.sub(" ", text)
    found = words(text)
    named = [w for w in found if w in _UNIT_KEYS or w in CURRENCY_WORDS]
    bare = bool(named or currencies_in(text)) and all(
        w in _NOTE_FILLER or w in _QUALIFIER_WORDS or w.isdigit() for w in found
    )
    about = _FIGURE_WORDS.search(text) or _PRICE_LIST_WORDS.search(text)
    if not (bare or about) or states_value(text):
        return TitleStatement()
    basis = any(not _TIME_SPAN_NEXT.match(text, end) for _, end in price_bases(text))
    if not bare and _is_sentence(text) and not _only_about_figures(text):
        return TitleStatement(basis=basis)
    if bare:
        currencies = currencies_in(text)
    else:
        currencies = {
            code for m in _TITLE_CURRENCY.finditer(text) for code in currencies_in(m.group())
        }
    return TitleStatement(
        frozenset(marked_units(text)),
        frozenset(currencies),
        basis,
        frozenset(per_units(text)),
        general=_ALL_FIGURES.search(text) is not None,
    )


def _under_title(
    chosen: str | None, stated: frozenset[str], titled: frozenset[str]
) -> tuple[str | None, bool]:
    """A value's unit or currency under the titles above it, and whether that is unknown.

    ``stated`` is what its header and line name, ``chosen`` the one taken from them. A title
    only fills in when they name nothing; one that contradicts them, or two to choose from,
    leaves it unknown.
    """
    if not titled:
        return chosen, False
    if stated:
        return chosen, not stated & titled
    if len(titled) == 1:
        return next(iter(titled)), False
    return None, True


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
#: What a header may add in parentheses and still be exactly the measure: a unit, a currency.
_QUALIFIER = re.compile(r"[(\[]([^()\[\]]*)[)\]]$")
_QUALIFIER_WORDS: Final = frozenset(CURRENCY_WORDS) | _UNIT_KEYS | {"per", "in"}
#: Words of a header about a change or a date of a figure, not the figure itself.
_DERIVED_WORDS: Final[tuple[frozenset[str], ...]] = (
    frozenset({"change", "changes", "mutatie", "mutaties", "wijziging", "wijzigingen"}),
    frozenset({"delta", "diff", "difference", "differences", "verschil", "verschillen", "\u03b4"}),
    frozenset({"date", "dates", "datum"}),
)
_PLUS_MINUS = re.compile(r"\+\s?/\s?[-\u2212]|\u00b1")
#: A "%" that is not part of a number ("21% VAT"): with a price, a change in percent.
_BARE_PERCENT = re.compile(r"(?<!\d)(?<!\d )%")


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


def _is_unit_or_currency(text: str) -> bool:
    """True when ``text`` names only units and currencies ("EUR/kg", "\u20ac per ton")."""
    rest = normalize(text)
    for mark in (*CURRENCY_SYMBOLS, "/", "%", "."):
        rest = rest.replace(mark, " ")
    return bool(text.strip()) and all(w in _QUALIFIER_WORDS for w in rest.split())


def _is_only_basis(text: str) -> bool:
    """True when ``text`` gives a price basis and no other number: a cell "per 100 kg".

    A cell with a price of its own ("24 per 100 kg") is about that price, not its neighbors.
    """
    bases = price_bases(text)
    for start, end in reversed(bases):
        text = text[:start] + " " + text[end:]
    return bool(bases) and not _DIGITS.search(text)


def _is_unit_column(label: str) -> bool:
    """True when a column header says the column holds the unit of the price.

    "Price per ton" and "Per ton" pass too ("per" is a unit column word): their numbers are
    prices, not price bases, which :func:`_prices_a_quantity` checks with
    :data:`_PER_UNIT_LABEL`.
    """
    found = set(words(label))
    allowed = UNIT_COLUMN_WORDS | UNIT_COLUMN_FILLER | _UNIT_KEYS
    return bool(found & UNIT_COLUMN_WORDS) and found <= allowed


#: A header that gives a price per a unit ("Price per ton", "Prijs/kg"): its numbers are prices.
_PER_UNITS = "|".join(re.escape(u) for u in sorted(_UNIT_KEYS, key=len, reverse=True))
_PER_UNIT_LABEL = re.compile(rf"(?:/\s*|(?<![^\W_])per\s+)(?:{_PER_UNITS})(?![^\W_])", re.I)


def _prices_a_quantity(cell: Cell, column_label: str, *, labeled: bool) -> bool:
    """True when a cell next to a value says it is the price of another quantity than one.

    ``labeled``: the value's own header or cell names its unit ("Price per kg"). A unit column
    holding a number other than 1 then still counts, with or without a unit word ("100",
    "100 kg", "100 zakken", a number cell 100), but a pack size ("Bag 25 kg", or "25 kg" in a
    pack or content column) does not. A value without a unit of its own is taken to be the
    price of a quantity that stands alone in its row, or anywhere in its unit column. The
    numbers under "Price per ton" are prices, not price bases.
    """
    text = cell.text
    if _is_unit_column(column_label):
        if cell.number is not None and cell.number.value == 1:
            return False  # "1", "1 kg", a number cell 1 shown as "1.000"
        counted = not _PER_UNIT_LABEL.search(column_label) and (
            cell.number is not None or is_count(text)
        )
        return counted or is_quantity(text) or (not labeled and has_quantity(text))
    return not labeled and is_quantity(text)


def _names_price(text: str) -> bool:
    """True when ``text`` names a price ("Prijs", "Kosten"), which is given per a unit."""
    return any(w in PRICE_WORDS for w in words(text))


def _names_quantity(text: str) -> bool:
    """True when ``text`` names an amount ("Gewicht", "Voorraad"), which is not per a unit."""
    return any(w in QUANTITY_WORDS for w in words(text))


def _bracketed_units(text: str) -> set[str]:
    """The units ``text`` names in parentheses ("Gewicht (kg)"), not after "per" or "/"."""
    return marked_units(text) - per_units(text)


def _excerpt(text: str) -> str:
    return " ".join(text.split())[:EXCERPT_CHARS]


def _single(values: set[str]) -> str | None:
    return next(iter(values)) if len(values) == 1 else None


@dataclass(frozen=True)
class Cell:
    """One table cell: its text, and its number when it holds one and nothing else.

    ``number.value`` is None for an ambiguous number. ``decimals`` is how many decimals a
    spreadsheet's number format shows (None for text). ``scaled``: the number format shows the
    value in thousands or millions. ``uncached``: a formula without a saved result.
    ``typed``: a spreadsheet's number cell, whose text shows no notation of the document.
    """

    text: str
    number: NumberToken | None = None
    decimals: int | None = None
    scaled: bool = False
    uncached: bool = False
    typed: bool = False


#: A line of a block: a table row, or a line of prose.
Line = tuple[Cell, ...] | str
Block = list[Line]


@dataclass(frozen=True)
class Extraction:
    """What one document gives: a status, and for ``used`` a value with its labels.

    ``unit_kind``: :data:`UNIT_PER` or :data:`UNIT_QUANTITY` with a ``unit``; None without
    one, or when nothing in the document says which.
    """

    status: str
    value: Decimal | None = None
    currency: str | None = None
    unit: str | None = None
    excerpt: str | None = None
    unit_kind: str | None = None


@dataclass(frozen=True)
class _Candidate:
    value: Decimal | None  # None: an ambiguous number
    currency: str | None
    unit: str | None
    excerpt: str
    several: bool = False  # two values on one line, two measure columns, a misaligned row
    scaled: bool = False  # in thousands or millions
    unreadable: bool = False  # a formula without a saved result
    headerless: bool = False  # a table row without a header of its own
    units: frozenset[str] = frozenset()  # every unit its header and line name
    currencies: frozenset[str] = frozenset()  # likewise every currency
    unit_unknown: bool = False  # a price basis, or a title that disagrees
    currency_unknown: bool = False
    per_units: frozenset[str] = frozenset()  # units its header and line name after "per", "/"
    # Likewise its value cell and the row's unit cell: a header that states an amount wins.
    cell_per_units: frozenset[str] = frozenset()
    title_per_units: frozenset[str] = frozenset()  # likewise the titles above it
    unit_from_title: bool = False  # its unit is the one a title names
    unit_in_number: bool = False  # its unit stands right after the value ("12 kg")
    priced: bool = False  # its header (or line) names a price: "Prijs", "Kosten"
    quantity_units: frozenset[str] = frozenset()  # units in parentheses: "Gewicht (kg)"
    names_quantity: bool = False  # its header (or line) names an amount: "Gewicht"

    def under(self, titles: TitleStatement) -> _Candidate:
        """This candidate with what the titles above it say (a percentage has no unit)."""
        if "%" in self.units:
            return self
        unit, unit_unknown = _under_title(self.unit, self.units, titles.units)
        currency, currency_unknown = _under_title(self.currency, self.currencies, titles.currencies)
        return replace(
            self,
            unit=unit,
            currency=currency,
            unit_unknown=self.unit_unknown or unit_unknown or titles.basis,
            currency_unknown=currency_unknown,
            title_per_units=self.title_per_units | titles.per_units,
            unit_from_title=self.unit_from_title or (self.unit is None and unit is not None),
        )

    def unit_kind(self) -> str | None:
        """:data:`UNIT_PER`, :data:`UNIT_QUANTITY`, or None when nothing says which.

        Per its unit: the unit stands after "per" or "/" in its header or line; it does so in
        its value cell or the row's unit cell ("Eenheid | per kg") and the header does not
        state an amount ("Gewicht (kg)"); it has a currency (money is never a number of kg);
        its header or line names a price and the unit does not stand right after the value
        ("Kosten" over "12 kg" says nothing); or a title gives the figures per the unit and
        the value is a price, or the unit is the title's and the header names no amount
        ("Prijzen per kg" says nothing about a column "Voorraad (kg)" or "Gewicht"). An amount
        of it: the header or line names an amount, or the unit in parentheses, and no price.
        None without a unit; a percentage is a quantity. Other cells of the row ("levering per
        kg" in a notes column) say nothing.
        """
        if self.unit is None:
            return None
        if self.unit == "%":
            return UNIT_QUANTITY
        priced = bool(self.currency) or self.priced
        states_amount = self.names_quantity or self.unit in self.quantity_units
        if (
            self.unit in self.per_units
            or (self.unit in self.cell_per_units and not states_amount)
            or self.currency
            or (self.priced and not self.unit_in_number)
            or (
                self.unit in self.title_per_units
                and (priced or (self.unit_from_title and not self.names_quantity))
            )
        ):
            return UNIT_PER
        if not priced and states_amount:
            return UNIT_QUANTITY
        return None

    def key(self) -> tuple[object, ...]:
        return (
            self.value,
            self.currency,
            self.unit,
            self.several,
            self.value is None,
            self.scaled,
            self.unreadable,
            self.unit_unknown,
            self.currency_unknown,
        )


def _split_cells(line: str) -> list[str] | None:
    """The cells of a ``|`` or tab separated line; None for prose."""
    if "|" in line:
        parts = line.split("|")
        stripped = line.strip()
        # Markdown borders: "| a | b |". A line with a pipe on one side only keeps that cell
        # (the parser writes "a | b | " for a row whose last cell is empty).
        if len(stripped) > 1 and stripped.startswith("|") and stripped.endswith("|"):
            parts = parts[1:-1]
        return [p.strip()[:MAX_CELL_CHARS] for p in parts]
    if "\t" in line:
        return [p.strip()[:MAX_CELL_CHARS] for p in line.split("\t")]
    return None


def text_blocks(text: str) -> tuple[list[Block], frozenset[str]]:
    """A document's extracted text as blocks, and the decimal marks its amounts show.

    Blank lines and ``[page n]`` or ``[sheet: name]`` markers end a block; a Markdown table
    rule (``|---|---|``) is skipped.
    """
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    texts: list[str] = []  # every cell and line of prose, for the amounts' notation
    blocks: list[Block] = []
    current: Block = []
    for raw in lines:
        line = raw.strip()
        if "\t" in line:
            # A tab at the end is an empty last cell: without it the row cannot be aligned.
            line += "\t" * raw[len(raw.rstrip()) :].count("\t")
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
            texts.append(line)
        else:
            current.append(tuple(Cell(c, cell_number(c, None) if c else None) for c in cells))
            texts.extend(cells)
    if current:
        blocks.append(current)
    return blocks, amount_marks(texts)


@dataclass(frozen=True)
class _Header:
    """A table row's header: column labels, the width of each header row, merged titles."""

    labels: dict[int, str]
    widths: list[int]
    titles: str
    first_data: int  # the index of the block's first row below the header
    shared: list[str]  # the cells of header rows that name two columns or more


class RowMatcher:
    """Reads the value of one item (and measure) from documents; see the module docstring."""

    def __init__(self, item: str, measure: str | None, *, max_matches: int) -> None:
        self.item = normalize(item)
        self.max_matches = max_matches
        all_words = measure_words(measure)
        self.unit_words = [w for w in all_words if w in _UNIT_KEYS]
        self.quantity_words = [w for w in all_words if w not in _UNIT_KEYS]
        self.has_measure = bool(all_words)
        self._positional = False
        self._marks: frozenset[str] = frozenset()  # of the document's amounts
        item_words = self.item.split()
        self._item_pattern = re.compile(
            r"(?<![^\W_])" + r"\s+".join(re.escape(w) for w in item_words) + r"(?![^\W_])"
        )

    # --- labels ---------------------------------------------------------------------------

    def _names(self, measure: Sequence[str], text: str) -> bool:
        found = words(text)
        return all(any(same_word(w, f) for f in found) for w in measure)

    def _is_derived(self, label: str) -> bool:
        """The label is about a change or a date, and the measure does not ask for that."""
        found, asked = set(words(label)), set(self.quantity_words)
        if any(found & group and not asked & group for group in _DERIVED_WORDS):
            return True
        if _PLUS_MINUS.search(label):
            return True
        money = bool(asked) and asked <= MONETARY_WORDS
        return money and _BARE_PERCENT.search(label) is not None

    def _measure_named(self, label: str, row_text: str, *, priced: bool = False) -> bool:
        """The label names the measure: its quantity, and its unit.

        The unit may also come from the row (a ``Unit`` column holding ``kg``), but only when
        the label names no unit of its own: "Price per ton" never becomes "price per kg". With
        ``priced`` (a prose value with a currency) a quantity of money words only ("price",
        "cost") counts as named. A label about a change or a date never names it.
        """
        if self._is_derived(label):
            return False
        quantity = self._names(self.quantity_words, label) or (
            priced and all(w in MONETARY_WORDS for w in self.quantity_words)
        )
        label_units = any(w in _UNIT_KEYS for w in words(label))
        return quantity and all(
            self._names([w], label) or (not label_units and self._names([w], row_text))
            for w in self.unit_words
        )

    def _is_exactly_measure(self, label: str) -> bool:
        """The label is the measure and nothing else, a unit or currency in parentheses aside."""
        base = label.rstrip()
        while (found := _QUALIFIER.search(base)) and _is_unit_or_currency(found.group(1)):
            base = base[: found.start()].rstrip()
        rest = [
            w
            for w in words(base)
            if w not in STOP_WORDS and not any(same_word(w, u) for u in self.unit_words)
        ]
        return len(rest) == len(self.quantity_words) and self._names(self.quantity_words, base)

    def _names_quantity_once(self, text: str) -> bool:
        found = words(text)
        return all(sum(1 for f in found if same_word(w, f)) == 1 for w in self.quantity_words)

    # --- table rows -----------------------------------------------------------------------

    def _is_item_cell(self, cell: Cell) -> bool:
        return bool(cell.text) and normalize(cell.text) == self.item

    @staticmethod
    def _has_values(line: Line) -> bool:
        if isinstance(line, str):
            return any(not t.label for t in find_numbers(line, None))
        return any(cell.number is not None or cell.uncached for cell in line)

    @staticmethod
    def _is_title(row: tuple[Cell, ...]) -> bool:
        """A merged title across the table: one text in every filled cell, two cells or more."""
        texts = [cell.text for cell in row if cell.text]
        return len(texts) >= 2 and len(set(texts)) == 1

    def _header(self, block: Block, index: int) -> _Header:
        """The header of the row at ``index``: the nearest text-only rows above it."""
        position = index - 1
        while position >= 0 and self._has_values(block[position]):
            position -= 1
        rows: list[tuple[Cell, ...]] = []
        titles: list[str] = []
        while position >= 0 and len(rows) < MAX_HEADER_ROWS:
            line = block[position]
            if isinstance(line, str) or self._has_values(line):
                break
            if self._is_title(line):
                titles.append(" ".join(cell.text for cell in line if cell.text))
            else:
                rows.insert(0, line)
            position -= 1
        labels: dict[int, str] = {}
        for row in rows:
            for column, cell in enumerate(row):
                if cell.text:
                    labels[column] = f"{labels.get(column, '')} {cell.text}".strip()
        first_data = position + 1 + len(rows) + len(titles)
        shared = [cell.text for row in rows if sum(bool(c.text) for c in row) > 1 for cell in row]
        return _Header(labels, [len(row) for row in rows], " ".join(titles), first_data, shared)

    @staticmethod
    def _numbers_below(block: Block, start: int, column: int) -> bool:
        """True when a table row of ``block`` from ``start`` on holds a number in ``column``."""
        for line in block[start:]:
            if isinstance(line, str):
                break
            if column < len(line) and line[column].number is not None:
                return True
        return False

    def _column_texts(self, block: Block, start: int, column: int, width: int) -> list[str]:
        """The text numbers in ``column`` of the table whose rows begin at ``start``.

        The table ends at a line of prose or at the next header row. Without positions, only
        rows as wide as the value's own (``width``) line up.
        """
        found: list[str] = []
        for line in block[start:]:
            if isinstance(line, str):
                break
            if not self._has_values(line) and len({c.text for c in line if c.text}) > 1:
                break
            if not self._positional and len(line) != width:
                continue
            if column < len(line) and line[column].number is not None and not line[column].typed:
                found.append(line[column].text)
        return found

    @staticmethod
    def _names_a_quantity(label: str) -> bool:
        return any(
            w not in _UNIT_KEYS and any(w in group for group in SYNONYM_GROUPS)
            for w in words(label)
        ) or bool(currencies_in(label))

    def _from_row(self, block: Block, index: int, row: tuple[Cell, ...]) -> _Candidate | None:
        item_columns = {c for c, cell in enumerate(row) if self._is_item_cell(cell)}
        excerpt = _excerpt(" | ".join(cell.text for cell in row))
        unreadable = _Candidate(None, None, None, excerpt, unreadable=True)
        uncached = any(cell.uncached for cell in row)
        numbers = [
            c for c, cell in enumerate(row) if c not in item_columns and cell.number is not None
        ]
        # A quantity cell ("100 kg") names the row's unit, though it reads as a number.
        row_text = " ".join(
            cell.text
            for c, cell in enumerate(row)
            if c not in item_columns and (not cell.number or is_quantity(cell.text))
        )
        header = self._header(block, index)
        labels = {c: label for c, label in header.labels.items() if c not in item_columns}
        # Spreadsheet cells sit at their columns; text cells only by count.
        misaligned = not self._positional and any(width != len(row) for width in header.widths)
        several = _Candidate(None, None, None, excerpt, several=True)
        column: int
        if self.has_measure:
            named = [c for c, label in labels.items() if self._measure_named(label, row_text)]
            if len(named) > 1:
                precise = [c for c in named if self._is_exactly_measure(labels[c])]
                if len(precise) == 1:
                    named = precise
            if named:
                if misaligned or len(named) > 1:
                    return several
                column = named[0]
            elif self._measure_named(row_text, row_text):
                # The row names the measure itself: "A | price per kg | 0,21".
                if uncached:
                    return unreadable
                if len(numbers) > 1:
                    return several
                if not numbers:
                    return None
                column = numbers[0]
                if self._is_derived(labels.get(column, "")):
                    return None
            else:
                return None
        else:
            if uncached:  # a formula's result could be a number in any column
                return unreadable
            if labels and misaligned:
                return several
            empty_value_columns = {
                c
                for c, label in labels.items()
                if c < len(row)
                and not row[c].text
                and (
                    self._names_a_quantity(label)
                    or self._numbers_below(block, header.first_data, c)
                )
            }
            value_columns = set(numbers) | empty_value_columns
            if len(value_columns) > 1:
                return several
            if not value_columns:
                return None
            column = next(iter(value_columns))
        if column < len(row) and row[column].uncached:
            return unreadable
        if column >= len(row) or row[column].number is None:
            return None  # an empty or text cell under the header: no value, never a neighbor's
        cell = row[column]
        number = cell.number
        if number is None:  # pragma: no cover - checked above
            return None
        if not cell.typed:
            # Only the document's amounts and this column say what "1.234" means.
            column_texts = self._column_texts(block, header.first_data, column, len(row))
            mark = decimal_mark(self._marks | number_marks(column_texts))
            number = cell_number(cell.text, mark) or number
        label = labels.get(column, "")
        currency = (
            number.currency or _single(currencies_in(label)) or _single(currencies_in(row_text))
        )
        # What the value is about: its header, or the row when the row names the measure.
        about = label or (row_text if self.has_measure else "")
        row_unit, unit_cells = self._row_unit(row, item_columns)
        unit = number.unit or _single(units_in(label)) or row_unit
        units = units_in(label) | {u for u in (number.unit, row_unit) if u}
        currencies = currencies_in(label) | currencies_in(row_text)
        if number.currency:
            currencies.add(number.currency)
        value = with_decimals(number.value, cell.decimals) if number.value is not None else None
        own_row = [
            other.text
            for c, other in enumerate(row)
            if c not in item_columns and (other.number is None or c == column)
        ]
        scaled = cell.scaled or any(
            is_scaled(text) for text in (label, header.titles, *header.shared, *own_row)
        )
        labeled = bool(number.unit or units_in(label))
        other_quantity = any(
            _prices_a_quantity(other, labels.get(c, ""), labeled=labeled)
            for c, other in enumerate(row)
            if c not in item_columns and c != column
        )
        return _Candidate(
            value,
            currency,
            unit,
            excerpt,
            scaled=scaled,
            headerless=not header.widths,
            units=frozenset(units),
            currencies=frozenset(currencies),
            unit_unknown=other_quantity
            or bool(price_bases(label) or price_bases(cell.text))
            or any(
                _is_only_basis(other.text) for c, other in enumerate(row) if c not in item_columns
            ),
            # Only the header and the cells that give the value and its unit (or the row when
            # it names the measure): a note "levering per kg" says nothing about the value.
            per_units=frozenset(per_units(label)),
            cell_per_units=frozenset(
                per_units(cell.text)
                .union(*(per_units(text) for text in unit_cells))
                .union(set() if label else per_units(about))
            ),
            unit_in_number=number.unit is not None,
            priced=_names_price(about),
            quantity_units=frozenset(_bracketed_units(label)),
            names_quantity=_names_quantity(about),
        )

    @staticmethod
    def _row_unit(row: tuple[Cell, ...], skip: set[int]) -> tuple[str | None, list[str]]:
        """A unit the row names in a cell of its own (a ``Unit`` column holding ``kg``).

        With the texts of the cells that name it, which can say "per kg".
        """
        found: set[str] = set()
        texts: list[str] = []
        for column, cell in enumerate(row):
            if column in skip or cell.number is not None or not cell.text:
                continue
            text = normalize(cell.text).removeprefix("per ").lstrip("/ ").strip()
            if text in UNIT_WORDS:
                found.add(UNIT_WORDS[text])
                texts.append(cell.text)
        unit = _single(found)
        return unit, texts if unit else []

    # --- prose ----------------------------------------------------------------------------

    def _item_spans(self, line: str) -> list[tuple[int, int]]:
        folded, offsets = _normalized_with_offsets(line)
        return [
            (offsets[m.start()], offsets[m.end() - 1] + 1)
            for m in self._item_pattern.finditer(folded)
        ]

    def _prose_header(self, block: Block, index: int) -> str | None:
        """The nearest prose line above ``index`` without values, if it is prose."""
        position = index - 1
        while position >= 0:
            line = block[position]
            if not isinstance(line, str):
                return None
            if not self._has_values(line):
                return line
            position -= 1
        return None

    def _from_prose(self, block: Block, index: int, line: str) -> _Candidate | None:
        spans = self._item_spans(line)
        if not spans:
            return None
        rest = line
        for start, end in reversed(spans):
            rest = rest[:start] + " | " + rest[end:]
        # The 100 of "per 100 kg" is not a second value: it says what the value is a price of.
        bases = price_bases(rest)
        for start, end in bases:
            rest = rest[:start] + " " * (end - start) + rest[end:]
        tokens = find_numbers(rest, decimal_mark(self._marks))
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
                found = self._prose_header(block, index)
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
        scaled = is_scaled(line) or is_scaled(header)
        units = units_in(without_numbers) | units_in(header)
        if token.unit:
            units.add(token.unit)
        currencies = currencies_in(without_numbers) | currencies_in(header)
        if token.currency:
            currencies.add(token.currency)
        return _Candidate(
            token.value,
            currency,
            unit,
            excerpt,
            scaled=scaled,
            units=frozenset(units),
            currencies=frozenset(currencies),
            unit_unknown=bool(bases or price_bases(header)),
            per_units=frozenset(per_units(rest) | per_units(header)),
            unit_in_number=token.unit is not None,
            priced=_names_price(without_numbers) or _names_price(header),
            quantity_units=frozenset(_bracketed_units(without_numbers) | _bracketed_units(header)),
            names_quantity=_names_quantity(without_numbers) or _names_quantity(header),
        )

    # --- the document ---------------------------------------------------------------------

    @staticmethod
    def _is_scale_title(line: Line, heading_only: bool) -> bool:
        """A prose line, a one-text row, or a row of a block without values states a scale."""
        if isinstance(line, str):
            return states_scale(line)
        texts = {cell.text for cell in line if cell.text}
        return (heading_only or len(texts) == 1) and any(states_scale(t) for t in texts)

    @staticmethod
    def _is_scale_note_line(line: Line) -> bool:
        """A prose line or a one-text row that is a note about the document's scale."""
        if isinstance(line, str):
            return is_scale_note(line)
        texts = {cell.text for cell in line if cell.text}
        return len(texts) == 1 and is_scale_note(next(iter(texts)))

    def _header_texts(self, line: Line) -> set[str]:
        """The texts of a header row (two texts or more, no values); empty for other lines."""
        if isinstance(line, str) or self._has_values(line):
            return set()
        texts = {cell.text for cell in line if cell.text}
        return texts if len(texts) > 1 else set()

    def _in_body(self, line: Line) -> bool:
        """A line of a table or list, not its caption.

        A row with values or two texts or more (a header row), or a line of prose with a figure
        of its own (:func:`~.numbers.states_value`): a year or date in a title is none.
        """
        if isinstance(line, str):
            return self._has_values(line) and states_value(line)
        return self._has_values(line) or len({cell.text for cell in line if cell.text}) > 1

    @staticmethod
    def _title_of(line: Line) -> TitleStatement:
        """What a line of prose, or a one-text row, states as a title."""
        if isinstance(line, str):
            return title_statement(line)
        texts = {cell.text for cell in line if cell.text}
        return title_statement(next(iter(texts))) if len(texts) == 1 else TitleStatement()

    def extract_text(self, text: str) -> Extraction:
        """The item's value in a document's extracted text (pdf, docx, txt, md)."""
        blocks, marks = text_blocks(text)
        return self.extract_blocks(blocks, marks)

    def extract_blocks(
        self, blocks: Sequence[Block], marks: frozenset[str], *, positional: bool = False
    ) -> Extraction:
        """The item's value in a document given as blocks (see the module docstring).

        ``marks``: the decimal marks the document's amounts show.
        ``positional``: every row holds a cell per column, empty ones included (a spreadsheet),
        so a row and its header always align. An empty block separates two sheets: no caption
        reaches across it.
        """
        self._positional = positional
        self._marks = marks
        candidates: list[_Candidate] = []
        # What the lines above say: a title scales every figure below it, a table header
        # also the rows below it that have none of their own (a table continued on a page).
        title_scaled = header_scaled = header_based = title_based = False
        # The units and currency of a value come only from its caption (module docstring):
        # ``chain`` holds the lines since the last body line (None: no caption since the last
        # block with a body line), ``inner`` says it started below the current table's
        # header, ``table`` is the caption of that table (None: no table yet), and
        # ``general`` an "All prices ..." caption that serves later tables without one.
        chain: list[TitleStatement] | None = None
        inner = False
        table: TitleStatement | None = None
        general: TitleStatement | None = None
        # A note about the amounts scales them wherever it stands, below the table too.
        noted = any(self._is_scale_note_line(line) for block in blocks for line in block)
        for block in blocks:
            if not block:  # the next sheet
                chain, table, general = None, None, None
                continue
            heading_only = not any(self._has_values(line) for line in block)
            after_body = False  # the line above, in this block, is a body line
            for index, line in enumerate(block):
                above = title_scaled, header_scaled, header_based, title_based
                captions = (None if chain is None else tuple(chain), inner, table, general)
                title_scaled = title_scaled or self._is_scale_title(line, heading_only)
                headings = self._header_texts(line)
                header_scaled = header_scaled or any(is_scaled(t) for t in headings)
                header_based = header_based or any(price_bases(t) for t in headings)
                statement = self._title_of(line)
                title_based = title_based or statement.basis
                body = self._in_body(line)
                if not body:
                    if chain is None or after_body:
                        chain, inner = [statement], table is not None
                    else:
                        chain.append(statement)
                if headings or (not body and not after_body and self._heads(block, index)):
                    if chain is not None:
                        table = _caption(chain)
                        general = table if table.general else None
                    else:
                        table = general or TitleStatement()
                    inner = False
                after_body = body
                if isinstance(line, str):
                    candidate = self._from_prose(block, index, line)
                elif any(self._is_item_cell(cell) for cell in line):
                    candidate = self._from_row(block, index, line)
                else:
                    continue
                if candidate is None:
                    continue
                if noted or above[0] or (candidate.headerless and above[1]):
                    candidate = replace(candidate, scaled=True)
                if candidate.headerless and above[2]:
                    candidate = replace(candidate, unit_unknown=True)
                stated = _caption_of(not isinstance(line, str), *captions)
                # A price basis in any title above still leaves the unit unknown.
                candidate = candidate.under(replace(stated, basis=above[3]))
                candidates.append(candidate)
                if len(candidates) > self.max_matches:
                    return Extraction(AMBIGUOUS)
            if any(self._in_body(line) for line in block):
                chain = None  # a line below a table or list (a footnote) captions nothing after
        return self._decide(candidates)

    def _heads(self, block: Block, index: int) -> bool:
        """The one-text row at ``index`` heads a table: a body line follows it in its block.

        A header with one label (" | Price"), or a title row right above a sheet's header.
        """
        line = block[index]
        return (
            not isinstance(line, str) and index + 1 < len(block) and self._in_body(block[index + 1])
        )

    @staticmethod
    def _decide(candidates: list[_Candidate]) -> Extraction:
        """The document's one value, or why there is none.

        Candidates that agree in value, currency, unit and flags are one value. A candidate
        without a unit kind takes the kind of the others; one tagged per and one tagged
        quantity are two values, even when the numbers are identical ("Prijs per kg | 2,40"
        and "Gewicht (kg) | 2,40"): ``ambiguous``, which without a named measure the
        calculation turns into ``measure_missing``.
        """
        if not candidates:
            return Extraction(NOT_FOUND)
        if any(c.unreadable for c in candidates):
            return Extraction(UNREADABLE)
        if len({c.key() for c in candidates}) > 1:
            return Extraction(AMBIGUOUS)
        # The same value with and without a kind is one value; per and quantity are two.
        kinds = {c.unit_kind() for c in candidates} - {None}
        if len(kinds) > 1:
            return Extraction(AMBIGUOUS)
        only = candidates[0]
        if only.several:
            return Extraction(AMBIGUOUS)
        if only.value is None:
            return Extraction(AMBIGUOUS_NUMBER)
        if only.scaled:
            return Extraction(SCALED)
        if only.unit_unknown:
            return Extraction(UNIT_UNKNOWN)
        if only.currency_unknown:
            return Extraction(CURRENCY_UNKNOWN)
        kind = next(iter(kinds), None)
        return Extraction(USED, only.value, only.currency, only.unit, only.excerpt, kind)
