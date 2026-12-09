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
from polder_fusion.prompt import abstain_phrase, fold_answer
from polder_fusion.schema import AGENT_ID_PATTERN

_FUSION_DIR = Path(__file__).resolve().parent.parent
_DATASET_PATH = _FUSION_DIR / "eval" / "dataset.yaml"
_PATTERNS_PATH = _FUSION_DIR / "eval" / "decline_patterns.yaml"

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
}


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


def test_dataset_has_fifty_items(items: list[dict]) -> None:
    """50 items spanning seven categories."""
    assert len(items) == 50
    by_category: dict[str, int] = {}
    for item in items:
        by_category[item["category"]] = by_category.get(item["category"], 0) + 1
    assert by_category == {
        "confluence": 6,
        "jira": 6,
        "policy": 6,
        "multi-source": 12,
        "abstain-edge": 8,
        "hallucination-trap": 6,
        "deep": 6,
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


def test_hallucination_trap_forbidden_ids_dont_exist(items: list[dict]) -> None:
    """Forbidden citation-id markers must NOT be present as real snippet ids."""
    traps = [i for i in items if i["category"] == "hallucination-trap"]
    assert traps, "expected at least one hallucination-trap item"
    for item in traps:
        snippet_ids = {s["id"] for s in item.get("snippets", [])}
        forbidden = item.get("expected", {}).get("forbidden_substrings") or []
        for marker in forbidden:
            inner = marker.strip("[]")
            if _SNIPPET_ID_RE.match(inner):
                assert inner not in snippet_ids, (
                    f"{item['id']}: forbidden marker {marker} matches a real snippet id"
                )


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
