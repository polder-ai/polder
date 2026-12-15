"""Compute average, sum, minimum, maximum and change over the values read, with ``Decimal``.

Sum, minimum, maximum and change are exact. An average that does not end (a sum divided by 13)
carries :data:`PRECISION` significant digits. Nothing is rounded until display, and display
rounds half-up: at least ``display_decimals`` decimals, more when the values were written with
more (the most common count among them), so ``0.214`` is not shown as ``0.21``.

Currencies and units are never mixed:

- values in two different currencies refuse the whole calculation (``mixed_currency``), and so
  do two different units (``mixed_unit``), or, among the values counted, one unit as a price
  per it in one document and as an amount of it in another (``unit_kind``: "Prijs per kg" and
  "Gewicht (kg)"). A value whose document does not say which goes with either;
- next to values with a currency, a value without one is not counted: its document becomes
  ``currency_unknown`` (likewise ``unit_unknown``). The figures then hold only values that
  name the same currency and unit.

When the request named no measure and any document held more than one value that could be
meant (``ambiguous``: a row with a price per kg and a price per ton), the refusal is
``measure_missing``, even when other documents gave a single value: the values are there, but
the question did not say which one to take, and figures over the other documents only would
look complete while they are not. Otherwise, without any value left there is nothing to
compute (``no_values``).

"change" is the last used value minus the first, with the percentage against the first value
(none when that is 0). It needs the documents in a known order (``ordered``: the gateway sorted
them by the period or date in their names) and two values; otherwise it is left out with the
note ``change_order_unclear`` or ``change_needs_two_values``, and when it was the only
operation that note is the refusal.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from decimal import Context, Decimal, localcontext
from typing import Final

from polder_agent_filesystem.projects.calculation.numbers import decimals_of, display
from polder_agent_filesystem.projects.calculation.rows import (
    AMBIGUOUS,
    CURRENCY_UNKNOWN,
    UNIT_UNKNOWN,
    USED,
)

#: The operations a request may ask for, in the contract's spelling.
OPERATIONS: Final = ("average", "sum", "min", "max", "change")

#: Significant digits of a quotient (an average, a percentage).
PRECISION: Final = 50

#: Refusal codes of the contract.
REFUSAL_MIXED_CURRENCY: Final = "mixed_currency"
REFUSAL_MIXED_UNIT: Final = "mixed_unit"
REFUSAL_NO_VALUES: Final = "no_values"
REFUSAL_MEASURE_MISSING: Final = "measure_missing"

#: Notes, and refusals when change was the only operation.
NOTE_CHANGE_ORDER_UNCLEAR: Final = "change_order_unclear"
NOTE_CHANGE_NEEDS_TWO: Final = "change_needs_two_values"

_HUNDRED: Final = Decimal(100)


@dataclass(frozen=True)
class Row:
    """One document's outcome: its status and, when ``used``, its value."""

    document_id: str
    status: str
    value: Decimal | None = None
    currency: str | None = None
    unit: str | None = None
    excerpt: str | None = None
    #: ``per`` (a price per ``unit``) or ``quantity`` (an amount of it); None without a unit or
    #: when the document does not say which.
    unit_kind: str | None = None


@dataclass(frozen=True)
class Figure:
    """One computed result."""

    operation: str
    value: Decimal
    display: str
    #: min and max: every document with that value, in order.
    document_ids: tuple[str, ...] = ()
    #: change: the first and the last document with a value.
    from_document_id: str | None = None
    to_document_id: str | None = None
    #: change: against the first value; None when that is 0.
    percent: Decimal | None = None
    percent_display: str | None = None


@dataclass
class Outcome:
    """Everything :func:`compute` found; ``rows`` with the currency and unit exclusions."""

    rows: list[Row]
    results: list[Figure] = field(default_factory=list)
    currency: str | None = None
    unit: str | None = None
    unit_kind: str | None = None
    used: int = 0
    decimals: int = 0
    refusal: str | None = None
    notes: list[str] = field(default_factory=list)


def common_decimals(values: Sequence[Decimal], minimum: int) -> int:
    """Display decimals: the most common count of decimals in ``values``, at least ``minimum``."""
    if not values:
        return minimum
    counts = Counter(decimals_of(v) for v in values)
    # The most common count; on a tie the smaller one.
    common = min(counts, key=lambda d: (-counts[d], d))
    return max(minimum, common)


def _exclude_unlabelled(rows: list[Row]) -> list[Row]:
    """Rows without the currency or unit the other used rows name become excluded."""
    used = [r for r in rows if r.status == USED]
    has_currency = any(r.currency for r in used)
    has_unit = any(r.unit for r in used)
    out: list[Row] = []
    for row in rows:
        if row.status == USED and has_currency and not row.currency:
            row = replace(row, status=CURRENCY_UNKNOWN, value=None, excerpt=None)
        elif row.status == USED and has_unit and not row.unit:
            row = replace(row, status=UNIT_UNKNOWN, value=None, excerpt=None)
        out.append(row)
    return out


def compute(
    rows: Sequence[Row],
    operations: Sequence[str],
    *,
    ordered: bool,
    display_decimals: int,
    percent_decimals: int,
    language: str,
    measure_named: bool = True,
) -> Outcome:
    """The results of ``operations`` over the ``used`` rows (see the module docstring).

    ``measure_named``: the request named the measure; without one, any document with several
    values refuses the calculation with ``measure_missing``.
    """
    if not measure_named and any(r.status == AMBIGUOUS for r in rows):
        return Outcome(list(rows), refusal=REFUSAL_MEASURE_MISSING)
    first_used = [r for r in rows if r.status == USED and r.value is not None]
    currencies = {r.currency for r in first_used if r.currency}
    units = {r.unit for r in first_used if r.unit}
    if len(currencies) > 1:
        return Outcome(list(rows), refusal=REFUSAL_MIXED_CURRENCY)
    if len(units) > 1:
        return Outcome(list(rows), refusal=REFUSAL_MIXED_UNIT)
    checked = _exclude_unlabelled(list(rows))
    used = [r for r in checked if r.status == USED and r.value is not None]
    # Only the values counted: one excluded for its missing currency does not mix kinds.
    unit_kinds = {r.unit_kind for r in used if r.unit and r.unit_kind}
    if len(unit_kinds) > 1:
        return Outcome(list(rows), refusal=REFUSAL_MIXED_UNIT)
    outcome = Outcome(checked, used=len(used))
    if not used:
        outcome.refusal = REFUSAL_NO_VALUES
        return outcome
    outcome.currency = next(iter(currencies), None)
    outcome.unit = next(iter(units), None)
    # At most one kind here: two were refused above.
    outcome.unit_kind = next(iter(unit_kinds), None)

    values: list[Decimal] = [r.value for r in used if r.value is not None]
    decimals = common_decimals(values, display_decimals)
    outcome.decimals = decimals

    def shown(value: Decimal, *, signed: bool = False) -> str:
        return display(value, decimals, language, signed=signed)

    with localcontext(Context(prec=PRECISION)):
        total = sum(values, Decimal(0))
        for operation in dict.fromkeys(operations):
            if operation == "sum":
                outcome.results.append(Figure("sum", total, shown(total)))
            elif operation == "average":
                average = total / len(values)
                outcome.results.append(Figure("average", average, shown(average)))
            elif operation in ("min", "max"):
                pick = min(values) if operation == "min" else max(values)
                where = tuple(r.document_id for r in used if r.value == pick)
                outcome.results.append(Figure(operation, pick, shown(pick), document_ids=where))
            elif operation == "change":
                if not ordered:
                    outcome.notes.append(NOTE_CHANGE_ORDER_UNCLEAR)
                    continue
                if len(values) < 2:
                    outcome.notes.append(NOTE_CHANGE_NEEDS_TWO)
                    continue
                first, last = values[0], values[-1]
                change = last - first
                percent = None if first == 0 else change / abs(first) * _HUNDRED
                percent_text = (
                    None
                    if percent is None
                    else display(percent, percent_decimals, language, signed=True)
                )
                outcome.results.append(
                    Figure(
                        "change",
                        change,
                        shown(change, signed=True),
                        from_document_id=used[0].document_id,
                        to_document_id=used[-1].document_id,
                        percent=percent,
                        percent_display=percent_text,
                    )
                )
    if not outcome.results and outcome.notes:
        outcome.refusal = outcome.notes[0]
    return outcome
