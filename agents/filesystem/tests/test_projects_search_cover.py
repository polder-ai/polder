"""Project search gives every document a turn before a second chunk of any (#318)."""

from __future__ import annotations

import re

import numpy as np
import pytest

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


def _pinned(doc: str, kind: str, score: float = 0.0) -> dict[str, object]:
    return {**_hit(doc, score), "pinned": kind}


def test_without_a_key_the_hits_keep_their_order():
    hits = [_hit("a", 0.1), _hit("a", 0.2), _hit("b", 0.9), _hit("c", 0.5)]
    assert [h["score"] for h in cover_documents(hits, 3, key=None)] == [0.1, 0.9, 0.5]
    assert [h["score"] for h in cover_documents(hits, 4, key=None)] == [0.1, 0.2, 0.9, 0.5]


def test_pinned_hits_keep_a_place():
    hits = [_pinned("x", "exact_code"), *(_hit(f"d{i}", 0.5) for i in range(9))]
    hits.append(_pinned("s", "first_dense", 0.9))
    assert _docs(cover_documents(hits, 3, key=None)) == ["x", "d0", "s"]
    assert _docs(cover_documents(hits, 2, key=None)) == ["x", "s"]
    assert _docs(cover_documents(hits, 1, key=None)) == ["x"]


def test_exact_codes_leave_one_place_for_the_best_dense_hit():
    hits = [_pinned(f"x{i}", "exact_code") for i in range(3)] + [_pinned("s", "first_dense")]
    assert _docs(cover_documents(hits, 2, key=None)) == ["x0", "s"]
    assert _docs(cover_documents(hits[:3], 2, key=None)) == ["x0", "x1"]


def test_pinned_hits_never_reduce_the_number_of_documents():
    # The best dense hit is another chunk of the document with the code.
    hits = [_pinned("a", "exact_code"), _hit("b", 0.5), _hit("c", 0.4)]
    hits.append(_pinned("a", "first_dense", 0.9))
    assert _docs(cover_documents(hits, 3, key=None)) == ["a", "b", "c"]
    assert _docs(cover_documents(hits, 4, key=None)) == ["a", "b", "c", "a"]


# --- end to end: the widening loop over a real shard ------------------------------------------

from polder_agent_filesystem.projects import search as project_search_mod  # noqa: E402
from polder_agent_filesystem.projects.ingest import ingest_project  # noqa: E402
from polder_agent_filesystem.projects.search import search_project  # noqa: E402
from polder_agent_filesystem.projects.store import ProjectStore, open_project_db  # noqa: E402
from polder_agent_filesystem.rag import search as search_mod  # noqa: E402

PID = "0b6f3f5e-1c2d-4e5f-8a9b-0c1d2e3f4a5b"


def test_a_question_over_a_project_returns_a_hit_of_every_document(projects_settings, bow_embedder):
    """One document is far more similar to the question and has many chunks; 13 documents in all.

    The first widening step holds chunks of the dominant document only. The search must widen
    until every document is represented, and rank the best document's chunks no higher than one
    each before the others (#318).
    """
    search_mod.invalidate_shard_cache()
    paths = ProjectStore(projects_settings.projects).paths(PID)
    paths.files_dir.mkdir(parents=True)
    ids = [f"2d8b5c70-3e4f-4061-8cbd-2e3f4a5b6c{i:02x}" for i in range(13)]
    with open_project_db(paths.db_path, create=True) as db:
        for i, did in enumerate(ids):
            if i == 0:
                text = "\n\n".join(["tariff grain price period one tariff grain price"] * 12)
            else:
                text = f"price list period {i + 1}: grain A costs {i + 1} per kilo"
            paths.file_path(did, "txt").write_text(text, encoding="utf-8")
            db.add_document(did, "txt", len(text), "0" * 64)
    ingest_project(projects_settings, PID, embedder=bow_embedder)

    hits = search_project(projects_settings, PID, "tariff grain price", 13)
    assert {h["documentId"] for h in hits} == set(ids)
    assert len(hits) == 13
    search_mod.invalidate_shard_cache()


class _ChosenEmbedder:
    """The similarity a chunk has to any question is written in its text: ``sim900``."""

    dimension = 2

    def embed(self, texts, show_progress_bar=None):
        marks = [re.search(r"sim(\d{3})", text) for text in texts]
        found = [int(m.group(1)) / 1000 if m else 1.0 for m in marks]
        return np.array([[s, (1 - s * s) ** 0.5] for s in found], dtype="float32")


def _ingest_27(settings, embedder) -> tuple[list[str], str]:
    """25 documents that share the question's words, the most similar one, and one with the code."""
    words = "which payment terms apply to this invoice"
    paths = ProjectStore(settings.projects).paths(PID)
    paths.files_dir.mkdir(parents=True)
    ids = [f"2d8b5c70-3e4f-4061-8cbd-2e3f4a5b6c{i:02x}" for i in range(27)]
    texts = [f"{words} sim{900 - i}" for i in range(25)]
    texts += ["Settlement is expected sim990", "Reference INV-2024-0042 archived sim200"]
    with open_project_db(paths.db_path, create=True) as db:
        for did, text in zip(ids, texts, strict=True):
            paths.file_path(did, "txt").write_text(text, encoding="utf-8")
            db.add_document(did, "txt", len(text), "0" * 64)
    ingest_project(settings, PID, embedder=embedder)
    return ids, f"{words} INV-2024-0042"


@pytest.fixture
def chosen(projects_settings, monkeypatch):
    fake = _ChosenEmbedder()
    monkeypatch.setattr(project_search_mod, "get_query_embedder", lambda config: fake)
    search_mod.invalidate_shard_cache()
    yield fake
    search_mod.invalidate_shard_cache()


@pytest.mark.parametrize("top_k", [2, 8])
def test_the_code_and_the_best_dense_hit_survive_the_choice_per_document(
    projects_settings, chosen, top_k
):
    """The choice per document must not sort by ``rrf_score`` again (#513)."""
    ids, question = _ingest_27(projects_settings, chosen)
    found = [h["documentId"] for h in search_project(projects_settings, PID, question, top_k)]
    assert found[0] == ids[26]
    assert ids[25] in found
    assert len(set(found)) == len(found) == top_k


def test_a_deleted_document_with_the_code_never_comes_back(projects_settings, chosen):
    ids, question = _ingest_27(projects_settings, chosen)
    paths = ProjectStore(projects_settings.projects).paths(PID)
    with open_project_db(paths.db_path, create=False) as db:
        assert db.delete_document(ids[26])[0]
    # The shard still holds its chunk until a job compacts it.
    found = [h["documentId"] for h in search_project(projects_settings, PID, question, 8)]
    assert ids[26] not in found
    assert len(found) == 8
