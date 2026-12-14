"""Tests for tools/eval_metrics.py with hand-computed examples."""

from __future__ import annotations

import math

import pytest

import eval_metrics as m

# Ranking used by most tests: relevant documents at ranks 2 (grade 2) and 4 (grade 1); "c"
# (grade 3) is judged but not retrieved.
RANKING = ["x", "a", "y", "b", "z"]
JUDGED = {"a": 2, "b": 1, "c": 3}


def test_dedupe_keeps_the_best_position_of_each_document():
    assert m.dedupe(["a", "b", "a", "c", "b"]) == ["a", "b", "c"]


@pytest.mark.parametrize(
    ("k", "expected"),
    [(1, 0.0), (2, 1 / 3), (4, 2 / 3), (10, 2 / 3)],
)
def test_recall_at_k(k, expected):
    assert m.recall_at_k(RANKING, JUDGED, k) == pytest.approx(expected)


def test_recall_ignores_grade_zero():
    assert m.recall_at_k(["a"], {"a": 1, "n": 0}, 5) == 1.0


def test_reciprocal_rank_is_one_over_the_first_relevant_rank():
    assert m.reciprocal_rank(RANKING, JUDGED) == 0.5
    assert m.reciprocal_rank(["x", "y", "z", "a"], JUDGED) == 0.25
    assert m.reciprocal_rank(["x", "y", "z", "a"], JUDGED, k=3) == 0.0
    assert m.reciprocal_rank(["x"], JUDGED) == 0.0


def test_dcg_by_hand():
    # gains 2^g - 1 = 3, 0, 1; discounts log2(2)=1, log2(3), log2(4)=2
    assert m.dcg([2, 0, 1]) == pytest.approx(3 + 0 + 1 / 2)


def test_ndcg_at_k_by_hand():
    # Actual top 5: grades [0, 2, 0, 1, 0] -> 3/log2(3) + 1/log2(5)
    actual = 3 / math.log2(3) + 1 / math.log2(5)
    # Ideal: grades [3, 2, 1] -> 7/1 + 3/log2(3) + 1/2
    ideal = 7 + 3 / math.log2(3) + 0.5
    assert m.ndcg_at_k(RANKING, JUDGED, 5) == pytest.approx(actual / ideal)
    assert m.ndcg_at_k(RANKING, JUDGED, 5) == pytest.approx(0.2474, abs=1e-4)  # 2.3235 / 9.3928


def test_ndcg_cuts_the_ideal_list_at_k_too():
    # k=1, ideal is grade 3 alone (7); the actual first document is "c" with grade 3.
    assert m.ndcg_at_k(["c", "a"], JUDGED, 1) == 1.0
    # k=1 and a grade-2 document first: 3/7.
    assert m.ndcg_at_k(["a", "c"], JUDGED, 1) == pytest.approx(3 / 7)


def test_a_perfect_ranking_scores_one_everywhere():
    ranking = ["c", "a", "b"]
    assert m.recall_at_k(ranking, JUDGED, 5) == 1.0
    assert m.reciprocal_rank(ranking, JUDGED) == 1.0
    assert m.ndcg_at_k(ranking, JUDGED, 10) == pytest.approx(1.0)


def test_no_relevant_documents_scores_zero():
    assert m.recall_at_k(["a"], {}, 5) == 0.0
    assert m.ndcg_at_k(["a"], {"a": 0}, 5) == 0.0
    assert m.reciprocal_rank([], {"a": 1}) == 0.0


def test_first_relevant_rank_and_mean():
    assert m.first_relevant_rank(RANKING, JUDGED) == 2
    assert m.first_relevant_rank(["x"], JUDGED) is None
    assert m.mean([0.5, 1.0, 0.0]) == pytest.approx(0.5)
    assert m.mean([]) is None


@pytest.mark.parametrize("fn", [m.recall_at_k, m.ndcg_at_k])
def test_k_must_be_positive(fn):
    with pytest.raises(ValueError, match="k must be at least 1"):
        fn(RANKING, JUDGED, 0)
