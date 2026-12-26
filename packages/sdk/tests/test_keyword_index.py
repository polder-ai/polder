"""Tests for polder_sdk.keyword_index: FTS5 keyword index, query building, and RRF (#296)."""

from __future__ import annotations

import sqlite3

import pytest

from polder_sdk import keyword_index as keyword_index_mod
from polder_sdk.keyword_index import (
    DEFAULT_MAX_TERMS,
    KEYWORD_INDEX_FORMAT_VERSION,
    KeywordIndex,
    build_match_query,
    exact_codes,
    fingerprint,
    fts5_available,
    rrf_fuse,
)

TEXTS = [
    "Factuur INV-2024-0042 voor de heer Jansen, Rotterdam",
    "Invoice 2023-117 for Mrs de Vries, Utrecht",
    "Café De Oude Haven: menukaart en prijzen",
    "Algemene voorwaarden levering en betaling",
]


def test_fts5_is_available_on_this_interpreter():
    assert fts5_available()


# --- query building: the question is data, never FTS5 syntax ----------------------------------


@pytest.mark.parametrize(
    "question",
    [
        'invoice "2024',
        "jansen NEAR(rotterdam utrecht, 2)",
        "jan*",
        "-jansen",
        "text:jansen",
        "^jansen",
        "jansen AND NOT vries OR",
        "(jansen",
        "jansen)",
        '""',
        "{text}: jansen",
        "jansen + rotterdam",
        "' ; DROP TABLE chunks; --",
    ],
)
def test_fts5_operators_in_a_question_are_harmless(question, caplog):
    index = KeywordIndex.build(TEXTS)
    # Never raises, and never an FTS5 syntax error that search() would log and swallow.
    with caplog.at_level("WARNING", logger="polder_sdk.keyword_index"):
        hits = index.search(question, 10)
    assert not caplog.records
    query = build_match_query(question)
    assert query is None or all(part.startswith('"') for part in query.split(" OR "))
    if "jansen" in question.lower():
        assert 0 in [row for row, _ in hits]


def test_operator_words_are_plain_terms():
    index = KeywordIndex.build(["near and or not", "something else entirely"])
    assert [row for row, _ in index.search("NEAR AND OR NOT", 5)] == [0]


def test_query_quotes_terms_and_phrases_and_drops_single_characters():
    assert build_match_query("INV-2024-0042 a b") == (
        '"inv 2024 0042" OR "inv" OR "2024" OR "0042"'
    )
    assert build_match_query("?! - *") is None
    assert build_match_query("") is None


def test_query_keeps_at_most_max_terms_and_drops_duplicates():
    assert build_match_query("one two two three four", max_terms=2) == '"one" OR "two"'


def test_default_term_cap_is_32():
    words = " ".join(f"term{i}" for i in range(100))
    assert DEFAULT_MAX_TERMS == 32
    assert build_match_query(words).count(" OR ") == 31


def test_query_building_stops_tokenizing_at_the_cap(monkeypatch):
    real = keyword_index_mod._TOKEN_RE
    words: list[str] = []

    class Counting:
        def findall(self, word):
            words.append(word)
            return real.findall(word)

    monkeypatch.setattr(keyword_index_mod, "_TOKEN_RE", Counting())
    build_match_query(" ".join(f"term{i}" for i in range(10_000)), max_terms=4)
    assert len(words) == 4


# --- exact codes (#513) ----------------------------------------------------------------------


def _codes(text: str, max_codes: int = 10, min_digits: int = 3, min_number_digits: int = 6):
    return exact_codes(
        text, min_digits=min_digits, min_number_digits=min_number_digits, max_codes=max_codes
    )


@pytest.mark.parametrize(
    ("word", "code"),
    [
        ("INV-2024-0042", "inv 2024 0042"),
        ("INV-10431", "inv 10431"),
        ("PO-OTV-2024-025", "po otv 2024 025"),
        ("2023-117", "2023 117"),
        ("2024/0042", "2024 0042"),
        ("20240042", "20240042"),
        ("4711001", "4711001"),
        ("ISO-27001", "iso 27001"),
        ("h264", "h264"),
        ("010-1234567", "010 1234567"),
        ("(INV-10431)?", "inv 10431"),
        ("INV20240042", "inv20240042"),
        ("T-10431", "t 10431"),
    ],
)
def test_a_code_is_recognized(word, code):
    assert _codes(f"Where is {word} now") == [code]


NOT_CODES = (
    "2024 2024-2025 2024/2025 2024-03-01 01-03-2024 Q3-2024 2024Q3 FY2024 mid-2024 1980s "
    "COVID-19 A4 B2B 250GB 100kg 1.500kg 12.500m2 500-page 365-dagen 100th 12.500 €1.234,56 "
    "1,000,000 150-200 10:30 Q3 e-mail 365 27001 Qwen3.5-9B ?! -"
)


@pytest.mark.parametrize("word", NOT_CODES.split())
def test_a_year_an_amount_or_a_quantity_is_no_code(word):
    assert _codes(f"Where is {word} now") == []


def test_codes_come_once_in_order_and_at_most_max_codes():
    text = "INV-10431 and inv-10431, then T-20417 and 4711001"
    assert _codes(text) == ["inv 10431", "t 20417", "4711001"]
    assert _codes(text, max_codes=2) == ["inv 10431", "t 20417"]
    assert _codes(text, max_codes=0) == []


def test_the_digit_settings_decide_what_a_code_is():
    assert _codes("PROJ-42") == []
    assert _codes("PROJ-42", min_digits=2) == ["proj 42"]
    assert _codes("INV-10431", min_digits=6) == []
    assert _codes("27001", min_number_digits=5) == ["27001"]
    assert _codes("4711001", min_number_digits=8) == []


def test_search_phrase_finds_the_sequence_only():
    index = KeywordIndex.build(
        ["0042 and 2024 and INV apart", "about INV-2024-0042 here", "INV-2024-00421", "nothing"]
    )
    assert [row for row, _ in index.search_phrase("inv 2024 0042", 5)] == [1]
    assert index.search_phrase("inv 2024 0042", 0) == []


def test_search_phrase_filters_before_the_limit():
    index = KeywordIndex.build(["INV-10431", "INV-10431 again", "INV-10431 once more"])
    assert [r for r, _ in index.search_phrase("inv 10431", 1, accept=lambda r: r == 2)] == [2]


@pytest.mark.parametrize("phrase", ['inv" OR "jansen', "inv* NEAR(", "text:inv", '"', "", "?!"])
def test_search_phrase_never_reads_query_syntax(phrase, caplog):
    index = KeywordIndex.build(TEXTS)
    with caplog.at_level("WARNING", logger="polder_sdk.keyword_index"):
        assert index.search_phrase(phrase, 5) == []
    assert not caplog.records


# --- search --------------------------------------------------------------------------------


def test_exact_tokens_are_found():
    index = KeywordIndex.build(TEXTS)
    assert index.search("Which invoice is INV-2024-0042?", 1)[0][0] == 0
    assert index.search("invoices of 2023", 1)[0][0] == 1
    assert index.search("Jansen", 5) == [(0, pytest.approx(index.search("Jansen", 5)[0][1]))]


def test_diacritics_and_case_are_folded():
    index = KeywordIndex.build(TEXTS)
    assert index.search("cafe", 5)[0][0] == 2
    assert index.search("CAFÉ", 5)[0][0] == 2


def test_scores_are_higher_is_better():
    index = KeywordIndex.build(["jansen jansen jansen factuur", "jansen", "geen treffer hier"])
    hits = index.search("jansen factuur", 5)
    assert [row for row, _ in hits] == [0, 1]
    assert hits[0][1] > hits[1][1] > 0


def test_accept_filters_before_the_limit():
    index = KeywordIndex.build(["jansen een", "jansen twee", "jansen drie"])
    assert len(index.search("jansen", 1, accept=lambda row: row == 2)) == 1
    assert index.search("jansen", 1, accept=lambda row: row == 2)[0][0] == 2
    assert index.search("jansen", 5, accept=lambda row: False) == []


def test_unfiltered_search_lets_sqlite_stop_at_the_limit():
    index = KeywordIndex.build([f"jansen {i}" for i in range(50)])
    statements: list[str] = []
    index._conn.set_trace_callback(statements.append)
    assert len(index.search("jansen", 3)) == 3
    assert statements[0].endswith("LIMIT 3")
    statements.clear()
    assert len(index.search("jansen", 3, accept=lambda row: row % 2 == 0)) == 3
    assert "LIMIT" not in statements[0]


def test_no_term_or_no_limit_means_no_hits():
    index = KeywordIndex.build(TEXTS)
    assert index.search("?!", 5) == []
    assert index.search("jansen", 0) == []


# --- on disk -------------------------------------------------------------------------------


def test_write_and_load_round_trip(tmp_path):
    path = tmp_path / "kw.sqlite"
    KeywordIndex.build(TEXTS).write(path)
    loaded, reason = KeywordIndex.load(path, fingerprint(TEXTS))
    assert reason == ""
    assert loaded is not None
    assert loaded.rows == len(TEXTS)
    assert loaded.search("jansen", 1)[0][0] == 0
    # Loaded into memory: the file can be replaced (and removed) while the index is in use.
    path.unlink()
    assert loaded.search("vries", 1)[0][0] == 1


def test_load_refuses_a_stale_missing_or_foreign_file(tmp_path):
    path = tmp_path / "kw.sqlite"
    assert KeywordIndex.load(path, fingerprint(TEXTS))[0] is None
    KeywordIndex.build(TEXTS).write(path)
    index, reason = KeywordIndex.load(path, fingerprint(TEXTS[:-1]))
    assert index is None
    assert "other records" in reason
    with sqlite3.connect(path) as conn:
        conn.execute(
            "UPDATE keyword_index_info SET value = ? WHERE key = 'format'",
            (str(KEYWORD_INDEX_FORMAT_VERSION + 1),),
        )
    conn.close()
    assert KeywordIndex.load(path, fingerprint(TEXTS))[0] is None
    path.write_bytes(b"not a database at all, just bytes")
    index, reason = KeywordIndex.load(path, fingerprint(TEXTS))
    assert index is None
    assert "unreadable" in reason


def test_fingerprint_depends_on_order_and_content():
    assert fingerprint(["a", "b"]) != fingerprint(["b", "a"])
    assert fingerprint(["ab"]) != fingerprint(["a", "b"])
    assert fingerprint([]) == fingerprint([])


# --- reciprocal rank fusion ------------------------------------------------------------------


def test_rrf_math():
    fused = dict(rrf_fuse([["a", "b", "c"], ["c", "d"]], k=60))
    assert fused["a"] == pytest.approx(1 / 61)
    assert fused["b"] == pytest.approx(1 / 62)
    assert fused["c"] == pytest.approx(1 / 63 + 1 / 61)
    assert fused["d"] == pytest.approx(1 / 62)


def test_rrf_order_rewards_agreement_and_breaks_ties_by_first_appearance():
    order = [key for key, _ in rrf_fuse([["a", "b", "c"], ["c", "d"]], k=60)]
    # c is in both lists; b and d tie at 1/62 and b appeared first.
    assert order == ["c", "a", "b", "d"]


def test_rrf_counts_a_repeated_key_once_per_list_and_handles_empty_lists():
    assert rrf_fuse([["a", "a"]], k=0) == [("a", 1.0)]
    assert rrf_fuse([[], []]) == []
    assert [key for key, _ in rrf_fuse([["x", "y"], []])] == ["x", "y"]


def test_rrf_rejects_a_negative_k():
    with pytest.raises(ValueError, match="rrf k"):
        rrf_fuse([["a"]], k=-1)
