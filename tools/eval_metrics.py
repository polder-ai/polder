"""Retrieval measures for the evaluation sets: Recall@k, reciprocal rank, and nDCG@k.

Pure functions over a ranked list of document ids and the graded judgments of one question.
Standard library only; no I/O. ``tools/eval_retrieval.py`` uses them per question and averages
the results per agent and per question kind (see ``docs/operations/evaluation.md``).

Conventions:

- ``ranking`` is the list of document ids in rank order, best first. Duplicates (several chunks
  of one document) are removed first with :func:`dedupe`, so a document counts once, at the rank
  of its best chunk.
- ``relevant`` maps a document id to its grade: 1 = useful (part of the answer, or needed
  context), 2 = holds the answer, 3 = holds the whole answer. Grade 0 and documents that are
  not listed are not relevant.
- Recall@k and the reciprocal rank treat every grade above 0 as relevant. nDCG@k uses the grade
  as gain, ``2**grade - 1``, with the discount ``log2(rank + 1)``.
- A question without a relevant document scores 0 on every measure; the loader refuses such a
  question, so this only matters to callers that build judgments themselves.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence


def dedupe(ranking: Iterable[str]) -> list[str]:
    """The ranking with each document id kept at its first (best) position."""
    return list(dict.fromkeys(ranking))


def _relevant_ids(relevant: Mapping[str, int]) -> set[str]:
    return {doc for doc, grade in relevant.items() if grade > 0}


def recall_at_k(ranking: Sequence[str], relevant: Mapping[str, int], k: int) -> float:
    """Share of the relevant documents found in the first ``k`` positions."""
    if k < 1:
        raise ValueError("k must be at least 1")
    wanted = _relevant_ids(relevant)
    if not wanted:
        return 0.0
    found = wanted.intersection(ranking[:k])
    return len(found) / len(wanted)


def reciprocal_rank(
    ranking: Sequence[str], relevant: Mapping[str, int], k: int | None = None
) -> float:
    """``1 / rank`` of the first relevant document within the first ``k`` positions, else 0.

    Averaged over the questions this is the mean reciprocal rank (MRR, or MRR@k with ``k``).
    """
    if k is not None and k < 1:
        raise ValueError("k must be at least 1")
    wanted = _relevant_ids(relevant)
    window = ranking if k is None else ranking[:k]
    for rank, doc in enumerate(window, start=1):
        if doc in wanted:
            return 1.0 / rank
    return 0.0


def _gain(grade: int) -> float:
    return float(2**grade - 1) if grade > 0 else 0.0


def dcg(grades: Sequence[int]) -> float:
    """Discounted cumulative gain of grades in rank order (rank 1 first)."""
    return sum(_gain(g) / math.log2(rank + 1) for rank, g in enumerate(grades, start=1))


def ndcg_at_k(ranking: Sequence[str], relevant: Mapping[str, int], k: int) -> float:
    """DCG of the first ``k`` positions divided by the DCG of the ideal order (0..1)."""
    if k < 1:
        raise ValueError("k must be at least 1")
    ideal = dcg(sorted((g for g in relevant.values() if g > 0), reverse=True)[:k])
    if ideal == 0:
        return 0.0
    actual = dcg([max(relevant.get(doc, 0), 0) for doc in ranking[:k]])
    return actual / ideal


def first_relevant_rank(ranking: Sequence[str], relevant: Mapping[str, int]) -> int | None:
    """1-based rank of the first relevant document, or None when none is ranked."""
    wanted = _relevant_ids(relevant)
    for rank, doc in enumerate(ranking, start=1):
        if doc in wanted:
            return rank
    return None


def mean(values: Iterable[float]) -> float | None:
    """Arithmetic mean, or None without values."""
    items = list(values)
    return sum(items) / len(items) if items else None
