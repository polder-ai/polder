"""Words the row matcher recognizes in English and Dutch documents: measures, currencies, units.

Documents and questions do not have to share a language (an English question over Dutch price
lists is common), so the matcher always uses the words of both languages. Every entry is in
normalized form (see :func:`polder_agent_filesystem.projects.calculation.rows.normalize`):
lowercase, without accents.

Add a language by extending the tables; nothing else in the package names a word.
"""

from __future__ import annotations

from typing import Final

#: Words that carry no meaning for matching a measure to a column header.
STOP_WORDS: Final = frozenset(
    {
        # en
        "a",
        "an",
        "the",
        "of",
        "per",
        "in",
        "for",
        "and",
        "at",
        "by",
        "each",
        # nl
        "de",
        "het",
        "een",
        "van",
        "voor",
        "en",
        "op",
        "bij",
        "elk",
        "elke",
    }
)

#: Groups of words that name the same measure. A measure word matches a header word when both
#: are equal or belong to the same group.
SYNONYM_GROUPS: Final[tuple[frozenset[str], ...]] = (
    frozenset({"price", "prices", "prijs", "prijzen", "tarief", "tarieven", "rate", "rates"}),
    frozenset({"cost", "costs", "kosten", "kost", "kostprijs"}),
    frozenset({"amount", "amounts", "bedrag", "bedragen"}),
    frozenset({"total", "totals", "totaal", "totalen"}),
    frozenset({"quantity", "quantities", "qty", "aantal", "hoeveelheid", "volume"}),
    frozenset({"weight", "gewicht"}),
    frozenset({"value", "values", "waarde", "waarden"}),
    frozenset({"revenue", "turnover", "sales", "omzet"}),
    frozenset({"fee", "fees", "vergoeding"}),
    frozenset({"kg", "kilo", "kilogram", "kilograms", "kilogrammen"}),
    frozenset({"ton", "tons", "tonne", "tonnes"}),
    frozenset({"l", "liter", "litre", "liters", "litres"}),
    frozenset({"piece", "pieces", "stuk", "stuks", "st", "pc", "pcs"}),
    frozenset({"hour", "hours", "uur", "uren"}),
)

#: Measure words that name money: with one of them in the measure, a number with a currency
#: wins over the other numbers on a line.
MONETARY_WORDS: Final = frozenset(
    {
        "price",
        "prices",
        "prijs",
        "prijzen",
        "tarief",
        "tarieven",
        "rate",
        "rates",
        "cost",
        "costs",
        "kosten",
        "kost",
        "kostprijs",
        "amount",
        "bedrag",
        "bedragen",
        "revenue",
        "turnover",
        "sales",
        "omzet",
        "fee",
        "fees",
        "vergoeding",
    }
)

#: Currency symbols, by the ISO code they stand for.
CURRENCY_SYMBOLS: Final = {"€": "EUR", "$": "USD", "£": "GBP"}

#: Currency words (codes and names), by ISO code.
CURRENCY_WORDS: Final = {
    "eur": "EUR",
    "euro": "EUR",
    "euros": "EUR",
    "usd": "USD",
    "dollar": "USD",
    "dollars": "USD",
    "gbp": "GBP",
}

#: Unit words, by the unit they stand for. One-letter units only count right after a number,
#: after ``/`` or ``per``, or in parentheses: on their own they are ordinary letters.
UNIT_WORDS: Final = {
    "kg": "kg",
    "kilo": "kg",
    "kilogram": "kg",
    "kilograms": "kg",
    "kilogrammen": "kg",
    "g": "g",
    "gram": "g",
    "grams": "g",
    "grammen": "g",
    "t": "t",
    "ton": "t",
    "tons": "t",
    "tonne": "t",
    "tonnes": "t",
    "l": "l",
    "liter": "l",
    "litre": "l",
    "liters": "l",
    "litres": "l",
    "ml": "ml",
    "m": "m",
    "meter": "m",
    "metre": "m",
    "m2": "m2",
    "m²": "m2",
    "m3": "m3",
    "m³": "m3",
    "km": "km",
    "piece": "piece",
    "pieces": "piece",
    "stuk": "piece",
    "stuks": "piece",
    "pc": "piece",
    "pcs": "piece",
    "hour": "hour",
    "hours": "hour",
    "uur": "hour",
    "uren": "hour",
    "kwh": "kWh",
}

#: Units that are a single letter (see :data:`UNIT_WORDS`).
SHORT_UNITS: Final = frozenset(word for word in UNIT_WORDS if len(word) == 1)

#: Month names and abbreviations: "per 15 March" is a date, not a price per 15 of anything.
MONTH_WORDS: Final = frozenset(
    {
        # en
        "january",
        "february",
        "march",
        "april",
        "may",
        "june",
        "july",
        "august",
        "september",
        "october",
        "november",
        "december",
        "jan",
        "feb",
        "mar",
        "apr",
        "jun",
        "jul",
        "aug",
        "sep",
        "sept",
        "oct",
        "nov",
        "dec",
        # nl
        "januari",
        "februari",
        "maart",
        "mei",
        "juni",
        "juli",
        "augustus",
        "oktober",
        "mrt",
        "okt",
    }
)

#: Plurals of time spans: a title "revised per 3 months" is not about a price per 3 of anything.
TIME_SPAN_WORDS: Final = frozenset(
    {"days", "weeks", "months", "years", "dagen", "weken", "maanden", "jaren"}
)

#: Abbreviations with a "/" that is no "per": Dutch "t/m" (up to and including), "m/v".
SLASH_ABBREVIATIONS: Final = ("t/m", "m/v")

#: A column header made of these words, with one of :data:`UNIT_COLUMN_WORDS` among them, is a
#: unit column ("Unit", "Price unit", "Eenheid", "Per"); "Content per unit" is not.
UNIT_COLUMN_WORDS: Final = frozenset(
    {"unit", "units", "uom", "per", "eenheid", "prijseenheid", "verkoopeenheid"}
)
UNIT_COLUMN_FILLER: Final = frozenset(
    {"price", "prijs", "sales", "verkoop", "order", "of", "measure", "in"}
)

#: Words that label a number as a period, not a value ("period 3", "week 12", "jaar 2010").
PERIOD_WORDS: Final = frozenset(
    {
        "period",
        "periode",
        "week",
        "wk",
        "month",
        "maand",
        "quarter",
        "kwartaal",
        "year",
        "jaar",
        "day",
        "dag",
        "no",
        "nr",
    }
)
