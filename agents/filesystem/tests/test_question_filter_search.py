"""Question filters in the domain search (#437): both sides, the zero-hit fallback, the switch.

A stand-in embedder sees a few common words only, so every invoice ties on the dense side and
neither years nor file types move it: whatever the hits show about dates and types is the
filter's doing. The shards are built in ``tmp_path``; no model, no socket.
"""

from __future__ import annotations

import re
from datetime import date, datetime

import numpy as np
import pytest

from polder_agent_filesystem.config import EmbeddingsConfig, Settings
from polder_agent_filesystem.rag import search as search_mod
from polder_agent_filesystem.rag.index_manager import IndexManager

TODAY = date(2026, 12, 21)
VOCABULARY = ("invoice", "invoices", "customer", "amount", "due", "lease")


class CommonWordsEmbedder:
    dimension = len(VOCABULARY) + 1

    def embed(self, texts, show_progress_bar=None):
        out = np.zeros((len(texts), self.dimension), dtype="float32")
        for i, text in enumerate(texts):
            out[i, -1] = 0.5
            for word in re.findall(r"\w+", text.lower()):
                if word in VOCABULARY:
                    out[i, VOCABULARY.index(word)] += 1.0
            out[i] /= float(np.linalg.norm(out[i]))
        return out


def _doc(i: int, year: int, ext: str, text: str = "") -> dict:
    name = f"invoice-{i:02d}.{ext}"
    return {
        "title": name,
        "text": text or f"Invoice for customer amount due {i:04d}",
        "metadata": {
            "domain": "finance",
            "relpath": name,
            "abspath": f"/srv/share/{name}",
            "extension": ext,
            "mtime": datetime(year, 6, 1, 12).timestamp(),
        },
    }


#: Four invoices a year, 2022 to 2025, alternating PDF and Word.
DOCS = [_doc(i, 2022 + i // 4, "pdf" if i % 2 else "docx") for i in range(16)]


@pytest.fixture
def embedder(monkeypatch):
    fake = CommonWordsEmbedder()
    monkeypatch.setattr(search_mod, "get_query_embedder", lambda config: fake)
    search_mod.invalidate_shard_cache()
    yield fake
    search_mod.invalidate_shard_cache()


@pytest.fixture
def settings(tmp_path) -> Settings:
    settings = Settings()
    settings.embeddings = EmbeddingsConfig(
        index_dir=str(tmp_path / "data"), chunk_max_chars=400, chunk_overlap_chars=0, batch_size=8
    )
    settings.search.recency_boost.enabled = False
    return settings


def _build(settings: Settings, embedder, docs: list[dict]) -> None:
    mgr = IndexManager(settings.embeddings, domain="finance")
    mgr.embedder = embedder
    mgr.rebuild_from(docs)
    mgr.save()
    search_mod.invalidate_shard_cache()


def _year(hit: dict) -> int:
    return datetime.fromtimestamp(hit["mtime"]).year


def _search(question: str, settings: Settings, k: int = 8) -> search_mod.SearchOutcome:
    return search_mod.search_detailed(question, settings, k, domains=[], today=TODAY)


@pytest.mark.parametrize("hybrid", [True, False])
def test_a_year_in_the_question_keeps_that_year(settings, embedder, hybrid):
    settings.search.hybrid.enabled = hybrid
    _build(settings, embedder, DOCS)

    outcome = _search("invoices from 2024", settings)

    assert {_year(h) for h in outcome.hits} == {2024}
    assert len(outcome.hits) == 4  # all of them, though k=8 and every invoice ties
    assert outcome.question_filter == {
        "applied": True,
        "date_from": "2024-01-01",
        "date_to": "2024-12-31",
        "file_types": [],
    }


@pytest.mark.parametrize("hybrid", [True, False])
def test_a_type_and_a_period_filter_together(settings, embedder, hybrid):
    settings.search.hybrid.enabled = hybrid
    _build(settings, embedder, DOCS)

    outcome = _search("de pdf's sinds 2024", settings)

    assert {(_year(h), h["extension"]) for h in outcome.hits} == {(2024, "pdf"), (2025, "pdf")}
    assert len(outcome.hits) == 4
    assert outcome.question_filter is not None
    assert outcome.question_filter["file_types"] == ["pdf"]
    assert outcome.question_filter["date_to"] is None


def test_the_keyword_side_is_filtered_before_its_cut(settings, embedder, monkeypatch):
    """The keyword side gets the filter itself, so a wrong-year match never takes a place."""
    docs = [_doc(i, 2023, "pdf", f"Jansen Jansen Jansen {i}") for i in range(6)]
    target = _doc(6, 2025, "pdf", "Jansen")
    docs.append(target)
    _build(settings, embedder, docs)
    settings.search.hybrid.bm25_top_k = 1
    settings.search.hybrid.dense_top_k = 1
    seen: list[list[int]] = []
    keyword_rows = IndexManager.keyword_rows

    def spy(self, query, k, accept=None, **kw):
        rows = keyword_rows(self, query, k, accept, **kw)
        seen.append([row for row, _ in rows])
        return rows

    monkeypatch.setattr(IndexManager, "keyword_rows", spy)

    outcome = _search("Jansen 2025", settings, k=1)

    assert [h["relpath"] for h in outcome.hits] == [target["metadata"]["relpath"]]
    assert "bm25_score" in outcome.hits[0]
    assert [len(rows) for rows in seen] == [1]  # one candidate, and it is the 2025 one


@pytest.mark.parametrize("hybrid", [True, False])
def test_a_filter_that_leaves_nothing_falls_back_to_unfiltered(settings, embedder, hybrid, caplog):
    settings.search.hybrid.enabled = hybrid
    _build(settings, embedder, DOCS)
    question = "Excel invoices from 2019"

    outcome = _search(question, settings)

    settings.search.question_filters.enabled = False
    unfiltered = _search(question, settings)
    assert outcome.hits == unfiltered.hits
    assert len(outcome.hits) == 8
    assert outcome.question_filter == {
        "applied": False,
        "date_from": "2019-01-01",
        "date_to": "2019-12-31",
        "file_types": ["xls", "xlsx"],
    }
    assert "2019" not in caplog.text  # nothing of the question in the log


@pytest.mark.parametrize("hybrid", [True, False])
def test_switched_off_the_question_is_searched_as_it_reads(settings, embedder, hybrid, monkeypatch):
    settings.search.hybrid.enabled = hybrid
    _build(settings, embedder, DOCS)
    settings.search.question_filters.enabled = False
    monkeypatch.setattr(
        search_mod, "recognize", lambda *a, **kw: pytest.fail("filters are switched off")
    )

    outcome = _search("invoices from 2024", settings)

    assert outcome.question_filter is None
    assert len({_year(h) for h in outcome.hits}) > 1
    assert outcome.hits == search_mod.search("invoices", settings, 8, domains=[])


def test_a_question_without_a_filter_reports_none(settings, embedder):
    _build(settings, embedder, DOCS)
    outcome = _search("invoices for the customer", settings)
    assert outcome.question_filter is None
    assert len(outcome.hits) == 8
