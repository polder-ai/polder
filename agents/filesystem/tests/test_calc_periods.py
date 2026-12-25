"""A calculation over a selection of periods (#353): the question's periods, and each document's.

Pure functions, no model and no documents: :func:`model.selection_of` reads the periods of a
question by rules (English and Dutch), :func:`periods.select` says per document key whether it
is in them.
"""

from __future__ import annotations

import pytest

from polder_agent_filesystem.projects.calculation.model import (
    REFUSAL_PERIOD_UNSUPPORTED,
    CalculationRequest,
    selection_of,
    validate_request,
)
from polder_agent_filesystem.projects.calculation.periods import (
    IN,
    KIND_FIRST,
    KIND_LAST,
    KIND_MONTHS,
    KIND_NUMBERS,
    OUT,
    UNKNOWN,
    UNRESOLVED,
    PeriodKey,
    PeriodSelection,
    select,
)

ITEM = "Example grain A"
EN = "What is the average price of Example grain A"
NL = "Wat is de gemiddelde prijs van Example grain A"


def months(*values: int, year: int | None = None) -> frozenset[tuple[int | None, int]]:
    return frozenset((year, m) for m in values)


@pytest.mark.parametrize(
    ("question", "expected"),
    [
        # Months, with and without a year.
        ("What is the average price of Example grain A in March?", months(3)),
        ("Wat is de gemiddelde prijs van Example grain A in maart?", months(3)),
        ("What is the average price of Example grain A in March 2026?", months(3, year=2026)),
        ("What is the average price of Example grain A in May?", months(5)),
        # Several months, and ranges (inclusive).
        ("What is the average price of Example grain A in March and April?", months(3, 4)),
        ("What is the average price of Example grain A from March to June?", months(3, 4, 5, 6)),
        ("What is the average price of Example grain A in March-June?", months(3, 4, 5, 6)),
        (
            "What is the average price of Example grain A between March and June 2026?",
            months(3, 4, 5, 6, year=2026),
        ),
        (
            "Wat is de gemiddelde prijs van Example grain A van maart tot en met juni?",
            months(3, 4, 5, 6),
        ),
        ("Wat is de gemiddelde prijs van Example grain A van maart t/m juni?", months(3, 4, 5, 6)),
        (
            "What is the total of Example grain A from November 2025 to February 2026?",
            frozenset({(2025, 11), (2025, 12), (2026, 1), (2026, 2)}),
        ),
        # Quarters.
        ("What is the average price of Example grain A in Q3?", months(7, 8, 9)),
        (
            "What is the average price of Example grain A in the third quarter of 2026?",
            months(7, 8, 9, year=2026),
        ),
        ("Wat is de gemiddelde prijs van Example grain A in het derde kwartaal?", months(7, 8, 9)),
        ("Wat is de gemiddelde prijs van Example grain A in kwartaal 2?", months(4, 5, 6)),
        # Years.
        (
            "What is the average price of Example grain A in 2025?",
            months(*range(1, 13), year=2025),
        ),
        (
            "Wat is de gemiddelde prijs van Example grain A over alle periodes van 2024?",
            months(*range(1, 13), year=2024),
        ),
        # The one year the question names goes with its months.
        (
            "What is the average price of Example grain A in 2026 in March and April?",
            months(3, 4, year=2026),
        ),
    ],
)
def test_calendar_periods_are_read_in_english_and_dutch(question, expected):
    selection = selection_of(question, ITEM)
    assert selection == PeriodSelection(KIND_MONTHS, months=expected), selection


@pytest.mark.parametrize(
    ("question", "kind", "count", "exclude"),
    [
        (EN + " in the first six periods?", KIND_FIRST, 6, False),
        (NL + " in de eerste zes periodes?", KIND_FIRST, 6, False),
        (EN + " over the first 3 periods?", KIND_FIRST, 3, False),
        (EN + " over the last two lists?", KIND_LAST, 2, False),
        (NL + " in de laatste twee prijslijsten?", KIND_LAST, 2, False),
        ("What is the average price of Example grain A in the latest list?", KIND_LAST, 1, False),
        (NL + " in de laatste lijst?", KIND_LAST, 1, False),
        (EN + " over all lists except the first?", KIND_FIRST, 1, True),
        (EN + " over all periods except the last?", KIND_LAST, 1, True),
        (NL + " behalve de eerste lijst?", KIND_FIRST, 1, True),
        (NL + " over alle periodes behalve de eerste twee?", KIND_FIRST, 2, True),
        (EN + " over all lists but the last?", KIND_LAST, 1, True),
    ],
)
def test_positions_and_exclusions_are_read(question, kind, count, exclude):
    selection = selection_of(question, ITEM)
    assert selection == PeriodSelection(kind, count=count, exclude=exclude), selection


@pytest.mark.parametrize(
    ("question", "noun", "numbers", "year"),
    [
        ("Wat is de gemiddelde prijs van Example grain A in periode 3?", "period", {3}, None),
        ("Wat is de gemiddelde prijs van Example grain A in periode drie?", "period", {3}, None),
        ("What is the average price of Example grain A in periods 3-5?", "period", {3, 4, 5}, None),
        (
            "What is the average price of Example grain A from period 3 to period 5 of 2026?",
            "period",
            {3, 4, 5},
            2026,
        ),
        ("What is the total of Example grain A in P4?", "period", {4}, None),
        ("Wat is het totaal van Example grain A in week 12?", "week", {12}, None),
    ],
)
def test_period_numbers_are_read(question, noun, numbers, year):
    selection = selection_of(question, ITEM)
    expected = PeriodSelection(KIND_NUMBERS, noun=noun, numbers=frozenset(numbers), year=year)
    assert selection == expected, selection


@pytest.mark.parametrize(
    "question",
    [
        "What is the average price of Example grain A?",
        "Wat is de gemiddelde prijs van Example grain A?",
        "How much did Example grain A rise from the first period to the last?",
        "Hoeveel steeg Example grain A van de eerste tot en met de laatste lijst?",
        "What is the average price of Example grain A over all periods?",
        "What may the average price of Example grain A be?",  # "may" is no month here
    ],
)
def test_a_question_without_periods_selects_nothing(question):
    assert selection_of(question, ITEM) is None


@pytest.mark.parametrize(
    "question",
    [
        # Periods with something the rules do not read: asked back, never guessed (#460).
        "What is the average price of Example grain A in Q3 except August?",
        "Wat is de gemiddelde prijs van Example grain A van maart tot juni?",  # "tot": June?
        "What is the average price of Example grain A in March until June?",
        "What is the average price of Example grain A in 2026-03?",
        "What is the average price of Example grain A in jan?",
        "What is the average price of Example grain A in the first half?",
        "What is the average price of Example grain A over the last three months?",
        "What is the average price of Example grain A since the 2nd list?",
        "Wat is het totaal van Example grain A in de zomer?",
        "What is the average price of Example grain A in the first and the last period?",
        "What is the average price of Example grain A from June to March?",
        "What is the average price of Example grain A in March, 2025 and 2026?",
        "What is the average price of Example grain A in March and period 3?",
    ],
)
def test_periods_the_rules_cannot_read_for_sure_are_unresolved(question):
    assert selection_of(question, ITEM) == UNRESOLVED


def test_a_period_in_the_item_name_selects_nothing():
    assert (
        selection_of("What is the average price of Batch March 2024?", "Batch March 2024") is None
    )
    question = "Wat is de gemiddelde prijs van Eerste Keus graan in maart?"
    assert selection_of(question, "Eerste Keus graan") == PeriodSelection(
        KIND_MONTHS, months=months(3)
    )


def test_a_count_of_periods_next_to_a_month_or_year_must_be_said_plainly():
    answer = {"item": ITEM, "measure": "", "operations": ["average"], "period_filter": True}
    answer["clear"] = True
    question = EN + " over the three periods in 2026?"
    assert validate_request(answer, question, 13) == REFUSAL_PERIOD_UNSUPPORTED
    # As many periods as documents, or a position with its own count, is plain.
    request = validate_request(answer, EN + " over the 13 periods of 2026?", 13)
    assert isinstance(request, CalculationRequest)
    assert request.selection is not None
    request = validate_request(answer, EN + " in the first three periods?", 13)
    assert isinstance(request, CalculationRequest)
    assert request.selection == PeriodSelection(KIND_FIRST, count=3)


# --- the documents ---------------------------------------------------------------------------


def date(year: int, month: int, day: int = 0) -> PeriodKey:
    return PeriodKey("date", (year, month, day))


def test_a_date_is_in_its_month_and_a_quarter_needs_all_three():
    keys = [
        date(2026, 2, 28),
        date(2026, 3),
        PeriodKey("quarter:year", (2026, 1)),  # January to March: partly in "March"
        PeriodKey("quarter:year", (2026, 3)),
        PeriodKey("month:none", (0, 3)),
        None,
    ]
    march = PeriodSelection(KIND_MONTHS, months=months(3))
    assert select(march, keys, ordered=False) == [OUT, IN, UNKNOWN, OUT, IN, UNKNOWN]
    q1 = PeriodSelection(KIND_MONTHS, months=months(1, 2, 3))
    assert select(q1, keys, ordered=False) == [IN, IN, IN, OUT, IN, UNKNOWN]


def test_a_year_in_the_selection_needs_a_year_in_the_name():
    keys = [
        date(2025, 3),
        date(2026, 3),
        PeriodKey("month:none", (0, 3)),
        PeriodKey("period:year", (2026, 4)),  # somewhere in 2026
        PeriodKey("period:year", (2025, 4)),
        PeriodKey("period:none", (0, 4)),
    ]
    march_2026 = PeriodSelection(KIND_MONTHS, months=months(3, year=2026))
    assert select(march_2026, keys, ordered=False) == [OUT, IN, UNKNOWN, UNKNOWN, OUT, UNKNOWN]
    year_2026 = PeriodSelection(KIND_MONTHS, months=months(*range(1, 13), year=2026))
    assert select(year_2026, keys, ordered=False) == [OUT, IN, UNKNOWN, IN, OUT, UNKNOWN]


def test_positions_need_the_order_of_the_periods():
    keys = [PeriodKey("period:none", (0, n)) for n in range(1, 5)]
    first_two = PeriodSelection(KIND_FIRST, count=2)
    assert select(first_two, keys, ordered=True) == [IN, IN, OUT, OUT]
    assert select(first_two, keys, ordered=False) == [UNKNOWN] * 4
    but_last = PeriodSelection(KIND_LAST, count=1, exclude=True)
    assert select(but_last, keys, ordered=True) == [IN, IN, IN, OUT]
    # More periods than documents: the question counts periods the project does not hold.
    assert select(PeriodSelection(KIND_FIRST, count=6), keys, ordered=True) is None


def test_period_numbers_need_a_key_of_the_same_word():
    keys = [
        PeriodKey("period:none", (0, 3)),
        PeriodKey("period:year", (2026, 3)),
        PeriodKey("period:none", (0, 4)),
        PeriodKey("week:none", (0, 3)),
        date(2026, 3),
    ]
    period_3 = PeriodSelection(KIND_NUMBERS, noun="period", numbers=frozenset({3}))
    assert select(period_3, keys, ordered=False) == [IN, IN, OUT, UNKNOWN, UNKNOWN]
    of_2025 = PeriodSelection(KIND_NUMBERS, noun="period", numbers=frozenset({3}), year=2025)
    assert select(of_2025, keys, ordered=False) == [UNKNOWN, OUT, UNKNOWN, UNKNOWN, UNKNOWN]


def test_an_exclusion_keeps_what_cannot_be_told_unknown():
    keys = [date(2026, 7), date(2026, 8), None]
    except_august = PeriodSelection(KIND_MONTHS, months=months(8), exclude=True)
    assert select(except_august, keys, ordered=False) == [IN, OUT, UNKNOWN]
