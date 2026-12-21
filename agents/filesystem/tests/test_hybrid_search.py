"""Hybrid search: dense plus keyword (BM25) candidates, fused with RRF (#296).

The stand-in embedder sees a handful of common words only, never numbers or names, so the
dense side cannot tell "invoice 0042" from "invoice 0017" or Jansen from Mustermann: exactly
the beta tester's complaint. The invoice asked for is also a little less similar than the
rest, so dense search alone never ranks it in the first places. The keyword
index must find the exact token, must never return a chunk the dense side would have filtered
out (another shard, a deleted project document), and must stay in step with the shard.
"""

from __future__ import annotations

import logging
import re

import numpy as np
import pytest

from polder_agent_filesystem.cli import rebuild_index
from polder_agent_filesystem.config import EmbeddingsConfig, Settings, load_config
from polder_agent_filesystem.projects.ingest import ingest_project
from polder_agent_filesystem.projects.search import search_project
from polder_agent_filesystem.projects.store import SHARD_DOMAIN, ProjectStore, open_project_db
from polder_agent_filesystem.rag import search as search_mod
from polder_agent_filesystem.rag.index_manager import IndexManager, _keyword_path
from polder_sdk.keyword_index import KeywordIndex

TARGET = 7  # the invoice every question is after; not among the first dense places


#: The only words the stand-in embedder sees, each on its own dimension.
VOCABULARY = ("invoice", "invoices", "customer", "amount", "due", "show", "from", "quarterly")


class CommonWordsEmbedder:
    """Counts of a few common words: numbers, years and names are invisible to it."""

    dimension = len(VOCABULARY) + 1

    def embed(self, texts, show_progress_bar=None):
        out = np.zeros((len(texts), self.dimension), dtype="float32")
        for i, text in enumerate(texts):
            out[i, -1] = 0.5  # never a zero vector
            for word in re.findall(r"\w+", text.lower()):
                if word in VOCABULARY:
                    out[i, VOCABULARY.index(word)] += 1.0
            norm = float(np.linalg.norm(out[i]))
            if norm:
                out[i] /= norm
        return out


def _invoice(i: int, surname: str = "") -> dict:
    # The same common words in every invoice (so the dense side ties); the number, year and
    # surname differ.
    name = surname or "Mustermann"
    # One extra common word makes the target's vector a little less similar to any question
    # without that word.
    extra = " quarterly" if i == TARGET else ""
    text = f"Invoice INV-{2010 + i}-{i:04d} for customer {name}{extra} amount due {i:04d}"
    return {
        "title": f"invoice-{i:02d}.txt",
        "text": text,
        "metadata": {
            "domain": "finance",
            "relpath": f"invoice-{i:02d}.txt",
            "abspath": f"/srv/share/invoice-{i:02d}.txt",
            "mtime": 0,
        },
    }


def _docs(target_surname: str = "Jansen") -> list[dict]:
    return [_invoice(i, target_surname if i == TARGET else "") for i in range(12)]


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


def _build(settings: Settings, embedder, domain: str, docs: list[dict]) -> IndexManager:
    mgr = IndexManager(settings.embeddings, domain=domain)
    mgr.embedder = embedder
    mgr.rebuild_from(docs)
    mgr.save()
    search_mod.invalidate_shard_cache()
    return mgr


def _target_found(hits: list[dict]) -> bool:
    return any(h.get("relpath") == f"invoice-{TARGET:02d}.txt" for h in hits)


# --- the beta tester's questions -------------------------------------------------------------


@pytest.mark.parametrize(
    "question",
    [
        f"Show invoice INV-{2010 + TARGET}-{TARGET:04d}",  # an invoice number
        f"invoices from {2010 + TARGET}",  # a year
        "invoices for Jansen",  # a surname
    ],
)
def test_exact_tokens_are_found_by_keywords_when_dense_misses(settings, embedder, question):
    _build(settings, embedder, "finance", _docs())

    settings.search.hybrid.enabled = False
    assert not _target_found(search_mod.search(question, settings, k=5, domains=[]))

    settings.search.hybrid.enabled = True
    hits = search_mod.search(question, settings, k=5, domains=[])
    assert _target_found(hits)
    assert len(hits) == 5


def test_a_keyword_only_hit_keeps_a_dense_score_and_the_order_is_fused(settings, embedder):
    _build(settings, embedder, "finance", _docs())
    hits = search_mod.search("invoices for Jansen", settings, k=4, domains=[])
    q_emb = embedder.embed(["invoices for Jansen"])
    rrf = [h["rrf_score"] for h in hits]
    assert rrf == sorted(rrf, reverse=True)
    target = next(h for h in hits if h["relpath"] == f"invoice-{TARGET:02d}.txt")
    assert "bm25_score" in target
    # The dense score of the chunk itself, as the dense side would have reported it.
    expected = float(embedder.embed([target["chunk"]])[0] @ q_emb[0])
    assert target["score"] == pytest.approx(expected, rel=1e-5)
    assert all(not str(key).startswith("_") for key in target)


def test_disabled_is_the_dense_search_unchanged(settings, embedder, monkeypatch):
    mgr = _build(settings, embedder, "finance", _docs())
    settings.search.hybrid.enabled = False

    def no_keywords(*args, **kwargs):
        raise AssertionError("the keyword index must not be consulted")

    monkeypatch.setattr(IndexManager, "keyword_rows", no_keywords)
    question = "invoices for Jansen"
    hits = search_mod.search(question, settings, k=5, domains=[])
    dense = mgr.search_with_embedded_query(embedder.embed([question]), k=5)
    assert [h["chunk"] for h in hits] == [h["chunk"] for h in dense]
    assert [h["score"] for h in hits] == [h["score"] for h in dense]
    assert all("rrf_score" not in h and "bm25_score" not in h for h in hits)


# --- filters: a keyword hit never comes from where the dense side would not look --------------


def test_keyword_hits_respect_domain_routing(settings, embedder):
    _build(settings, embedder, "finance", _docs())
    _build(
        settings,
        embedder,
        "hr",
        [
            {
                "title": "handbook.txt",
                "text": "Staff handbook for new colleagues",
                "metadata": {"domain": "hr", "relpath": "handbook.txt", "abspath": "/srv/hb.txt"},
            }
        ],
    )
    hits = search_mod.search("invoices for Jansen", settings, k=3, domains=["hr"])
    assert hits
    assert all(h["domain"] == "hr" for h in hits)


PID = "0b6f3f5e-1c2d-4e5f-8a9b-0c1d2e3f4a5b"


def test_a_deleted_project_document_never_comes_back_through_keywords(
    projects_settings, bow_embedder
):
    search_mod.invalidate_shard_cache()
    paths = ProjectStore(projects_settings.projects).paths(PID)
    paths.files_dir.mkdir(parents=True)
    keep = "2d8b5c70-3e4f-4061-8cbd-2e3f4a5b6c01"
    gone = "2d8b5c70-3e4f-4061-8cbd-2e3f4a5b6c02"
    texts = {
        keep: "Quarterly report about grain prices and harvest volumes",
        gone: "Invoice INV-2024-0042 for Jansen about grain deliveries",
    }
    with open_project_db(paths.db_path, create=True) as db:
        for did, text in texts.items():
            paths.file_path(did, "txt").write_text(text, encoding="utf-8")
            db.add_document(did, "txt", len(text), "0" * 64)
    ingest_project(projects_settings, PID, embedder=bow_embedder)

    hits = search_project(projects_settings, PID, "INV-2024-0042 Jansen", 5)
    assert hits[0]["documentId"] == gone

    with open_project_db(paths.db_path, create=False) as db:
        assert db.delete_document(gone)[0]
    # The shard still holds the deleted document's chunks until a job compacts it.
    hits = search_project(projects_settings, PID, "INV-2024-0042 Jansen", 5)
    assert [h["documentId"] for h in hits] == [keep]
    search_mod.invalidate_shard_cache()


def test_project_keyword_hits_count_only_ready_documents(projects_settings, bow_embedder):
    """Filtered keyword hits never take the places of ready ones (filter before the cut)."""
    search_mod.invalidate_shard_cache()
    projects_settings.search.hybrid.bm25_top_k = 1
    paths = ProjectStore(projects_settings.projects).paths(PID)
    paths.files_dir.mkdir(parents=True)
    ids = [f"2d8b5c70-3e4f-4061-8cbd-2e3f4a5b6c{i:02x}" for i in range(4)]
    with open_project_db(paths.db_path, create=True) as db:
        for i, did in enumerate(ids):
            text = "zebra " * (4 - i) + f"filler words number {i}"
            paths.file_path(did, "txt").write_text(text, encoding="utf-8")
            db.add_document(did, "txt", len(text), "0" * 64)
    ingest_project(projects_settings, PID, embedder=bow_embedder)
    mgr = search_mod._get_shard(
        _project_config(projects_settings, paths), SHARD_DOMAIN, max_cached=4
    )
    assert mgr is not None
    ready = {ids[3]}
    rows = mgr.keyword_rows(
        "zebra", 1, accept=lambda row: mgr.record_value(row, "document_id") in ready
    )
    assert len(rows) == 1
    assert mgr.record_value(rows[0][0], "document_id") == ids[3]
    search_mod.invalidate_shard_cache()


def _project_config(settings, paths):
    from polder_agent_filesystem.projects.store import embeddings_config

    return embeddings_config(settings, paths)


# --- the keyword index stays in step with the shard -----------------------------------------


def test_reparse_and_delete_keep_the_keyword_index_in_sync(settings, embedder, tmp_path):
    docs = _docs()
    mgr = _build(settings, embedder, "finance", docs)
    path = _keyword_path(settings.embeddings, "finance")
    assert path.is_file()

    # Re-parse: the target's text changes; its old surname must be gone, the new one found.
    docs[TARGET] = _invoice(TARGET, "Pietersen")
    mgr = _build(settings, embedder, "finance", docs)
    hits = search_mod.search("Jansen", settings, k=12, domains=[])
    assert not any("Jansen" in h["chunk"] or "bm25_score" in h for h in hits)
    assert _target_found(search_mod.search("invoices for Pietersen", settings, k=5, domains=[]))

    # Delete: the file leaves the shard and the keyword index with it.
    del docs[TARGET]
    mgr = _build(settings, embedder, "finance", docs)
    loaded, reason = KeywordIndex.load(path, _fingerprint(mgr))
    assert reason == ""
    assert loaded is not None
    assert loaded.search("Pietersen", 5) == []
    assert not _target_found(search_mod.search("Pietersen", settings, k=12, domains=[]))


def _fingerprint(mgr: IndexManager) -> str:
    from polder_agent_filesystem.rag.index_manager import _record_texts
    from polder_sdk.keyword_index import fingerprint

    return fingerprint(_record_texts(mgr._metadata))


def test_a_domain_emptied_out_leaves_an_empty_keyword_index(settings, embedder):
    _build(settings, embedder, "finance", _docs())
    _build(settings, embedder, "finance", [])
    assert search_mod.search("Jansen", settings, k=5, domains=[]) == []


def test_removing_a_project_shard_removes_its_keyword_index(projects_settings, bow_embedder):
    search_mod.invalidate_shard_cache()
    paths = ProjectStore(projects_settings.projects).paths(PID)
    paths.files_dir.mkdir(parents=True)
    did = "2d8b5c70-3e4f-4061-8cbd-2e3f4a5b6c01"
    with open_project_db(paths.db_path, create=True) as db:
        paths.file_path(did, "txt").write_text("Invoice for Jansen", encoding="utf-8")
        db.add_document(did, "txt", 18, "0" * 64)
    ingest_project(projects_settings, PID, embedder=bow_embedder)
    keyword = _keyword_path(_project_config(projects_settings, paths), SHARD_DOMAIN)
    assert keyword.is_file()
    with open_project_db(paths.db_path, create=False) as db:
        db.delete_document(did)
    ingest_project(projects_settings, PID, embedder=bow_embedder)
    assert not keyword.exists()
    search_mod.invalidate_shard_cache()


# --- upgrade: a shard from before #296 --------------------------------------------------------


def test_a_shard_without_keyword_index_still_searches_and_is_backfilled(settings, embedder, caplog):
    _build(settings, embedder, "finance", _docs())
    path = _keyword_path(settings.embeddings, "finance")
    path.unlink()  # as an install from before hybrid search left it

    with caplog.at_level(logging.INFO, logger="filesystem.rag.index"):
        hits = search_mod.search("invoices for Jansen", settings, k=5, domains=[])
    assert _target_found(hits)
    assert "building the keyword index in memory" in caplog.text
    assert not path.exists()  # the search process never writes it

    mgr = IndexManager(settings.embeddings, domain="finance")
    with caplog.at_level(logging.INFO, logger="filesystem.rebuild_index"):
        rebuild_index._backfill_keyword_index(mgr, "finance")
    assert path.is_file()
    assert "keyword index written" in caplog.text
    assert mgr.ensure_keyword_index() == (False, "keyword index is current")


def test_a_stale_keyword_index_is_never_trusted(settings, embedder):
    """A crash between the swaps leaves a keyword index of other records: it is rebuilt."""
    _build(settings, embedder, "finance", _docs())
    path = _keyword_path(settings.embeddings, "finance")
    # Same number of rows, other text: row numbers would point at the wrong chunks.
    KeywordIndex.build([f"Jansen stale row {i}" for i in range(12)]).write(path)
    search_mod.invalidate_shard_cache()
    hits = search_mod.search("invoices for Jansen", settings, k=5, domains=[])
    assert _target_found(hits)
    best_keyword = max((h for h in hits if "bm25_score" in h), key=lambda h: h["bm25_score"])
    assert "Jansen" in best_keyword["chunk"]


# --- configuration ---------------------------------------------------------------------------


def test_hybrid_defaults():
    hybrid = Settings().search.hybrid
    assert hybrid.enabled is True
    assert (hybrid.dense_top_k, hybrid.bm25_top_k, hybrid.rrf_k) == (20, 20, 60)


def test_hybrid_section_is_read(tmp_path):
    config = tmp_path / "config.yaml"
    config.write_text(
        "search:\n  hybrid:\n    enabled: false\n    bm25_top_k: 50\n    rrf_k: 10\n",
        encoding="utf-8",
    )
    hybrid = load_config(config).search.hybrid
    assert hybrid.enabled is False
    assert (hybrid.dense_top_k, hybrid.bm25_top_k, hybrid.rrf_k) == (20, 50, 10)


@pytest.mark.parametrize(
    "body",
    [
        "bm25_top_k: 0",
        "dense_top_k: -1",
        "rrf_k: -1",
        "max_query_terms: 0",
        "bm25_top_k: 'many'",
        "enabled: 'yes'",
    ],
)
def test_hybrid_section_is_validated(tmp_path, body):
    config = tmp_path / "config.yaml"
    config.write_text(f"search:\n  hybrid:\n    {body}\n", encoding="utf-8")
    with pytest.raises(ValueError, match=r"search\.hybrid"):
        load_config(config)


def test_the_example_configuration_sets_the_defaults():
    from polder_agent_filesystem.config import agent_dir

    hybrid = load_config(agent_dir() / "config.example.yaml").search.hybrid
    assert hybrid == Settings().search.hybrid
