"""Numbers in document text for calculations (#319): notation, currencies, units, display."""

from __future__ import annotations

import time
from decimal import Decimal

import pytest

from polder_agent_filesystem.projects.calculation.numbers import (
    AMBIGUOUS,
    COMMA,
    DOT,
    amount_marks,
    cell_number,
    decimal_mark,
    decimals_of,
    display,
    exact,
    find_numbers,
    format_currency,
    format_decimals,
    format_is_percent,
    format_is_scaled,
    from_cell,
    number_marks,
    per_units,
    price_bases,
    read_digits,
    with_decimals,
)


@pytest.mark.parametrize(
    ("body", "mark", "expected"),
    [
        ("1234", None, Decimal("1234")),
        ("1.234,56", None, Decimal("1234.56")),  # Dutch
        ("1,234.56", None, Decimal("1234.56")),  # English
        ("12,5", None, Decimal("12.5")),
        ("12.5", None, Decimal("12.5")),
        ("0,214", None, Decimal("0.214")),  # a leading 0 is never a group
        ("0.214", None, Decimal("0.214")),
        ("1234,567", None, Decimal("1234.567")),  # four digits before: no grouping
        ("1.234.567", None, Decimal("1234567")),  # a repeated mark groups
        ("1,234,567", None, Decimal("1234567")),
        ("1.234.567,89", None, Decimal("1234567.89")),
        ("1\u00a0234,56", None, Decimal("1234.56")),  # no-break space groups
        ("1\u202f234.56", None, Decimal("1234.56")),
        ("1.234", None, AMBIGUOUS),
        ("1,234", None, AMBIGUOUS),
        ("1.234", COMMA, Decimal("1234")),  # a Dutch document: grouping
        ("1.234", DOT, Decimal("1.234")),  # an English document: decimals
        ("1,234", COMMA, Decimal("1.234")),
        ("1,234", DOT, Decimal("1234")),
        ("1.2.3", None, None),  # a version, not a number
        ("12,34,5", None, None),
        ("1.23,4", None, None),
        ("1,234.5.6", None, None),
    ],
)
def test_digits_read_as_decimal(body, mark, expected):
    value = read_digits(body, mark)
    if expected is AMBIGUOUS:
        assert value is AMBIGUOUS
    else:
        assert value == expected


def test_no_float_ever_sneaks_in():
    for token in find_numbers("€ 0,1 | 0.2 | 1.234,5 | 7", COMMA):
        assert type(token.value) is Decimal
    assert exact(read_digits("0,1", None) + read_digits("0,2", None)) == "0.3"  # type: ignore[operator]


@pytest.mark.parametrize(
    ("text", "values"),
    [
        ("28-01-2010", []),  # a date
        ("28.01.2010", []),
        ("2010/01/28", []),
        ("Example grain A2 and P3", []),  # inside words
        ("v1.2.3", []),
        ("-5 and \u22123", [Decimal(-5), Decimal(-3)]),
        ("0.214kg", [Decimal("0.214")]),
        ("ends with 0,214.", [Decimal("0.214")]),
    ],
)
def test_what_counts_as_a_number(text, values):
    assert [t.value for t in find_numbers(text, None)] == values


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Prijs per kg", {"kg"}),
        ("Prijs/kg", {"kg"}),
        ("€ / ton", {"t"}),
        ("2,40 per kg", {"kg"}),
        ("Gewicht (kg)", set()),
        ("12,5 kg", set()),
        ("Prijs per 100 kg", set()),
        ("Omzet €m", set()),
    ],
)
def test_a_unit_after_per_or_a_slash_is_what_a_value_is_given_per(text, expected):
    assert per_units(text) == expected


def test_currencies_and_units_next_to_a_number():
    (token,) = find_numbers("€ 0,214 per kg", None)
    assert (token.value, token.currency, token.unit) == (Decimal("0.214"), "EUR", "kg")
    (token,) = find_numbers("USD 1,234.50", None)
    assert (token.currency, token.value) == ("USD", Decimal("1234.50"))
    (token,) = find_numbers("12,5 euro/l", None)
    assert (token.currency, token.unit) == ("EUR", "l")
    (token,) = find_numbers("12%", None)
    assert token.unit == "%"
    (token,) = find_numbers("0.30 $", None)
    assert token.currency == "USD"


def test_a_number_after_a_period_word_is_a_label():
    tokens = find_numbers("Period 3: 12 kg, week 7, jaar 2010", None)
    assert [(t.value, t.label) for t in tokens] == [
        (Decimal(3), True),
        (Decimal(12), False),
        (Decimal(7), True),
        (Decimal(2010), True),
    ]


def test_amounts_decide_the_decimal_mark_only_when_they_agree():
    dutch = ["€ 0,214", "1.234,56 EUR", "€12,5"]
    english = ["€ 0.214", "USD 1,234.56"]
    assert decimal_mark(amount_marks(dutch)) == COMMA
    assert decimal_mark(amount_marks(english)) == DOT
    assert decimal_mark(amount_marks(["€ 1.234", "€ 1,234"])) is None  # nothing unambiguous
    assert decimal_mark(amount_marks(["€ 12,5", "€ 12,5", "€ 12.5"])) is None  # no majority
    assert decimal_mark(amount_marks(["1.250,-"])) == COMMA


@pytest.mark.parametrize(
    "text",
    [
        "Bereikbaar van 8.30 tot 17.00 uur",
        "Prijslijst versie 2.1",
        "1.5 m",
        "1.5 € 20",  # the currency belongs to the number after it
        "Kosten 12,50 EUR 8.30",  # the currency could be either number's
        "Delivery 15,00 EUR 8.30 uur",
        "Fertilizer 12,50 EUR 2.5 kg bag",
        "Korting 2,5%",
    ],
)
def test_a_number_that_is_no_amount_shows_no_notation(text):
    assert amount_marks([text]) == frozenset()


def test_a_currency_between_two_numbers_makes_neither_an_amount():
    assert amount_marks(["Kosten 12,50 EUR 8.30"]) == frozenset()
    assert amount_marks(["€ 12,50 € 8.30"]) == {COMMA}  # the second € may end the first amount
    assert amount_marks(["12,- EUR 8.30"]) == {COMMA}
    assert amount_marks(["Delivery EUR 8.30 uur"]) == {DOT}  # a currency on its own still counts


def test_the_numbers_of_a_column_show_their_notation_without_a_currency():
    assert number_marks(["0,214", "12"]) == {COMMA}
    # A date or a version is no number, so it shows no mark.
    assert number_marks(["28.01.2010", "v1.2.3", "0,5"]) == {COMMA}


def test_a_whole_amount_reads_in_its_own_notation():
    assert [t.value for t in find_numbers("€ 1.250,-", None)] == [Decimal(1250)]


@pytest.mark.parametrize(
    "text",
    [
        "Price per 100 kg",
        "per 1.000 stuks",
        "price per 100 g",
        "Price per 100",
        "€/100",
        "EUR / 100 kg",
        "Prijs per 1 000 stuks",
    ],
)
def test_a_number_other_than_one_after_per_is_a_price_basis(text):
    assert price_bases(text)


@pytest.mark.parametrize(
    "text",
    [
        "Price per kg",
        "Price per 1 kg",
        "Prices per 15 March 2026",
        "Prijzen per 15 maart",
        "Prices per 01-03-2026",
        "Prices per 2026",
        "Prices per supplier",
        "Price list, period 03",
        "Model KS/200",
        "Open 24/7",
    ],
)
def test_a_date_a_code_or_one_unit_is_no_price_basis(text):
    assert price_bases(text) == []


def test_a_cell_is_a_number_only_with_nothing_else_around_it():
    for text, value, currency, unit in [
        ("€ 0,214", Decimal("0.214"), "EUR", None),
        ("0,214 / kg", Decimal("0.214"), None, "kg"),
        ("EUR 12", Decimal(12), "EUR", None),
        ("12 %", Decimal(12), None, "%"),
    ]:
        token = cell_number(text, COMMA)
        assert token is not None, text
        assert (token.value, token.currency, token.unit) == (value, currency, unit)
    for text in ("Period 3", "2 x 0,5", "Example grain A2", "about 12", "12 and 13"):
        assert cell_number(text, COMMA) is None, text
    ambiguous = cell_number("1.234", None)
    assert ambiguous is not None
    assert ambiguous.value is None


def test_a_spreadsheet_number_is_the_decimal_its_float_stands_for():
    assert from_cell(0.214) == Decimal("0.214")
    assert from_cell(1234.5) == Decimal("1234.5")
    assert from_cell(0.1 + 0.2) == Decimal("0.3")  # a formula's float artifact
    assert from_cell(12) == Decimal(12)
    assert from_cell(1e20) == Decimal("1E+20")
    assert exact(from_cell(1e20)) == "100000000000000000000"
    assert with_decimals(Decimal("0.21"), 3) == Decimal("0.210")
    assert str(with_decimals(Decimal("0.21"), 3)) == "0.210"
    assert str(with_decimals(Decimal("0.2145"), 2)) == "0.2145"  # never rounded away


@pytest.mark.parametrize(
    ("number_format", "currency", "decimals", "percent"),
    [
        ("General", None, None, False),
        ("0.000", None, 3, False),
        ("#,##0", None, 0, False),
        ('"€" #,##0.000', "EUR", 3, False),
        ("[$€-413] #,##0.00", "EUR", 2, False),
        ("#,##0.00 [$EUR]", "EUR", 2, False),
        ('"$"#,##0.00;[Red]-"$"#,##0.00', "USD", 2, False),
        ("[$CHF] #,##0.00", "CHF", 2, False),
        ("0.0%", None, 1, True),
        ('"€" 0.00 "$"', None, 2, False),  # two currencies: none
    ],
)
def test_number_formats(number_format, currency, decimals, percent):
    assert format_currency(number_format) == currency
    assert format_decimals(number_format) == decimals
    assert format_is_percent(number_format) is percent


def test_display_rounds_half_up_in_the_language_notation():
    assert display(Decimal("1234.565"), 2, "en") == "1,234.57"
    assert display(Decimal("1234.565"), 2, "nl") == "1.234,57"
    assert display(Decimal("0.2145"), 3, "en") == "0.215"  # half-up, not half-even
    assert display(Decimal("0.2125"), 3, "en") == "0.213"
    assert display(Decimal("-0.001"), 2, "en") == "0.00"  # no negative zero
    assert display(Decimal("0.007"), 3, "en", signed=True) == "+0.007"
    assert display(Decimal("-0.007"), 3, "nl", signed=True) == "-0,007"


def test_exact_strings_and_decimals():
    assert exact(Decimal("1E+1")) == "10"
    assert exact(Decimal("0.2140")) == "0.2140"
    assert decimals_of(Decimal("0.214")) == 3
    assert decimals_of(Decimal("12")) == 0


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("(500)", Decimal(-500)),
        ("(1.234,50)", Decimal("-1234.50")),
        ("-\u20ac 500", Decimal(-500)),
        ("\u2212\u20ac 3", Decimal(-3)),
        ("EUR -12,50", Decimal("-12.50")),
        ("500-", Decimal(-500)),
        ("\u20ac (500)", Decimal(-500)),
        ("(\u20ac 500)", Decimal(-500)),
        ("- 500", None),
        ("Wheat: - 500", None),
        ("-(500)", None),
        ("(-500)", None),
        ("Wheat - 500", Decimal(500)),  # a dash after a label
        ("\u20ac 12,-", Decimal(12)),  # a Dutch whole amount
        ("500-ton", Decimal(500)),
    ],
)
def test_negative_numbers_in_every_accounting_form(text, expected):
    tokens = find_numbers(text, ",")
    assert len(tokens) == 1
    assert tokens[0].value == expected


def test_currency_is_found_around_a_parenthesis():
    (token,) = find_numbers("\u20ac (500)", ",")
    assert token.currency == "EUR"


@pytest.mark.parametrize(
    ("number_format", "scaled"),
    [
        ("#,##0,", True),
        ("#,##0.0,,", True),
        ('0.0,,"M"', True),
        ('0.0"k"', True),
        ('#,##0 "mln"', True),
        ("#,##0", False),
        ("#,##0.00", False),
        ('"\u20ac" #,##0.00', False),
        ("0.0%", False),
        ("General", False),
    ],
)
def test_a_number_format_in_thousands_or_millions(number_format, scaled):
    assert format_is_scaled(number_format) is scaled


@pytest.mark.parametrize(
    "text",
    [
        "EURO500 -",
        "500 EUR -",
        "500 -",
        "EURO 500 EURO -",
        "500 EUR-",
        "500 per kg -",
        "Wheat: 500 \u2212",
    ],
)
def test_a_minus_set_apart_after_a_value_is_ambiguous(text):
    (token,) = find_numbers(text.replace("EURO", "\u20ac"), ",")
    assert token.value is None


@pytest.mark.parametrize(
    ("text", "values"),
    [
        ("\u20ac 12,-", [12]),
        ("\u20ac 12,- per kg", [12]),
        ("500 - 600", [500, 600]),  # a range
        ("500 - net", [500]),
    ],
)
def test_a_dash_that_is_no_trailing_minus_stays_positive(text, values):
    assert [t.value for t in find_numbers(text, ",")] == [Decimal(v) for v in values]


def test_a_sign_far_from_its_number_by_white_space_is_still_seen():
    gap = " " * 200
    assert find_numbers(f"-{gap}500", ",")[0].value is None
    assert find_numbers(f"({gap}500{gap})", ",")[0].value == Decimal(-500)


def test_a_long_line_with_many_numbers_is_read_in_linear_time():
    text = "\u20ac 3 " * 20_000
    started = time.perf_counter()
    assert len(find_numbers(text, ",")) == 20_000
    assert time.perf_counter() - started < 5  # quadratic work takes minutes
