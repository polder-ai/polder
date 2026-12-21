"""Computing over the values read (#319): exact Decimal results, refusals, display figures."""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal

import pytest

from polder_agent_filesystem.projects.calculation.compute import (
    CURRENCY_UNKNOWN,
    NOTE_CHANGE_NEEDS_TWO,
    NOTE_CHANGE_ORDER_UNCLEAR,
    PRECISION,
    REFUSAL_MIXED_CURRENCY,
    REFUSAL_MIXED_UNIT,
    REFUSAL_NO_VALUES,
    UNIT_UNKNOWN,
    Row,
    compute,
)
from polder_agent_filesystem.projects.calculation.numbers import exact

#: Thirteen made-up four-weekly prices per kg of "Example grain A"; their average is 0.214.
PRICES = [
    "0.205",
    "0.208",
    "0.198",
    "0.210",
    "0.212",
    "0.215",
    "0.214",
    "0.216",
    "0.219",
    "0.220",
    "0.231",
    "0.222",
    "0.212",
]
ALL = ("average", "sum", "min", "max", "change")


def _rows(values=PRICES, currency="EUR", unit="kg") -> list[Row]:
    return [
        Row(f"doc-{i:02d}", "used", Decimal(v), currency, unit) for i, v in enumerate(values, 1)
    ]


def _run(rows, operations=ALL, language="en", display_decimals=2, ordered=True):
    return compute(
        rows,
        operations,
        ordered=ordered,
        display_decimals=display_decimals,
        percent_decimals=1,
        language=language,
    )


def test_the_average_of_13_values_is_exact():
    outcome = _run(_rows())
    figures = {f.operation: f for f in outcome.results}
    assert figures["average"].value == Decimal("0.214")
    assert exact(figures["average"].value) == "0.214"
    assert figures["sum"].value == Decimal("2.782")
    assert (figures["min"].value, figures["min"].document_ids) == (Decimal("0.198"), ("doc-03",))
    assert (figures["max"].value, figures["max"].document_ids) == (Decimal("0.231"), ("doc-11",))
    assert figures["change"].value == Decimal("0.007")
    assert (figures["change"].from_document_id, figures["change"].to_document_id) == (
        "doc-01",
        "doc-13",
    )
    assert [f.operation for f in outcome.results] == list(ALL)
    assert (outcome.used, outcome.currency, outcome.unit, outcome.refusal) == (
        13,
        "EUR",
        "kg",
        None,
    )
    assert outcome.notes == []


def test_display_keeps_the_decimals_the_values_were_written_with():
    outcome = _run(_rows())
    figures = {f.operation: f for f in outcome.results}
    assert outcome.decimals == 3  # not display_decimals' 2: 0.214 is not shown as 0.21
    assert figures["average"].display == "0.214"
    assert figures["change"].display == "+0.007"
    assert figures["change"].percent_display == "+3.4"
    assert figures["change"].percent is not None
    assert figures["change"].percent.quantize(Decimal("0.0001")) == Decimal("3.4146")
    # One float artifact among them does not drive the decimals up.
    values = [*PRICES[:-1], "0.21200000000000002"]
    assert _run(_rows(values)).decimals == 3


def test_an_average_that_does_not_end_is_rounded_only_on_display():
    outcome = _run(_rows(["1", "1", "2"]), ("average",))
    (average,) = outcome.results
    assert exact(average.value) == "1." + "3" * (PRECISION - 1)  # not 1.33
    assert average.display == "1.33"
    assert _run(_rows(["1", "1", "2"]), ("average",), "nl").results[0].display == "1,33"


def test_two_currencies_are_refused():
    rows = [*_rows()[:5], Row("doc-usd", "used", Decimal("0.3"), "USD", "kg")]
    outcome = _run(rows)
    assert outcome.refusal == REFUSAL_MIXED_CURRENCY
    assert outcome.results == []


def test_two_units_are_refused():
    rows = [*_rows()[:5], Row("doc-t", "used", Decimal("214"), "EUR", "t")]
    assert _run(rows).refusal == REFUSAL_MIXED_UNIT


def test_one_kind_of_unit_is_carried_to_the_outcome():
    rows = [replace(r, unit_kind="per") for r in _rows(["2.40", "2.60"], currency=None)]
    outcome = _run(rows, ("average",))
    assert (outcome.refusal, outcome.unit, outcome.unit_kind) == (None, "kg", "per")
    assert _run(_rows(["1", "2"], currency=None, unit=None), ("sum",)).unit_kind is None


def test_a_price_per_kg_and_a_quantity_in_kg_are_refused():
    rows = _rows(["2.40", "2.60"], currency=None)
    mixed = [replace(rows[0], unit_kind="per"), replace(rows[1], unit_kind="quantity")]
    outcome = _run(mixed, ("average",))
    assert (outcome.refusal, outcome.results) == (REFUSAL_MIXED_UNIT, [])


def test_a_kind_of_unit_on_a_value_not_counted_does_not_mix():
    # The second value has no currency, so it is not counted: its kind mixes nothing.
    priced = replace(_rows(["2.40"])[0], unit_kind="per")
    other = replace(_rows(["9.99"], currency=None)[0], document_id="doc-02", unit_kind="quantity")
    outcome = _run([priced, other], ("average",))
    assert (outcome.refusal, outcome.used, outcome.unit_kind) == (None, 1, "per")
    assert [r.status for r in outcome.rows] == ["used", CURRENCY_UNKNOWN]
    assert outcome.results[0].value == Decimal("2.40")


def test_a_value_without_the_currency_or_unit_of_the_others_is_excluded():
    rows = _rows()[:3] + _rows(["9.99"], currency=None) + _rows(["8.88"], unit=None)
    outcome = _run(rows, ("average",))
    assert outcome.refusal is None
    assert (outcome.currency, outcome.unit, outcome.used) == ("EUR", "kg", 3)
    assert [r.status for r in outcome.rows] == ["used"] * 3 + [CURRENCY_UNKNOWN, UNIT_UNKNOWN]
    assert outcome.rows[3].value is None
    assert outcome.results[0].display == "0.204"  # (0.205 + 0.208 + 0.198) / 3, no 9.99


def test_values_without_any_currency_are_counted_together():
    outcome = _run(_rows(["1", "2"], currency=None, unit=None), ("sum",))
    assert (outcome.refusal, outcome.currency, outcome.results[0].value) == (None, None, 3)


def test_min_and_max_name_every_document_with_that_value():
    (low,) = _run(_rows(["0.2", "0.1", "0.1"]), ("min",)).results
    assert low.document_ids == ("doc-02", "doc-03")


def test_rows_that_are_not_used_do_not_count():
    rows = [*_rows(), Row("doc-x", "ambiguous"), Row("doc-y", "not_found")]
    outcome = _run(rows, ("average",))
    assert outcome.used == 13
    assert outcome.results[0].value == Decimal("0.214")


def test_without_values_there_is_nothing_to_compute():
    assert _run([Row("a", "not_found"), Row("b", "unreadable")]).refusal == REFUSAL_NO_VALUES
    assert _run([]).refusal == REFUSAL_NO_VALUES


def test_change_is_last_minus_first_in_row_order():
    outcome = _run(_rows(["0.30", "0.10", "0.20"]), ("change",))
    (change,) = outcome.results
    assert change.value == Decimal("-0.10")
    assert (change.display, change.percent_display) == ("-0.10", "-33.3")


def test_change_from_zero_has_no_percentage_and_one_value_has_no_change():
    (change,) = _run(_rows(["0", "0.5"]), ("change",)).results
    assert (change.percent, change.display) == (None, "+0.50")
    outcome = _run(_rows(["0.5"]), ("change", "average"))
    assert [f.operation for f in outcome.results] == ["average"]
    assert outcome.notes == [NOTE_CHANGE_NEEDS_TWO]


@pytest.mark.parametrize(("language", "shown"), [("en", "1,234.50"), ("nl", "1.234,50")])
def test_large_sums_are_grouped_in_the_language_notation(language, shown):
    (total,) = _run(_rows(["1000.25", "234.25"]), ("sum",), language).results
    assert total.display == shown
    assert exact(total.value) == "1234.50"


def test_change_without_the_period_order_is_left_out():
    outcome = _run(_rows(["0.30", "0.10"]), ("average", "change"), ordered=False)
    assert [f.operation for f in outcome.results] == ["average"]
    assert (outcome.notes, outcome.refusal) == ([NOTE_CHANGE_ORDER_UNCLEAR], None)
    only = _run(_rows(["0.30", "0.10"]), ("change",), ordered=False)
    assert (only.results, only.refusal) == ([], NOTE_CHANGE_ORDER_UNCLEAR)
    assert _run(_rows(["0.5"]), ("change",)).refusal == NOTE_CHANGE_NEEDS_TWO
