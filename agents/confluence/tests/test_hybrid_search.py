"""Hybrid search: dense plus keyword (BM25) candidates, fused with RRF (#478).

The stand-in embedder sees a handful of common words only, never a number or a name, so to the
dense side all documents that use those words look alike. The keyword
index must find the exact word, also when only the title has it.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterator
from pathlib import Path

import numpy as np
import pytest
import yaml

from polder_agent_confluence.config import EmbeddingsConfig, Settings, load_config
from polder_agent_confluence.rag import search as search_mod
from polder_agent_confluence.rag.index_manager import IndexManager
from polder_sdk.shard_index import keyword_path

TARGET = 7  # the document every question is after; not among the first dense places

#: The only words the stand-in embedder sees, each on its own dimension.
VOCABULARY = ("printer", "error", "office", "restart", "the", "about", "show", "quarterly")


class CommonWordsEmbedder:
    """Counts of a few common words: numbers, codes and names are invisible to it."""

    dimension = len(VOCABULARY) + 1

    def embed(self, texts: list[str], **_kwargs: object) -> np.ndarray:
        out = np.zeros((len(texts), self.dimension), dtype="float32")
        for i, text in enumerate(texts):
            out[i, -1] = 0.5  # never a zero vector
            for word in re.findall(r"\w+", text.lower()):
                if word in VOCABULARY:
                    out[i, VOCABULARY.index(word)] += 1.0
            out[i] /= np.linalg.norm(out[i])
        return out


@pytest.fixture
def embedder(monkeypatch: pytest.MonkeyPatch) -> Iterator[CommonWordsEmbedder]:
    fake = CommonWordsEmbedder()
    monkeypatch.setattr(search_mod, "get_query_embedder", lambda _config: fake)
    search_mod.invalidate_shard_cache()
    yield fake
    search_mod.invalidate_shard_cache()


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    result = Settings()
    result.embeddings = EmbeddingsConfig(index_dir=str(tmp_path / "index"))
    return result


QUESTION = "the printer error HP-0107"


def _is_target(doc: dict) -> bool:
    return bool(doc["metadata"]["page_id"] == str(TARGET))


def _docs(space: str) -> list[dict]:
    """Twelve pages alike to the dense side; the target is a little less similar."""
    return [
        {
            "title": "Printer Zandvoort" if i == TARGET else f"Printer {i}",
            "text": f"Restart the office printer after error HP-{100 + i:04d}"
            + (" quarterly" if i == TARGET else ""),
            "metadata": {"space_key": space, "page_id": str(i), "source": "zip"},
        }
        for i in range(12)
    ]


def _build(settings: Settings, embedder: CommonWordsEmbedder, shard: str, docs: list[dict]) -> None:
    mgr = IndexManager(settings.embeddings, shard, hybrid=settings.search.hybrid.enabled)
    mgr.embedder = embedder
    mgr.rebuild_from(docs)
    mgr.save()


def _found(hits: list[dict]) -> bool:
    return any(hit["page_id"] == str(TARGET) for hit in hits)


@pytest.mark.parametrize("question", ["the printer error HP-0107", "restart about Zandvoort"])
def test_exact_tokens_are_found_by_keywords_when_dense_misses(
    settings: Settings, embedder: CommonWordsEmbedder, question: str
) -> None:
    _build(settings, embedder, "HR", _docs("HR"))

    settings.search.hybrid.enabled = False
    assert not _found(search_mod.search(question, settings, k=5, space_keys=[]))

    settings.search.hybrid.enabled = True
    hits = search_mod.search(question, settings, k=5, space_keys=[])
    assert _found(hits)
    assert len(hits) == 5


def test_a_keyword_hit_carries_its_dense_score(
    settings: Settings, embedder: CommonWordsEmbedder
) -> None:
    """So a floor on the score, or a comparison between hits, means what it did."""
    _build(settings, embedder, "HR", _docs("HR"))
    settings.search.hybrid.dense_top_k = 4

    hits = search_mod.search(QUESTION, settings, k=4, space_keys=[])

    target = next(hit for hit in hits if hit["page_id"] == str(TARGET))
    assert "bm25_score" in target
    dense = embedder.embed([target["chunk"]])[0] @ embedder.embed([QUESTION])[0]
    assert target["score"] == pytest.approx(float(dense), rel=1e-5)


def test_both_sides_search_the_selected_shards_only(
    settings: Settings, embedder: CommonWordsEmbedder
) -> None:
    _build(settings, embedder, "HR", _docs("HR"))
    _build(settings, embedder, "IT", [d for d in _docs("IT") if not _is_target(d)])

    hits = search_mod.search(QUESTION, settings, k=20, space_keys=["IT"])
    assert {hit["space_key"] for hit in hits} == {"IT"}
    assert not any("0107" in hit["chunk"] for hit in hits)

    # Two selected shards make one ranking, with the only exact match first.
    hits = search_mod.search(QUESTION, settings, k=20, space_keys=["HR", "IT"])
    assert {hit["space_key"] for hit in hits} == {"HR", "IT"}
    assert "0107" in hits[0]["chunk"]


def test_switched_off_it_is_the_dense_search_unchanged(
    settings: Settings, embedder: CommonWordsEmbedder, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.search.hybrid.enabled = False
    _build(settings, embedder, "HR", _docs("HR"))
    assert not keyword_path(settings.embeddings, "HR").exists()

    def _never(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("the keyword index must not be consulted")

    monkeypatch.setattr(IndexManager, "keyword_rows", _never)
    hits = search_mod.search(QUESTION, settings, k=5, space_keys=[])

    scores = [hit["score"] for hit in hits]
    assert len(hits) == 5
    assert scores == sorted(scores, reverse=True)
    assert not any("rrf_score" in hit for hit in hits)


def test_a_shard_from_before_hybrid_search_still_answers(
    settings: Settings, embedder: CommonWordsEmbedder, caplog: pytest.LogCaptureFixture
) -> None:
    _build(settings, embedder, "HR", _docs("HR"))
    keyword_path(settings.embeddings, "HR").unlink()

    with caplog.at_level(logging.INFO, logger="confluence.rag.index"):
        # Dense only until the keyword index is built in the background.
        assert len(search_mod.search(QUESTION, settings, k=5, space_keys=[])) == 5
        shard = search_mod._get_shard(settings.embeddings, "HR")
        assert shard is not None
        assert shard.wait_for_keyword_index(timeout=30)

    assert _found(search_mod.search(QUESTION, settings, k=5, space_keys=[]))
    # In the agent's own log file, and without the question.
    assert "building the keyword index" in caplog.text
    assert "0107" not in caplog.text


# --- the context bonus (labels and ancestors) ------------------------------------------------


def _labeled(docs: list[dict]) -> list[dict]:
    for doc in docs:
        if _is_target(doc):
            doc["_context"] = {"labels": ["scanner"]}
    return docs


def test_the_bonus_counts_in_the_score_of_dense_and_keyword_hits(
    settings: Settings, embedder: CommonWordsEmbedder
) -> None:
    _build(settings, embedder, "HR", _labeled(_docs("HR")))
    question = "the printer error HP-0107 of the scanner"
    weight = settings.retrieval.boost.label

    for dense_top_k in (20, 4):  # the target is a dense candidate, or a keyword one only
        settings.search.hybrid.dense_top_k = dense_top_k
        settings.retrieval.candidate_factor = 1
        hits = search_mod.search(question, settings, k=4, space_keys=[])
        target = next(hit for hit in hits if hit["page_id"] == str(TARGET))
        assert target["context_bonus"] == pytest.approx(weight)
        assert target["score"] == pytest.approx(target["base_score"] + weight)
        dense = embedder.embed([target["chunk"]])[0] @ embedder.embed([question])[0]
        assert target["base_score"] == pytest.approx(float(dense), rel=1e-5)
        assert sum("context_bonus" in hit for hit in hits) == 1


def test_the_bonus_works_on_the_wider_field(
    settings: Settings, embedder: CommonWordsEmbedder, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``k * candidate_factor`` dense candidates, also when ``dense_top_k`` is lower."""
    _build(settings, embedder, "HR", _labeled(_docs("HR")))
    monkeypatch.setattr(IndexManager, "keyword_rows", lambda *_args, **_kwargs: [])
    settings.search.hybrid.dense_top_k = 1
    settings.retrieval.boost.label = settings.retrieval.boost.cap = 0.9
    question = "the printer error of the scanner"

    settings.retrieval.candidate_factor = 1
    assert not _found(search_mod.search(question, settings, k=2, space_keys=[]))

    settings.retrieval.candidate_factor = 6
    assert search_mod.search(question, settings, k=2, space_keys=[])[0]["page_id"] == str(TARGET)


# --- configuration ---------------------------------------------------------------------------


def _load(tmp_path: Path, search: object) -> Settings:
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"search": search}), encoding="utf-8")
    return load_config(path)


def test_the_settings_are_read_and_default_to_on(tmp_path: Path) -> None:
    assert _load(tmp_path, None).search.hybrid.enabled is True
    hybrid = _load(tmp_path, {"hybrid": {"enabled": False, "rrf_k": 10}}).search.hybrid
    assert (hybrid.enabled, hybrid.rrf_k, hybrid.bm25_top_k) == (False, 10, 20)


@pytest.mark.parametrize(
    "search", [{"hybrid": {"bm25_top_k": 0}}, {"hybrid": {"enabled": "no"}}, {"hybrid": False}]
)
def test_a_wrong_setting_is_refused(tmp_path: Path, search: object) -> None:
    with pytest.raises(ValueError, match=r"search\.hybrid"):
        _load(tmp_path, search)


def test_the_example_shows_the_defaults() -> None:
    example = Path(__file__).parents[1] / "config.example.yaml"
    assert load_config(example).search == Settings().search
