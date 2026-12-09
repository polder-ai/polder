"""Project search gives every document a turn before a second chunk of any (#318)."""

from __future__ import annotations

from polder_agent_filesystem.projects.search import cover_documents


def _hit(doc: str, score: float) -> dict[str, object]:
    return {"document_id": doc, "score": score}


def _docs(hits: list[dict[str, object]]) -> list[object]:
    return [h["document_id"] for h in hits]


def test_every_document_is_in_before_a_second_chunk_of_any():
    hits = [_hit("a", 0.9), _hit("a", 0.88), _hit("a", 0.87), _hit("b", 0.5), _hit("c", 0.4)]
    assert _docs(cover_documents(hits, 3)) == ["a", "b", "c"]


def test_left_over_places_go_by_score_and_the_result_is_ordered_by_score():
    hits = [_hit("c", 0.4), _hit("a", 0.9), _hit("b", 0.5), _hit("a", 0.88), _hit("b", 0.45)]
    out = cover_documents(hits, 4)
    assert [h["score"] for h in out] == [0.9, 0.88, 0.5, 0.4]


def test_more_documents_than_places_keeps_the_best_documents_one_chunk_each():
    hits = [_hit(f"d{i}", 1.0 - i / 100) for i in range(13)] + [_hit("d0", 0.995)]
    out = cover_documents(hits, 8)
    assert _docs(out) == [f"d{i}" for i in range(8)]


def test_thirteen_period_lists_all_reach_the_answer():
    # The beta-test case: 13 price lists that match "the whole year" about equally, two of
    # them with several strong chunks. Plain top-k by score would keep 5 lists at most.
    hits = [_hit("p01", 0.81), _hit("p01", 0.80), _hit("p02", 0.80), _hit("p02", 0.79)]
    hits += [_hit(f"p{i:02d}", 0.7) for i in range(3, 14)]
    assert sorted(set(_docs(cover_documents(hits, 13)))) == [f"p{i:02d}" for i in range(1, 14)]


def test_no_hits_and_a_short_list():
    assert cover_documents([], 5) == []
    assert _docs(cover_documents([_hit("a", 0.2)], 5)) == ["a"]
