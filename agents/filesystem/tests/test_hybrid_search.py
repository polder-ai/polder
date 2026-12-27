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
import sqlite3
import threading
import time

import numpy as np
import pytest

from polder_agent_filesystem.cli import rebuild_index
from polder_agent_filesystem.config import EmbeddingsConfig, Settings, load_config
from polder_agent_filesystem.projects.ingest import ingest_project
from polder_agent_filesystem.projects.search import search_project
from polder_agent_filesystem.projects.store import SHARD_DOMAIN, ProjectStore, open_project_db
from polder_agent_filesystem.rag import index_manager as index_manager_mod
from polder_agent_filesystem.rag import search as search_mod
from polder_agent_filesystem.rag.index_manager import IndexManager, _keyword_path
from polder_sdk import shard_index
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


def _shard(settings: Settings, domain: str) -> IndexManager:
    """The shard the search uses (from the search's cache)."""
    mgr = search_mod._get_shard(settings.embeddings, domain)
    assert mgr is not None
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
    from polder_sdk.keyword_index import fingerprint
    from polder_sdk.shard_index import _record_texts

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
        search_mod.search("invoices for Jansen", settings, k=5, domains=[])
        assert _shard(settings, "finance").wait_for_keyword_index(timeout=10)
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
    search_mod.search("invoices for Jansen", settings, k=5, domains=[])
    assert _shard(settings, "finance").wait_for_keyword_index(timeout=10)
    hits = search_mod.search("invoices for Jansen", settings, k=5, domains=[])
    assert _target_found(hits)
    best_keyword = max((h for h in hits if "bm25_score" in h), key=lambda h: h["bm25_score"])
    assert "Jansen" in best_keyword["chunk"]


# --- robustness: a keyword problem never fails the dense search -----------------------------


def test_a_keyword_hit_without_a_vector_is_skipped(settings, embedder):
    """A desynced shard, more records than vectors: a keyword match past them is ignored."""
    mgr = _build(settings, embedder, "finance", _docs())
    ntotal = mgr.total_vectors
    mgr._metadata.append({**mgr.record(0), "chunk": "Orphan record for Pietersen"})
    mgr._set_keyword_index(KeywordIndex.build(shard_index._record_texts(mgr._metadata)))

    assert mgr.keyword_rows("Pietersen", 5) == []
    q_emb = embedder.embed(["invoices for Pietersen"])
    assert mgr.similarity(q_emb, ntotal) == 0.0
    hits = search_mod.hybrid_hits(
        [mgr], "invoices for Pietersen", q_emb, 5, Settings().search.hybrid
    )
    assert len(hits) == 5


def test_without_fts5_nothing_is_written_and_search_is_dense(settings, embedder, monkeypatch):
    monkeypatch.setattr(shard_index, "_has_fts5", lambda _logger: False)
    path = _keyword_path(settings.embeddings, "finance")
    path.parent.mkdir(parents=True)
    path.write_bytes(b"left from before")
    _build(settings, embedder, "finance", _docs())
    assert not path.exists()
    hits = search_mod.search("invoices for Jansen", settings, k=5, domains=[])
    assert len(hits) == 5
    assert all("bm25_score" not in h for h in hits)
    mgr = IndexManager(settings.embeddings, domain="finance")
    assert mgr.ensure_keyword_index() == (False, "SQLite has no FTS5")


def test_hybrid_off_writes_no_keyword_index(settings, embedder):
    _build(settings, embedder, "finance", _docs())
    path = _keyword_path(settings.embeddings, "finance")
    assert path.is_file()
    mgr = IndexManager(settings.embeddings, domain="finance", hybrid=False)
    mgr.embedder = embedder
    mgr.rebuild_from(_docs())
    mgr.save()
    assert not path.exists()  # off: the files on disk are as before #296
    assert mgr.ensure_keyword_index() == (False, "hybrid search is off")


def test_saving_a_shard_logs_that_the_keyword_index_was_written(settings, embedder, caplog):
    with caplog.at_level(logging.INFO, logger="filesystem.rag.index"):
        _build(settings, embedder, "finance", _docs())
    assert "Saved shard" in caplog.text
    assert "keyword index written" in caplog.text


def test_saving_a_shard_with_hybrid_off_does_not_log_a_keyword_index(settings, embedder, caplog):
    mgr = IndexManager(settings.embeddings, domain="finance", hybrid=False)
    mgr.embedder = embedder
    mgr.rebuild_from(_docs())
    with caplog.at_level(logging.INFO, logger="filesystem.rag.index"):
        mgr.save()
    assert "Saved shard" in caplog.text
    assert "keyword index written" not in caplog.text


def test_the_rebuild_follows_the_hybrid_setting(settings, monkeypatch):
    built: list[bool] = []

    class Recorder:
        def __init__(self, *args, hybrid=True, **kwargs):
            built.append(hybrid)
            raise RuntimeError("stop here")

    monkeypatch.setattr(index_manager_mod, "IndexManager", Recorder)
    settings.search.hybrid.enabled = False

    class Db:
        def domain_needs_full_rebuild(self, *args):
            return True

        def get_files_with_text_for_domain(self, domain):
            return []

    with pytest.raises(RuntimeError, match="stop here"):
        rebuild_index._process_domain(Db(), "finance", settings, force=True)
    assert built == [False]


def test_a_failing_build_on_save_saves_the_shard_without_keywords(settings, embedder, monkeypatch):
    def broken(texts):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(KeywordIndex, "build", staticmethod(broken))
    mgr = _build(settings, embedder, "finance", _docs())
    assert mgr.index_path.is_file()
    assert not _keyword_path(settings.embeddings, "finance").exists()


def test_a_failing_keyword_search_falls_back_to_dense_for_that_shard(
    settings, embedder, monkeypatch, caplog
):
    _build(settings, embedder, "finance", _docs())

    def broken(self, *args, **kwargs):
        raise sqlite3.OperationalError("database disk image is malformed")

    monkeypatch.setattr(IndexManager, "keyword_rows", broken)
    question = "invoices for Jansen"
    with caplog.at_level(logging.DEBUG):
        hits = search_mod.search(question, settings, k=5, domains=[])
    assert len(hits) == 5
    assert all("bm25_score" not in h for h in hits)
    assert "dense results only for this shard" in caplog.text
    assert "Jansen" not in caplog.text


def test_a_replaced_keyword_index_is_closed(settings, embedder):
    mgr = _build(settings, embedder, "finance", _docs())
    first = mgr._keyword_index
    assert first is not None
    mgr.save()
    with pytest.raises(sqlite3.ProgrammingError):
        first.search("Jansen", 1)


# --- the first search never waits for a keyword build ---------------------------------------


def test_the_first_search_does_not_wait_for_the_keyword_build(settings, embedder, monkeypatch):
    _build(settings, embedder, "finance", _docs())
    _keyword_path(settings.embeddings, "finance").unlink()  # a shard from before #296
    search_mod.invalidate_shard_cache()

    release = threading.Event()
    calls: list[int] = []
    real_build = KeywordIndex.build

    def slow_build(texts):
        calls.append(len(texts))
        assert release.wait(10)
        return real_build(texts)

    monkeypatch.setattr(KeywordIndex, "build", staticmethod(slow_build))
    question = "invoices for Jansen"
    started = time.monotonic()
    first = search_mod.search(question, settings, k=5, domains=[])
    second = search_mod.search(question, settings, k=5, domains=[])
    assert time.monotonic() - started < 5
    assert len(first) == 5
    assert len(second) == 5
    assert all("bm25_score" not in h for h in first + second)  # dense only for now
    assert not _target_found(first)
    assert calls == [12]  # one build per shard, however many searches arrive

    release.set()
    assert _shard(settings, "finance").wait_for_keyword_index(timeout=10)
    assert _target_found(search_mod.search(question, settings, k=5, domains=[]))
    assert calls == [12]


def test_a_failed_background_build_leaves_the_shard_dense_only(settings, embedder, monkeypatch):
    _build(settings, embedder, "finance", _docs())
    _keyword_path(settings.embeddings, "finance").unlink()
    search_mod.invalidate_shard_cache()
    calls: list[int] = []

    def no_memory(texts):
        calls.append(len(texts))
        raise MemoryError

    monkeypatch.setattr(KeywordIndex, "build", staticmethod(no_memory))
    search_mod.search("invoices for Jansen", settings, k=5, domains=[])
    assert not _shard(settings, "finance").wait_for_keyword_index(timeout=10)
    hits = search_mod.search("invoices for Jansen", settings, k=5, domains=[])
    assert len(hits) == 5
    assert calls == [12]  # not retried on every search


# --- exact codes and the best dense hit keep a place (#513) ------------------------------------

SEMANTIC = "Settlement is expected inside thirty days"
CODE = "Reference INV-2024-0042 archived"
COMMON_WORDS = "which payment terms apply to this invoice"
CODE_QUESTION = f"{COMMON_WORDS} INV-2024-0042"


class ChosenEmbedder:
    """Every text has the similarity to the question that the test gave it."""

    dimension = 2

    def __init__(self) -> None:
        self.similarity: dict[str, float] = {}

    def embed(self, texts, show_progress_bar=None):
        # A chunk is its document's text under a title; anything else is the question.
        found = [
            next((s for known, s in self.similarity.items() if text.endswith(known)), 1.0)
            for text in texts
        ]
        return np.array([[s, (1 - s * s) ** 0.5] for s in found], dtype="float32")


@pytest.fixture
def chosen(monkeypatch):
    fake = ChosenEmbedder()
    monkeypatch.setattr(search_mod, "get_query_embedder", lambda config: fake)
    search_mod.invalidate_shard_cache()
    yield fake
    search_mod.invalidate_shard_cache()


def _doc(chosen: ChosenEmbedder, name: str, text: str, similarity: float) -> dict:
    chosen.similarity[text] = similarity
    return {
        "title": f"{name}.txt",
        "text": text,
        "metadata": {"relpath": f"{name}.txt", "abspath": f"/srv/share/{name}.txt", "mtime": 0},
    }


def _common(chosen: ChosenEmbedder, words: str = COMMON_WORDS) -> list[dict]:
    """25 chunks in both lists: with fewer than 20, dense search alone would reach the code."""
    return [_doc(chosen, f"common{i:02d}", f"{words} part{i}", 0.9 - i / 1000) for i in range(25)]


def _semantic(chosen: ChosenEmbedder) -> dict:
    return _doc(chosen, "semantic", SEMANTIC, 0.99)


def _names(hits: list[dict]) -> list[str]:
    return [h["relpath"].removesuffix(".txt") for h in hits]


def _old_ranking(settings: Settings) -> None:
    settings.search.hybrid.exact_code_places = 0
    settings.search.hybrid.keep_first_dense = False


def _phrase_calls(monkeypatch) -> list[str]:
    calls: list[str] = []
    real = IndexManager.phrase_rows

    def spy(self, phrase, *args, **kwargs):
        calls.append(phrase)
        return real(self, phrase, *args, **kwargs)

    monkeypatch.setattr(IndexManager, "phrase_rows", spy)
    return calls


def test_the_code_and_the_best_dense_hit_both_reach_the_answer(settings, chosen):
    docs = [_semantic(chosen), *_common(chosen), _doc(chosen, "code", CODE, 0.2)]
    _build(settings, chosen, "finance", docs)

    hits = search_mod.search(CODE_QUESTION, settings, k=10, domains=[])
    assert len(hits) == 10
    assert _names(hits)[0] == "code"
    assert "semantic" in _names(hits)
    assert {h["relpath"]: h["pinned"] for h in hits if "pinned" in h} == {
        "code.txt": "exact_code",
        "semantic.txt": "first_dense",
    }
    assert hits[0]["score"] == pytest.approx(0.2, abs=1e-5)  # still the dense similarity

    _old_ranking(settings)
    old = search_mod.search(CODE_QUESTION, settings, k=10, domains=[])
    assert not {"code", "semantic"} & set(_names(old))
    assert all("pinned" not in h for h in old)


def test_a_code_at_the_end_of_a_long_question_is_searched(settings, chosen):
    words = " ".join(f"word{i:02d}" for i in range(40))
    docs = [*_common(chosen, words), _doc(chosen, "code", CODE, 0.2)]
    _build(settings, chosen, "finance", docs)
    hits = search_mod.search(f"{words} INV-2024-0042", settings, k=10, domains=[])
    assert _names(hits)[0] == "code"
    assert hits[0]["rrf_score"] == 0.0  # in neither list


def test_a_code_in_a_small_domain_is_found_next_to_a_large_one(settings, chosen):
    _build(settings, chosen, "finance", _common(chosen))
    small = [_doc(chosen, "code", CODE, 0.2), _doc(chosen, "other", "Canteen menu", 0.1)]
    _build(settings, chosen, "hr", small)
    hits = search_mod.search(CODE_QUESTION, settings, k=10, domains=[])
    assert _names(hits)[0] == "code"
    # A domain that is not searched lends no code.
    assert "code" not in _names(
        search_mod.search(CODE_QUESTION, settings, k=10, domains=["finance"])
    )


def test_two_codes_in_one_question_both_get_a_place(settings, chosen):
    docs = [
        _semantic(chosen),
        *_common(chosen),
        _doc(chosen, "code", CODE, 0.2),
        _doc(chosen, "ticket", "Ticket T-10431 closed", 0.1),
    ]
    _build(settings, chosen, "finance", docs)
    hits = search_mod.search(f"{CODE_QUESTION} T-10431", settings, k=10, domains=[])
    assert set(_names(hits)[:2]) == {"code", "ticket"}
    assert "semantic" in _names(hits)


def test_two_codes_in_one_document_both_get_a_place(settings, chosen):
    """A register that holds each code in another chunk: one place per document and code."""
    register = _doc(chosen, "register", "unused", 0.2)
    rows = [f"{code} " + "filler " * 40 + "end" for code in ("INV-2024-0042", "T-10431")]
    chosen.similarity |= dict.fromkeys(rows, 0.2)
    register["text"] = "\n\n".join(rows)
    _build(settings, chosen, "finance", [_semantic(chosen), *_common(chosen), register])
    hits = search_mod.search(f"{CODE_QUESTION} T-10431", settings, k=10, domains=[])
    exact = [h["chunk"] for h in hits if h.get("pinned") == "exact_code"]
    assert len(exact) == 2
    assert "INV-2024-0042" in "".join(exact)
    assert "T-10431" in "".join(exact)
    assert "semantic" in _names(hits)


def test_codes_take_turns_and_a_document_takes_one_place(settings, chosen):
    """One document with ten chunks and four with one all hold the first code."""
    many = _doc(chosen, "many", "unused", 0.3)
    many["text"] = "\n\n".join(f"INV-2024-0042 section {i} " + "filler " * 40 for i in range(10))
    docs = [
        *_common(chosen),
        many,
        *(_doc(chosen, f"copy{i}", f"Copy {i} of INV-2024-0042", 0.3) for i in range(4)),
        _doc(chosen, "ticket", "Ticket T-10431 closed", 0.1),
    ]
    mgr = _build(settings, chosen, "finance", docs)
    assert len(mgr.phrase_rows("inv 2024 0042", 50)) == 14
    hits = search_mod.search(f"{CODE_QUESTION} T-10431", settings, k=10, domains=[])
    exact = [h for h in hits if h.get("pinned") == "exact_code"]
    assert hits[:3] == exact
    assert len(set(_names(exact))) == 3
    assert "ticket" in _names(exact)

    settings.search.hybrid.exact_code_places = 1
    hits = search_mod.search(CODE_QUESTION, settings, k=10, domains=[])
    assert [h.get("pinned") for h in hits].count("exact_code") == 1


def test_an_ordinary_question_keeps_its_ranking(settings, chosen, monkeypatch):
    calls = _phrase_calls(monkeypatch)
    _build(settings, chosen, "finance", _common(chosen))
    new = search_mod.search(COMMON_WORDS, settings, k=10, domains=[])
    _old_ranking(settings)
    old = search_mod.search(COMMON_WORDS, settings, k=10, domains=[])
    assert [{k: v for k, v in h.items() if k != "pinned"} for h in new] == old
    assert calls == []


def test_a_dropped_best_dense_hit_takes_the_last_place_only(settings, chosen):
    _build(settings, chosen, "finance", [_semantic(chosen), *_common(chosen)])
    new = _names(search_mod.search(COMMON_WORDS, settings, k=10, domains=[]))
    _old_ranking(settings)
    old = _names(search_mod.search(COMMON_WORDS, settings, k=10, domains=[]))
    assert "semantic" not in old
    assert new == [*old[:-1], "semantic"]


def test_one_or_two_places(settings, chosen):
    docs = [_semantic(chosen), *_common(chosen), _doc(chosen, "code", CODE, 0.2)]
    _build(settings, chosen, "finance", docs)

    def names(question: str, k: int) -> list[str]:
        return _names(search_mod.search(question, settings, k=k, domains=[]))

    assert names(CODE_QUESTION, 1) == ["code"]
    assert names(CODE_QUESTION, 2) == ["code", "semantic"]
    assert names(COMMON_WORDS, 1)[0].startswith("common")


def test_a_best_dense_hit_with_the_code_leaves_the_places_to_other_codes(settings, chosen):
    docs = [
        *_common(chosen),
        _doc(chosen, "code", CODE, 0.99),
        _doc(chosen, "ticket", "Ticket T-10431 closed", 0.1),
    ]
    _build(settings, chosen, "finance", docs)
    hits = search_mod.search(f"{CODE_QUESTION} T-10431", settings, k=2, domains=[])
    assert set(_names(hits)) == {"code", "ticket"}


def test_a_filtered_chunk_with_the_code_is_not_returned(settings, chosen):
    docs = [*_common(chosen), _doc(chosen, "code", CODE, 0.2)]
    mgr = _build(settings, chosen, "finance", docs)
    hits = search_mod.hybrid_hits(
        [mgr],
        CODE_QUESTION,
        chosen.embed([CODE_QUESTION]),
        10,
        settings.search.hybrid,
        accept=lambda shard, row: shard.record_value(row, "relpath") != "code.txt",
    )
    assert len(hits) == 10
    assert "code" not in _names(hits)


def test_a_failing_code_search_keeps_the_other_hits(settings, chosen, monkeypatch, caplog):
    docs = [_semantic(chosen), *_common(chosen), _doc(chosen, "code", CODE, 0.2)]
    _build(settings, chosen, "finance", docs)

    def broken(self, *args, **kwargs):
        raise sqlite3.DatabaseError("database disk image is malformed near 0042")

    monkeypatch.setattr(IndexManager, "phrase_rows", broken)
    with caplog.at_level(logging.DEBUG):
        hits = search_mod.search(CODE_QUESTION, settings, k=10, domains=[])
    assert len(hits) == 10
    assert "semantic" in _names(hits)
    assert "exact code search failed" in caplog.text
    assert "0042" not in caplog.text


# --- configuration ---------------------------------------------------------------------------


def test_hybrid_defaults():
    hybrid = Settings().search.hybrid
    assert hybrid.enabled is True
    assert (hybrid.dense_top_k, hybrid.bm25_top_k, hybrid.rrf_k) == (20, 20, 60)
    assert hybrid.max_query_terms == 32
    assert hybrid.exact_code_places == 3
    assert (hybrid.exact_code_min_digits, hybrid.exact_number_min_digits) == (3, 6)
    assert hybrid.keep_first_dense is True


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
        "exact_code_places: -1",
        "exact_code_places: true",
        "exact_code_min_digits: 0",
        "exact_number_min_digits: 0",
        "keep_first_dense: 1",
    ],
)
def test_hybrid_section_is_validated(tmp_path, body):
    config = tmp_path / "config.yaml"
    config.write_text(f"search:\n  hybrid:\n    {body}\n", encoding="utf-8")
    with pytest.raises(ValueError, match=r"search\.hybrid"):
        load_config(config)


def test_the_guaranteed_places_can_be_switched_off(tmp_path):
    config = tmp_path / "config.yaml"
    config.write_text(
        "search:\n  hybrid:\n    exact_code_places: 0\n    keep_first_dense: false\n",
        encoding="utf-8",
    )
    hybrid = load_config(config).search.hybrid
    assert (hybrid.exact_code_places, hybrid.keep_first_dense) == (0, False)


def test_the_example_configuration_sets_the_defaults():
    from polder_agent_filesystem.config import agent_dir

    hybrid = load_config(agent_dir() / "config.example.yaml").search.hybrid
    assert hybrid == Settings().search.hybrid
