"""The rules that read a period or file type from a question (#437), and the record test.

Every question here is synthetic. ``TODAY`` is fixed, so months without a year and relative
periods have one answer.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

import pytest

from polder_agent_filesystem.config import Settings, load_config
from polder_agent_filesystem.rag.question_filter import QuestionFilter, recognize

TODAY = date(2026, 12, 21)


def _period(question: str) -> tuple[str | None, str | None]:
    described = recognize(question, TODAY).describe(applied=True)
    return described["date_from"], described["date_to"]


def _types(question: str) -> list[str]:
    return sorted(recognize(question, TODAY).extensions)


# --- periods ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("question", "period"),
    [
        # years
        ("invoices 2025", ("2025-01-01", "2025-12-31")),
        ("2025", ("2025-01-01", "2025-12-31")),
        ("what did we spend in 2024?", ("2024-01-01", "2024-12-31")),
        ("de facturen van 2023", ("2023-01-01", "2023-12-31")),
        ("Jaarverslag 2024", ("2024-01-01", "2024-12-31")),
        ("show me the 2024's figures", ("2024-01-01", "2024-12-31")),
        ("verslag uit '2024'", ("2024-01-01", "2024-12-31")),
        ("omzet 2027", ("2027-01-01", "2027-12-31")),  # next year: a budget is fine
        # several years span from the first to the last
        ("between 2022 and 2024", ("2022-01-01", "2024-12-31")),
        ("2024 vs 2023", ("2023-01-01", "2024-12-31")),
        ("van 2022 tot 2024", ("2022-01-01", "2024-12-31")),
        ("from 2022 to 2024", ("2022-01-01", "2024-12-31")),
        # months
        ("revenue March 2025", ("2025-03-01", "2025-03-31")),
        ("omzet maart 2025", ("2025-03-01", "2025-03-31")),
        ("notulen van 1 maart 2025", ("2025-03-01", "2025-03-31")),
        ("in maart van 2024", ("2024-03-01", "2024-03-31")),
        ("the December 2025 report", ("2025-12-01", "2025-12-31")),
        ("jan 2025", ("2025-01-01", "2025-01-31")),
        ("mrt 2025", ("2025-03-01", "2025-03-31")),
        ("may 2025", ("2025-05-01", "2025-05-31")),
        ("reports in May", ("2026-05-01", "2026-05-31")),
        ("verslagen van maart", ("2026-03-01", "2026-03-31")),
        # relative
        ("since March", ("2026-03-01", None)),
        ("vanaf maart", ("2026-03-01", None)),
        ("sinds 1 maart 2025", ("2025-03-01", None)),
        ("after 2024", ("2024-01-01", None)),
        ("before 2024", (None, "2023-12-31")),
        ("tot en met maart 2025", (None, "2025-03-31")),
        ("last year", ("2025-01-01", "2025-12-31")),
        ("vorig jaar", ("2025-01-01", "2025-12-31")),
        ("this year", ("2026-01-01", "2026-12-31")),
        ("dit jaar", ("2026-01-01", "2026-12-31")),
        ("sinds vorig jaar", ("2025-01-01", None)),
        ("vorige maand", ("2026-11-01", "2026-11-30")),
        ("deze maand", ("2026-12-01", "2026-12-31")),
        ("last quarter", ("2026-07-01", "2026-09-30")),
        ("dit kwartaal", ("2026-10-01", "2026-12-31")),
        # quarters
        ("Q3 2025", ("2025-07-01", "2025-09-30")),
        ("q1-2025", ("2025-01-01", "2025-03-31")),
        ("2025-Q3", ("2025-07-01", "2025-09-30")),
        ("2025 Q4", ("2025-10-01", "2025-12-31")),
        ("third quarter of 2025", ("2025-07-01", "2025-09-30")),
        ("derde kwartaal 2025", ("2025-07-01", "2025-09-30")),
        ("3e kwartaal van 2024", ("2024-07-01", "2024-09-30")),
        ("kwartaal 2 2025", ("2025-04-01", "2025-06-30")),
        ("Q2", ("2026-04-01", "2026-06-30")),
    ],
)
def test_periods_in_english_and_dutch(question: str, period: tuple[str | None, str | None]) -> None:
    assert _period(question) == period


@pytest.mark.parametrize(
    "question",
    [
        # amounts and quantities
        "an invoice of 2025 euro",
        "kost 2025 EUR",
        "€ 2025",
        "€2025",
        "$2000 budget",
        "2000 m2 kantoor",
        "2.025 stuks",
        "2,025 rows",
        "50% of 2000 employees",
        "ongeveer 2000 klanten",
        # codes and numbers that contain a year
        "INV-2024-0042",
        "factuur F2024001",
        "factuurnummer 2024",
        "invoice number 2024",
        "nr 2024",
        "#2024",
        "2024/2025",
        "Q4-2025-001",
        "2024-03-15",
        "postcode 2024",
        # product and item names
        "Office 2019 license",
        "Windows 2000 machines",
        "SQL Server 2019 backup",
        "the Budget 2025 of ACME",
        "model 2020 printer",
        "versie 2023",
        # words that look like months
        "may I see the lease?",
        "Jan de Vries",
        "jan's report",
        "mar a lago",
        # years out of range
        "the 1850 map",
        "strategy 2035",
        # nothing at all
        "where is the lease for the warehouse?",
        "",
    ],
)
def test_no_period_where_none_is_meant(question: str) -> None:
    assert _period(question) == (None, None)


def test_a_contradiction_is_no_period() -> None:
    assert _period("before 2020 and since 2024") == (None, None)


# --- file types ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("question", "types"),
    [
        ("the PDFs about the lease", ["pdf"]),
        ("pdf's van 2025", ["pdf"]),
        ("het pdf-bestand", ["pdf"]),
        ("contracts in PDF", ["pdf"]),
        ("Excel files with the budget", ["xls", "xlsx"]),
        ("het excelbestand met de begroting", ["xls", "xlsx"]),
        ("de Excel van Jan", ["xls", "xlsx"]),
        ("the spreadsheet with hours", ["xls", "xlsx"]),
        ("rekenbladen", ["xls", "xlsx"]),
        ("budget.xlsx", ["xls", "xlsx"]),
        ("xls", ["xls", "xlsx"]),
        ("Word documents about leave", ["doc", "docx"]),
        ("worddocumenten", ["doc", "docx"]),
        ("word-bestand", ["doc", "docx"]),
        ("waar staat de Word van Jan?", ["doc", "docx"]),
        ("contract.docx", ["doc", "docx"]),
        ("text files", ["txt"]),
        ("markdown notes", ["md"]),
        ("html pages", ["htm", "html"]),
        ("PDF or Excel", ["pdf", "xls", "xlsx"]),
        ("the JSON price list", ["json"]),
        ("JSON files from 2025", ["json"]),
        ("prices.json", ["json"]),
        ("de XML-bestanden van de inkooporders", ["xml"]),
        ("the XML invoice workflow", ["xml"]),
        ("JSON or XML", ["json", "xml"]),
    ],
)
def test_file_types(question: str, types: list[str]) -> None:
    assert _types(question) == types


@pytest.mark.parametrize(
    "question",
    [
        "how do I make a pivot table in Excel?",
        "werken met Excel",
        "convert the scan to PDF",
        "opslaan als PDF",
        "convert the report to JSON",
        "opslaan als XML",
        "export the data as JSON",
        "export the report to Word",
        "hoe zet ik een PDF om naar Word?",
        "Word ik betaald in december?",  # Dutch verb form, first in the sentence
        "how many words in the word list",
        "the doc about onboarding",  # a document, not the .doc format
        "an excellent supplier",
        "e-mail from the landlord",  # no e-mail type is indexed
    ],
)
def test_no_file_type_where_none_is_meant(question: str) -> None:
    assert _types(question) == []


def test_period_and_type_together() -> None:
    qfilter = recognize("de pdf's van Q3 2025", TODAY)
    assert qfilter.describe(applied=False) == {
        "applied": False,
        "date_from": "2025-07-01",
        "date_to": "2025-09-30",
        "file_types": ["pdf"],
    }


def test_an_empty_filter_is_false() -> None:
    assert not recognize("where is the lease?", TODAY)
    assert recognize("2024", TODAY)
    assert recognize("PDF", TODAY)


# --- the record test -------------------------------------------------------------------------


def _record(**fields: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "extension": "pdf",
        "relpath": "finance/lease.pdf",
        "title": "lease.pdf",
        "mtime": datetime(2024, 6, 1, 12).timestamp(),
        "modified_at": "2024-06-01",
        "created_at": "",
    }
    base.update(fields)
    return base


def _matches(qfilter: QuestionFilter, record: dict[str, Any]) -> bool:
    return qfilter.matcher()(record.get)


YEAR_2024 = QuestionFilter(start=date(2024, 1, 1), end=date(2025, 1, 1))


@pytest.mark.parametrize(
    ("record", "expected"),
    [
        (_record(), True),
        (_record(mtime=datetime(2025, 1, 1, 0, 0, 1).timestamp(), modified_at="2025-01-01"), False),
        (_record(mtime=datetime(2023, 12, 31, 23, 59).timestamp()), False),
        # no mtime: the ISO modification date of older shards
        (_record(mtime=None, modified_at="2024-02-02"), True),
        (_record(mtime=None, modified_at="2023-02-02"), False),
        # created in the period, saved later
        (_record(mtime=datetime(2025, 3, 1).timestamp(), created_at="2024-11-30"), True),
        # the year in the file name counts: an annual report saved the year after
        (
            _record(
                mtime=datetime(2025, 3, 1).timestamp(),
                relpath="finance/Jaarrekening 2024.pdf",
                title="Jaarrekening 2024.pdf",
            ),
            True,
        ),
        (_record(mtime=datetime(2025, 3, 1).timestamp(), relpath="2024-archive/x.pdf"), True),
        # a year glued into a longer number is not a year
        (_record(mtime=datetime(2025, 3, 1).timestamp(), relpath="finance/INV20240042.pdf"), False),
        (_record(mtime=0, modified_at="", created_at=""), False),
    ],
)
def test_a_record_matches_its_period(record: dict[str, Any], expected: bool) -> None:
    assert _matches(YEAR_2024, record) is expected


def test_open_periods() -> None:
    since = QuestionFilter(start=date(2024, 1, 1))
    before = QuestionFilter(end=date(2024, 1, 1))
    assert _matches(since, _record())
    assert not _matches(before, _record())
    assert _matches(before, _record(mtime=datetime(2023, 5, 1).timestamp()))


@pytest.mark.parametrize(
    ("record", "expected"),
    [
        (_record(extension="pdf"), True),
        (_record(extension=".PDF"), True),
        (_record(extension="docx"), False),
        (_record(extension="", relpath="a\\b\\lease.PDF"), True),
        (_record(extension=None, relpath="a/b/notes", title="notes"), False),
    ],
)
def test_a_record_matches_its_file_type(record: dict[str, Any], expected: bool) -> None:
    pdf = QuestionFilter(extensions=frozenset({"pdf"}))
    assert _matches(pdf, record) is expected


def test_period_and_type_must_both_match() -> None:
    both = QuestionFilter(
        start=date(2024, 1, 1), end=date(2025, 1, 1), extensions=frozenset({"pdf"})
    )
    assert _matches(both, _record())
    assert not _matches(both, _record(extension="docx"))
    assert not _matches(both, _record(mtime=datetime(2022, 1, 5).timestamp()))


# --- configuration ---------------------------------------------------------------------------


def test_question_filters_are_on_by_default() -> None:
    assert Settings().search.question_filters.enabled is True


def test_the_example_configuration_turns_them_on() -> None:
    from polder_agent_filesystem.config import agent_dir

    loaded = load_config(agent_dir() / "config.example.yaml").search.question_filters
    assert loaded == Settings().search.question_filters


def test_question_filters_can_be_switched_off(tmp_path) -> None:
    config = tmp_path / "config.yaml"
    config.write_text("search:\n  question_filters:\n    enabled: false\n", encoding="utf-8")
    assert load_config(config).search.question_filters.enabled is False


def test_the_switch_must_be_a_boolean(tmp_path) -> None:
    config = tmp_path / "config.yaml"
    config.write_text('search:\n  question_filters:\n    enabled: "no"\n', encoding="utf-8")
    with pytest.raises(ValueError, match=r"search\.question_filters\.enabled"):
        load_config(config)
