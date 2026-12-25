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
