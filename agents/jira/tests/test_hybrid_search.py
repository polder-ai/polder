"""Hybrid search: dense plus keyword (BM25) candidates, fused with RRF (#478).

The stand-in embedder sees a handful of common words only, never a number or a name, so to the
dense side all documents that use those words look alike. The keyword
index must find the exact word, an issue key above all.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterator
from pathlib import Path

import numpy as np
import pytest
import yaml

from polder_agent_jira.config import EmbeddingsConfig, Settings, load_config
from polder_agent_jira.rag import search as search_mod
from polder_agent_jira.rag.index_manager import IndexManager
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


QUESTION = "show the status of OPS-0107"


def _is_target(doc: dict) -> bool:
    return bool(doc["issue_key"].endswith("-0107"))


def _docs(project: str) -> list[dict]:
    """Twelve issues alike to the dense side; the target is a little less similar."""
    return [
        {
            "issue_key": f"{project}-{100 + i:04d}",
            "summary": "Printer error",
            "text": "Restart the office printer after the error"
            + (" quarterly in Zandvoort" if i == TARGET else ""),
            "metadata": {"project_key": project, "issue_key": f"{project}-{100 + i:04d}"},
        }
        for i in range(12)
    ]


def _build(settings: Settings, embedder: CommonWordsEmbedder, shard: str, docs: list[dict]) -> None:
    mgr = IndexManager(settings.embeddings, shard, hybrid=settings.search.hybrid.enabled)
    mgr.embedder = embedder
    mgr.rebuild_from(docs)
    mgr.save()


def _found(hits: list[dict]) -> bool:
    return any(hit["issue_key"] == "OPS-0107" for hit in hits)


@pytest.mark.parametrize("question", ["show the status of OPS-0107", "printer error for Zandvoort"])
def test_exact_tokens_are_found_by_keywords_when_dense_misses(
    settings: Settings, embedder: CommonWordsEmbedder, question: str
) -> None:
    _build(settings, embedder, "OPS", _docs("OPS"))

    settings.search.hybrid.enabled = False
    assert not _found(search_mod.search(question, settings, k=5, project_keys=[]))

    settings.search.hybrid.enabled = True
    hits = search_mod.search(question, settings, k=5, project_keys=[])
    assert _found(hits)
    assert len(hits) == 5


def test_a_keyword_hit_carries_its_dense_score(
    settings: Settings, embedder: CommonWordsEmbedder
) -> None:
    """So a floor on the score, or a comparison between hits, means what it did."""
    _build(settings, embedder, "OPS", _docs("OPS"))
    settings.search.hybrid.dense_top_k = 4

    hits = search_mod.search(QUESTION, settings, k=4, project_keys=[])

    target = next(hit for hit in hits if hit["issue_key"] == "OPS-0107")
    assert "bm25_score" in target
    dense = embedder.embed([target["chunk"]])[0] @ embedder.embed([QUESTION])[0]
    assert target["score"] == pytest.approx(float(dense), rel=1e-5)


def test_both_sides_search_the_selected_shards_only(
    settings: Settings, embedder: CommonWordsEmbedder
) -> None:
    _build(settings, embedder, "OPS", _docs("OPS"))
    _build(settings, embedder, "WEB", [d for d in _docs("WEB") if not _is_target(d)])

    hits = search_mod.search(QUESTION, settings, k=20, project_keys=["WEB"])
    assert {hit["project_key"] for hit in hits} == {"WEB"}
    assert not any("0107" in hit["chunk"] for hit in hits)

    # Two selected shards make one ranking, with the only exact match first.
    hits = search_mod.search(QUESTION, settings, k=20, project_keys=["OPS", "WEB"])
    assert {hit["project_key"] for hit in hits} == {"OPS", "WEB"}
    assert "0107" in hits[0]["chunk"]


def test_switched_off_it_is_the_dense_search_unchanged(
    settings: Settings, embedder: CommonWordsEmbedder, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.search.hybrid.enabled = False
    _build(settings, embedder, "OPS", _docs("OPS"))
    assert not keyword_path(settings.embeddings, "OPS").exists()

    def _never(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("the keyword index must not be consulted")

    monkeypatch.setattr(IndexManager, "keyword_rows", _never)
    hits = search_mod.search(QUESTION, settings, k=5, project_keys=[])

    scores = [hit["score"] for hit in hits]
    assert len(hits) == 5
    assert scores == sorted(scores, reverse=True)
    assert not any("rrf_score" in hit for hit in hits)


def test_a_shard_from_before_hybrid_search_still_answers(
    settings: Settings, embedder: CommonWordsEmbedder, caplog: pytest.LogCaptureFixture
) -> None:
    _build(settings, embedder, "OPS", _docs("OPS"))
    keyword_path(settings.embeddings, "OPS").unlink()

    with caplog.at_level(logging.INFO, logger="jira.rag.index"):
        # Dense only until the keyword index is built in the background.
        assert len(search_mod.search(QUESTION, settings, k=5, project_keys=[])) == 5
        shard = search_mod._get_shard(settings.embeddings, "OPS")
        assert shard is not None
        assert shard.wait_for_keyword_index(timeout=30)

    assert _found(search_mod.search(QUESTION, settings, k=5, project_keys=[]))
    # In the agent's own log file, and without the question.
    assert "building the keyword index" in caplog.text
    assert "0107" not in caplog.text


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
