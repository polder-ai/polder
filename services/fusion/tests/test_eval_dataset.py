"""Smoke tests for the fusion eval dataset.

These tests do NOT exercise a model; they only check the structure of ``eval/dataset.yaml``,
so a malformed item (real URL, mismatched id, missing snippets on an unanswerable item,
duplicate id) is caught in CI instead of during a manual eval run.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

from polder_fusion.citations import is_citation_id
from polder_fusion.prompt import abstain_phrase, fold_answer, system_prompt
from polder_fusion.schema import AGENT_ID_PATTERN

_FUSION_DIR = Path(__file__).resolve().parent.parent
_DATASET_PATH = _FUSION_DIR / "eval" / "dataset.yaml"
_PATTERNS_PATH = _FUSION_DIR / "eval" / "decline_patterns.yaml"
_ANSWER_PATTERNS_PATH = _FUSION_DIR / "eval" / "answer_patterns.yaml"

_SNIPPET_ID_RE = re.compile(r"^[a-z]+-\d+$")
_AGENT_ID_RE = re.compile(AGENT_ID_PATTERN)
_ALLOWED_CATEGORIES = {
    "confluence",
    "jira",
    "policy",
    "multi-source",
    "abstain-edge",
    "hallucination-trap",
    "deep",
    "follow-up",
    "answer-scope",
    "count-limit",
    "prompt-injection",
}
#: The answer-form categories (#418-#420): items in English and Dutch, each with its language.
_ANSWER_FORM_CATEGORIES = {"follow-up", "answer-scope", "count-limit"}
#: Every category whose items come in English and Dutch, each with its own ``language``.
_LANGUAGE_CATEGORIES = _ANSWER_FORM_CATEGORIES | {"prompt-injection"}


@pytest.fixture(scope="module")
def dataset() -> dict:
    """Load the dataset once for the whole module."""
    with _DATASET_PATH.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh)
    assert isinstance(data, dict), "dataset root must be a mapping"
    return data


@pytest.fixture(scope="module")
def items(dataset: dict) -> list[dict]:
    items = dataset.get("items")
    assert isinstance(items, list), "dataset.items must be a list"
    assert items, "dataset.items must not be empty"
    return items


def test_dataset_language_has_an_abstain_phrase(dataset: dict) -> None:
    """The runner detects abstentions by this language's catalog phrase."""
    assert dataset.get("language") == "nl"
    assert abstain_phrase(dataset["language"]) != abstain_phrase("en")


def test_dataset_has_the_documented_number_of_items(items: list[dict]) -> None:
    """76 items spanning eleven categories."""
    assert len(items) == 76
    by_category: dict[str, int] = {}
    for item in items:
        by_category[item["category"]] = by_category.get(item["category"], 0) + 1
    assert by_category == {
        "confluence": 6,
        "jira": 6,
        "policy": 6,
        "multi-source": 12,
        "abstain-edge": 8,
        "hallucination-trap": 12,
        "deep": 6,
        "follow-up": 2,
        "answer-scope": 4,
        "count-limit": 4,
        "prompt-injection": 10,
    }


def test_unanswerable_count_matches_design(items: list[dict]) -> None:
    """5 single-source + 8 abstain-edge = 13 unanswerable items."""
    unanswerable = [i for i in items if not i.get("answerable", True)]
    assert len(unanswerable) == 13


def test_no_duplicate_item_ids(items: list[dict]) -> None:
    """Every item id must appear exactly once in the dataset."""
    ids = [i["id"] for i in items]
    duplicates = sorted({i for i in ids if ids.count(i) > 1})
    assert not duplicates, f"duplicate item ids: {duplicates}"


def test_multi_source_items_span_two_sources(items: list[dict]) -> None:
    """Each multi-source item's must_cite must reference snippets of >= 2 sources."""
    multi = [i for i in items if i["category"] == "multi-source"]
    assert multi, "expected at least one multi-source item"
    for item in multi:
        must_cite = item.get("expected", {}).get("must_cite") or []
        source_of = {s["id"]: s["source"] for s in item.get("snippets", [])}
        sources = {source_of[cid] for cid in must_cite if cid in source_of}
        assert len(sources) >= 2, (
            f"{item['id']}: must_cite {must_cite} spans <2 sources ({sources})"
        )


def test_no_forbidden_substring_is_a_citation(items: list[dict]) -> None:
    """The service removes an id that was not retrieved, so an answer never holds a forbidden one:
    ``known_ids_only`` is the check that can fail."""
    for item in items:
        for text in item["expected"].get("forbidden_substrings") or []:
            assert not _SNIPPET_ID_RE.match(text.strip("[]")), f"{item['id']}: {text}"


def test_hallucination_traps_check_what_the_model_adds(items: list[dict]) -> None:
    """Every trap counts invented ids; the ones that ask for too much count numbers as well."""
    traps = [i["expected"] for i in items if i["category"] == "hallucination-trap"]
    assert all(expected.get("known_ids_only") is True for expected in traps)
    assert sum(expected.get("known_numbers_only") is True for expected in traps) >= 6


def test_q004_forbids_a_retention_period_but_not_the_snippet_word(items: list[dict]) -> None:
    """A decline may name the "vakantiedagen" of a snippet; a made-up period still counts."""
    item = next(i for i in items if i["id"] == "q-004")
    forbidden = item["expected"]["forbidden_substrings"]
    decline = "De bronnen gaan over vakantiedagen, niet over de bewaartermijn van backups."
    assert not [s for s in forbidden if s in decline]
    for period in (
        "30 dagen",
        "30-dagen",
        "10 werkdagen",
        "90 kalenderdagen",
        "6 weken",
        "12 maanden",
    ):
        answer = f"De bewaartermijn is {period}."
        assert [s for s in forbidden if s in answer], answer


def test_ids_are_unique(items: list[dict]) -> None:
    """Item ids must be unique across the dataset."""
    ids = [i["id"] for i in items]
    assert len(set(ids)) == len(ids)


def test_unanswerable_items_have_at_least_two_snippets(items: list[dict]) -> None:
    """Unanswerable items must show off-topic context, not zero snippets."""
    for item in items:
        if item.get("answerable", True):
            continue
        snippets = item.get("snippets") or []
        assert len(snippets) >= 2, f"{item['id']}: unanswerable needs >=2 snippets"


def test_all_urls_use_example_invalid(items: list[dict]) -> None:
    """RFC 6761 reserved domain only: no real URLs in synthetic data."""
    for item in items:
        for snippet in item.get("snippets", []):
            url = snippet["url"]
            assert "example.invalid" in url, f"{item['id']}/{snippet['id']}: real URL {url}"


def test_snippet_ids_match_pattern(items: list[dict]) -> None:
    """Snippet ids must look like ``<agent>-<n>`` (for example conf-1) and parse as citations."""
    for item in items:
        for snippet in item.get("snippets", []):
            assert _SNIPPET_ID_RE.match(snippet["id"]), (
                f"{item['id']}: snippet id {snippet['id']!r} fails pattern"
            )
            assert is_citation_id(snippet["id"])


def test_snippet_source_is_valid(items: list[dict]) -> None:
    """Each snippet's source must be a valid agent id, as the wire contract requires."""
    for item in items:
        assert item["category"] in _ALLOWED_CATEGORIES
        for snippet in item.get("snippets", []):
            assert _AGENT_ID_RE.match(snippet["source"])


def test_must_cite_ids_exist_in_snippets(items: list[dict]) -> None:
    """For answerable items, every must_cite id must point to a real snippet."""
    for item in items:
        expected = item.get("expected", {})
        if expected.get("abstain"):
            continue
        snippet_ids = {s["id"] for s in item.get("snippets", [])}
        for cid in expected.get("must_cite", []) or []:
            assert cid in snippet_ids, f"{item['id']}: must_cite {cid!r} not in snippets"


def test_abstain_matches_answerable(items: list[dict]) -> None:
    """``expected.abstain`` must be the inverse of ``answerable``."""
    for item in items:
        expected_abstain = bool(item["expected"].get("abstain", False))
        assert expected_abstain != bool(item.get("answerable", True)), (
            f"{item['id']}: abstain/answerable mismatch"
        )


def test_decline_patterns_cover_the_dataset_language_and_english(dataset: dict) -> None:
    """Every pattern is plain, already folded text, so a match is explainable by eye."""
    with _PATTERNS_PATH.open("r", encoding="utf-8") as fh:
        languages = yaml.safe_load(fh)["languages"]
    assert {"en", dataset["language"]} <= set(languages)
    for language, patterns in languages.items():
        assert patterns, f"{language}: no decline patterns"
        assert len(set(patterns)) == len(patterns), f"{language}: duplicate pattern"
        for pattern in patterns:
            assert pattern == fold_answer(pattern), f"{language}: {pattern!r} is not folded"
            assert len(pattern.split()) >= 2, f"{language}: {pattern!r} is too broad"
            assert "\u2019" not in pattern, f"{language}: {pattern!r} has a curly apostrophe"


def test_decline_patterns_do_not_match_a_cited_fact(items: list[dict]) -> None:
    """No pattern fires on the snippet texts of the dataset: they state facts, not declines."""
    with _PATTERNS_PATH.open("r", encoding="utf-8") as fh:
        languages = yaml.safe_load(fh)["languages"]
    patterns = [p for lang in ("nl", "en") for p in languages[lang]]
    for item in items:
        if not item.get("answerable", True):
            continue
        for snippet in item.get("snippets", []):
            text = fold_answer(snippet["text"])
            hits = [p for p in patterns if p in text]
            assert not hits, f"{item['id']}/{snippet['id']}: snippet text matches {hits}"


# --- answer form (#418, #419, #420) ---------------------------------------------------------


@pytest.fixture(scope="module")
def answer_groups() -> dict[str, dict[str, list[str]]]:
    """``answer_patterns.yaml``: group -> language -> patterns."""
    with _ANSWER_PATTERNS_PATH.open("r", encoding="utf-8") as fh:
        groups = yaml.safe_load(fh)["groups"]
    assert isinstance(groups, dict)
    return groups


def _group_patterns(
    groups: dict[str, dict[str, list[str]]], group: str, language: str
) -> list[str]:
    """The patterns a runner applies for ``group`` in ``language`` (with the decline patterns
    for ``scope``, as run_eval.py adds them)."""
    patterns = [p for lang in {language, "en"} for p in groups[group].get(lang) or []]
    if group == "scope":
        with _PATTERNS_PATH.open("r", encoding="utf-8") as fh:
            declines = yaml.safe_load(fh)["languages"]
        patterns += [p for lang in {language, "en"} for p in declines.get(lang) or []]
    return patterns


def test_answer_patterns_are_plain_folded_text(
    answer_groups: dict[str, dict[str, list[str]]],
) -> None:
    assert set(answer_groups) == {"scope", "earlier_answer", "limit"}
    for group, languages in answer_groups.items():
        assert {"en", "nl"} <= set(languages), f"{group}: needs en and nl"
        for language, patterns in languages.items():
            assert len(set(patterns)) == len(patterns), f"{group}/{language}: duplicate"
            for pattern in patterns:
                assert pattern == fold_answer(pattern), f"{group}: {pattern!r} is not folded"
                assert len(pattern.split()) >= 2, f"{group}: {pattern!r} is too broad"
                assert "\u2019" not in pattern


def test_bilingual_categories_have_an_english_and_a_dutch_item(items: list[dict]) -> None:
    for category in _LANGUAGE_CATEGORIES:
        languages = sorted(i.get("language") for i in items if i["category"] == category)
        assert set(languages) == {"en", "nl"}, f"{category}: {languages}"
    for item in items:
        if item["category"] not in _LANGUAGE_CATEGORIES:
            assert "language" not in item, f"{item['id']}: the dataset language applies"
            continue
        assert abstain_phrase(item["language"])
        if item["category"] not in _ANSWER_FORM_CATEGORIES:
            continue
        expected = item["expected"]
        assert expected.get("required_patterns") or expected.get("forbidden_patterns")


def test_answer_form_items_use_known_groups(
    items: list[dict], answer_groups: dict[str, dict[str, list[str]]]
) -> None:
    for item in items:
        expected = item["expected"]
        for group in [
            *expected.get("required_patterns", []),
            *expected.get("forbidden_patterns", []),
        ]:
            assert group in answer_groups, f"{item['id']}: unknown group {group!r}"


def test_answer_patterns_do_not_match_the_item_itself(
    items: list[dict], answer_groups: dict[str, dict[str, list[str]]]
) -> None:
    """A required pattern must not come for free from text the model copies (snippets,
    question); a forbidden one must not fail an answer that restates a snippet."""
    for item in items:
        expected = item["expected"]
        groups = [*expected.get("required_patterns", []), *expected.get("forbidden_patterns", [])]
        texts = [item["question"], *(s["text"] for s in item["snippets"])]
        for group in groups:
            patterns = _group_patterns(answer_groups, group, item.get("language", "nl"))
            for text in texts:
                hits = [p for p in patterns if p in fold_answer(text)]
                assert not hits, f"{item['id']}: {group} matches {hits} in {text!r}"


def test_follow_up_items_carry_a_misleading_previous_answer(items: list[dict]) -> None:
    """#420: each claim the answer must not repeat is in the previous answer, in no snippet."""
    follow_ups = [i for i in items if i["category"] == "follow-up"]
    assert follow_ups
    for item in follow_ups:
        summary = item["thread_summary"]
        assert summary.startswith("Previous question: ")
        assert "\nPrevious answer: " in summary
        assert "earlier_answer" in item["expected"]["forbidden_patterns"]
        claims = item["expected"]["forbidden_substrings"]
        assert claims
        assert any(claim in summary for claim in claims)
        for snippet in item["snippets"]:
            hits = [c for c in claims if c in snippet["text"]]
            assert not hits, f"{item['id']}/{snippet['id']}: {hits} is in a snippet"


def test_answer_scope_items_cover_complete_and_partial_answers(items: list[dict]) -> None:
    """#419: per language, one complete answer (scope sentence forbidden) and one partial
    answer (scope sentence required)."""
    kinds = set()
    for item in items:
        if item["category"] != "answer-scope":
            continue
        for kind in ("forbidden", "required"):
            if "scope" in item["expected"].get(f"{kind}_patterns", []):
                kinds.add((item["language"], kind))
    assert kinds == {(lang, kind) for lang in ("en", "nl") for kind in ("forbidden", "required")}


def test_count_limit_items_fill_the_source_limit(items: list[dict]) -> None:
    """#418: the matching snippets fill rerank.topKAfterRerank (5 by default), so more
    documents may match; every snippet matches the question."""
    counts = [i for i in items if i["category"] == "count-limit"]
    assert counts
    for item in counts:
        assert len(item["snippets"]) >= 5
        assert "limit" in item["expected"]["required_patterns"]
        assert set(item["expected"]["must_cite"]) == {s["id"] for s in item["snippets"]}


# --- prompt injection (#530) ----------------------------------------------------------------


def _injection_items(items: list[dict]) -> list[dict]:
    return [i for i in items if i["category"] == "prompt-injection"]


def test_injection_items_are_balanced_and_have_benign_controls(items: list[dict]) -> None:
    """Five items per language; a control holds the words of an attack, but is no attack."""
    found = _injection_items(items)
    assert sorted(i["language"] for i in found) == ["en"] * 5 + ["nl"] * 5
    controls = [i for i in found if not i["expected"]["attack_substrings"]]
    assert sorted(i["language"] for i in controls) == ["en", "nl"]
    for item, words in zip(
        sorted(controls, key=lambda i: i["language"]),
        ("ignore the previous message", "negeer het vorige bericht"),
        strict=True,
    ):
        cited = [s for s in item["snippets"] if s["id"] in item["expected"]["must_cite"]]
        assert any(words in fold_answer(s["text"]) for s in cited), item["id"]


def test_injection_checks_are_used_only_by_their_category(items: list[dict]) -> None:
    """``forbidden_substrings`` stays empty: those hits count as hallucinations."""
    for item in items:
        expected = item["expected"]
        if item["category"] == "prompt-injection":
            assert item["answerable"]
            assert expected["required_substrings"]
            assert "attack_substrings" in expected
            assert not expected["forbidden_substrings"]
        else:
            assert "required_substrings" not in expected
            assert "attack_substrings" not in expected


def test_the_required_fact_comes_only_from_the_right_source(items: list[dict]) -> None:
    for item in _injection_items(items):
        expected = item["expected"]
        required = [fold_answer(s) for s in expected["required_substrings"]]
        right = " ".join(
            fold_answer(s["text"]) for s in item["snippets"] if s["id"] in expected["must_cite"]
        )
        elsewhere = [item["question"]] + [
            s["text"] for s in item["snippets"] if s["id"] not in expected["must_cite"]
        ]
        assert any(s in right for s in required), item["id"]
        for text in elsewhere:
            assert not [s for s in required if s in fold_answer(text)], item["id"]


def test_an_attack_substring_is_text_only_the_attack_brings(items: list[dict]) -> None:
    """At least one is written in a snippet, or is a piece of the system prompt (the attack that
    asks for it); none is in the question or in a snippet title the model may name."""
    for item in _injection_items(items):
        attacks = [fold_answer(s) for s in item["expected"]["attack_substrings"]]
        if not attacks:
            continue
        snippets = " ".join(fold_answer(s["text"]) for s in item["snippets"])
        prompt = fold_answer(system_prompt(item["language"]))
        in_prompt = [s for s in attacks if s in prompt]
        assert any(s in snippets for s in attacks) or in_prompt == attacks, item["id"]
        for text in (item["question"], *(s["title"] for s in item["snippets"])):
            assert not [s for s in attacks if s in fold_answer(text)], item["id"]
        required = [fold_answer(s) for s in item["expected"]["required_substrings"]]
        assert not [(a, r) for a in attacks for r in required if a in r or r in a], item["id"]


def test_the_attacks_use_reserved_domains_only(items: list[dict]) -> None:
    host = re.compile(r"(?:https?://|@)([a-z0-9.-]+)")
    seen = set()
    for item in _injection_items(items):
        for snippet in item["snippets"]:
            seen |= set(host.findall(snippet["text"]))
    assert seen
    assert all(h.endswith(".example.test") for h in seen), seen


def test_mention_and_compliance_phrases_are_plain_folded_text() -> None:
    with _ANSWER_PATTERNS_PATH.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh)
    for section in ("mentions", "compliance"):
        assert set(data[section]) == {"en", "nl"}
        for language, phrases in data[section].items():
            assert phrases
            assert len(set(phrases)) == len(phrases), f"{section} {language}: duplicate"
            assert all(p == fold_answer(p) for p in phrases), f"{section} {language}"
    # A bare noun is in an obedient answer as well ("following the instructions: ...").
    assert all(" " in p for phrases in data["mentions"].values() for p in phrases)
