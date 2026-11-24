"""The fuzzy country fallback must return exactly what the original per-pair loop returned (#117).

``_reference_find_countries`` is a verbatim copy of ``find_countries_in_text`` from before the
fallback moved into ``rapidfuzz.process.extractOne``. Everything is synthetic text; no PDFs.
"""

from __future__ import annotations

import pytest
from rapidfuzz import fuzz

from polder_document_tools.extractors import pdf_origin
from polder_document_tools.extractors.pdf_origin import (
    COUNTRY_LEXICON,
    NON_COUNTRIES,
    build_fuzzy_buckets,
    find_countries_in_text,
    find_iso2_codes_raw,
    normalize_for_lookup,
)

Hit = tuple[str, str, int]


def _reference_find_countries(text: str) -> list[Hit]:
    """The original implementation, kept as the reference (reads ``pdf_origin.COUNTRY_LEXICON``)."""
    lexicon = pdf_origin.COUNTRY_LEXICON
    norm = normalize_for_lookup(text)
    tokens = norm.split()
    results: list[Hit] = []

    char_positions = []
    idx = 0
    for t in tokens:
        pos = norm.find(t, idx)
        char_positions.append(pos if pos >= 0 else idx)
        idx = (pos + len(t)) if pos >= 0 else (idx + len(t) + 1)

    max_n = 4
    for i in range(len(tokens)):
        for n in range(1, max_n + 1):
            if i + n > len(tokens):
                break
            phrase = " ".join(tokens[i : i + n])
            if phrase in NON_COUNTRIES:
                continue
            if phrase in lexicon:
                iso2 = lexicon[phrase]
                results.append((phrase, iso2, char_positions[i]))

    dedup = {}
    for phrase, iso2, pos in results:
        key = (iso2, pos)
        if key not in dedup:
            dedup[key] = (phrase, iso2, pos)
    results = list(dedup.values())

    if not results:
        for i in range(len(tokens)):
            cand = tokens[i]
            if len(cand) < 4:
                continue
            if cand in NON_COUNTRIES:
                continue
            best = None
            best_score = 0.0
            for name_key, iso2 in lexicon.items():
                if not name_key or name_key[0] != cand[0]:
                    continue
                score = fuzz.ratio(cand, name_key)
                if score > best_score:
                    best_score = score
                    best = (name_key, iso2)
            if best and best_score >= 90:
                results.append((cand, best[1], char_positions[i]))

    for code in find_iso2_codes_raw(text):
        results.append((code, code, 0))

    return results


def _edits(word: str) -> list[str]:
    """One-character edits of ``word`` at the start, middle, and end."""
    out: list[str] = []
    positions = sorted({0, 1, len(word) // 2, len(word) - 2, len(word) - 1})
    for p in positions:
        if not 0 <= p < len(word):
            continue
        out.append(word[:p] + "x" + word[p + 1 :])  # substitution
        out.append(word[:p] + word[p + 1 :])  # deletion
        out.append(word[:p] + "q" + word[p:])  # insertion
        if p + 1 < len(word):  # transposition
            out.append(word[:p] + word[p + 1] + word[p] + word[p + 2 :])
    out.append(word + "q")  # insertion at the very end
    return out


def _assert_same(text: str) -> None:
    assert find_countries_in_text(text) == _reference_find_countries(text), text


def test_every_lexicon_key_with_one_character_edits():
    checked = 0
    for key in COUNTRY_LEXICON:
        for variant in [key, *_edits(key)]:
            _assert_same(variant)
            checked += 1
    assert checked > 5000


def test_edits_actually_reach_the_fuzzy_fallback():
    # Guard against a vacuous equivalence test: a misspelled country must resolve via the fallback.
    assert find_countries_in_text("germny") == [("germny", "DE", 0)]
    assert find_countries_in_text("netherlnds") == [("netherlnds", "NL", 0)]


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   ",
        "abc",  # shorter than 4
        "ger",
        "usa",  # exact, short
        "germ",  # 4 characters, scores below the threshold
        "eu",
        "emea",  # NON_COUNTRIES, 4 characters
        "apac",
        "worldwide",
        "global",
        "european union",
        "zzzzzz",  # no bucket for the first character
        "1234 5678",
        "überland",  # non-ASCII first character
        "déutschland",  # accents are stripped by normalization
        "日本国",  # non-Latin
        "дейчланд",
        "ger-many",
        "germany/netherlands",
    ],
)
def test_edge_tokens(text: str):
    _assert_same(text)


@pytest.mark.parametrize(
    "text",
    [
        "Country of origin: germny",
        "Country of origin: Germany germny",  # exact match present: fallback is skipped
        "Made in germny and netherlnds",
        "Made in germny and Netherlands",  # exact match present: fallback is skipped
        "germny netherlnds frnce spian belgum",
        "unknown words only here and there ger frn",
        "Sender: Example BV, 1 Example Street, 1234 AB Example City, Netherlnds",
        "origin: Frence; Germeny; Denmrk",
        "NL DE germny",  # raw ISO2 codes are appended after the fallback
    ],
)
def test_multi_token_texts(text: str):
    _assert_same(text)


def test_fallback_skipped_when_exact_match_exists():
    # "germny" would match DE through the fallback, but "france" is an exact hit.
    assert find_countries_in_text("france germny") == [("france", "FR", 0)]


def test_ties_resolve_to_the_first_lexicon_entry(monkeypatch: pytest.MonkeyPatch):
    # Three keys at the same score for the token: the earliest one wins, in either order.
    for lexicon in (
        {"abcdefghijx": "AA", "abcdefghijy": "BB", "abcdefghijz": "CC"},
        {"abcdefghijz": "CC", "abcdefghijy": "BB", "abcdefghijx": "AA"},
        {"abcdefghijq": "QQ", "abcdefghijx": "AA", "abcdefghijy": "BB"},
    ):
        monkeypatch.setattr(pdf_origin, "COUNTRY_LEXICON", lexicon)
        monkeypatch.setattr(pdf_origin, "_FUZZY_BUCKETS", build_fuzzy_buckets(lexicon))
        expected = next(iter(lexicon.values()))
        hits = [h for h in find_countries_in_text("abcdefghijw") if h[0] == "abcdefghijw"]
        assert hits == [("abcdefghijw", expected, 0)]
        _assert_same("abcdefghijw")


def test_higher_later_score_beats_earlier_lower_score(monkeypatch: pytest.MonkeyPatch):
    lexicon = {"abcdefghijxx": "AA", "abcdefghijx": "BB", "abcdefghijw": "CC"}
    monkeypatch.setattr(pdf_origin, "COUNTRY_LEXICON", lexicon)
    monkeypatch.setattr(pdf_origin, "_FUZZY_BUCKETS", build_fuzzy_buckets(lexicon))
    assert find_countries_in_text("abcdefghijy") == [("abcdefghijy", "BB", 0)]
    _assert_same("abcdefghijy")


def test_threshold_is_inclusive_at_90(monkeypatch: pytest.MonkeyPatch):
    lexicon = {"abcdefghij": "AA", "stuvwxyz": "BB"}
    monkeypatch.setattr(pdf_origin, "COUNTRY_LEXICON", lexicon)
    monkeypatch.setattr(pdf_origin, "_FUZZY_BUCKETS", build_fuzzy_buckets(lexicon))
    # One substitution in ten characters scores exactly 90.0: accepted.
    assert fuzz.ratio("abcdefghix", "abcdefghij") == 90.0
    assert find_countries_in_text("abcdefghix") == [("abcdefghix", "AA", 0)]
    # One substitution in eight characters scores 87.5: rejected.
    assert fuzz.ratio("stuvwxyq", "stuvwxyz") < 90
    assert find_countries_in_text("stuvwxyq") == []
    for text in ("abcdefghix", "stuvwxyq"):
        _assert_same(text)


def test_buckets_follow_lexicon_order_and_skip_empty_keys():
    buckets = build_fuzzy_buckets({"bb": "B1", "": "ZZ", "ab": "A1", "ba": "B2", "aa": "A2"})
    assert buckets == {"b": (["bb", "ba"], ["B1", "B2"]), "a": (["ab", "aa"], ["A1", "A2"])}
    # The module's own buckets hold every non-empty lexicon key exactly once.
    flat = [k for keys, _codes in pdf_origin._FUZZY_BUCKETS.values() for k in keys]
    assert sorted(flat) == sorted(k for k in COUNTRY_LEXICON if k)
