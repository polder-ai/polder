"""Tests for polder_sdk.shard_index and polder_sdk.hybrid_search with a minimal agent.

The filesystem agent's own tests cover the behavior in depth; these cover what the other agents
rely on: a subclass that supplies only the required parts, a shard written before the code moved
here, and ``holds_documents``.
"""

from __future__ import annotations

import base64
import gc
import hashlib
import logging
import subprocess
import sys
import weakref
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from polder_sdk.hybrid_search import HybridSearchConfig, hybrid_hits, validate_hybrid_config
from polder_sdk.shard_index import ShardIndex, keyword_path, shard_paths

DIM = 4


@pytest.fixture(autouse=True)
def _needs_faiss(request: pytest.FixtureRequest) -> None:
    if "without_faiss" not in request.node.name:
        pytest.importorskip("faiss")


@dataclass
class _Config:
    index_dir: str
    model: str = "example/model"
    batch_size: int = 2
    index_prefix: str = "docs"


class _Embedder:
    """A word lands on a dimension by its hash; the shard below was written with it."""

    dimension = DIM

    def __init__(self) -> None:
        self.embedded: list[str] = []

    def embed(self, texts: list[str], show_progress_bar: bool | None = None) -> Any:
        self.embedded += texts
        out = np.zeros((len(texts), DIM), dtype="float32")
        for row, text in enumerate(texts):
            for word in text.lower().split():
                out[row, hashlib.sha256(word.encode()).digest()[0] % DIM] += 1
            out[row] /= np.linalg.norm(out[row])
        return out


class _Index(ShardIndex):
    """The least an agent supplies."""

    unit_label = "space_key"
    logger = logging.getLogger("example.rag.index")

    def _create_embedder(self) -> Any:
        return _Embedder()

    @staticmethod
    def doc_key_for_record(record: dict[str, Any]) -> str | None:
        abspath = record.get("abspath")
        return f"file:{abspath}" if abspath else None

    def _build_chunks(
        self, documents: list[dict[str, Any]]
    ) -> tuple[list[str], list[dict[str, Any]], list[str | None]]:
        records = [
            {"abspath": doc["path"], "chunk_index": i, "chunk": text}
            for doc in documents
            for i, text in enumerate(doc["text"].split("\n\n"))
        ]
        keys = [self.doc_key_fn(record) for record in records]
        return [r["chunk"] for r in records], records, keys


@pytest.fixture
def config(tmp_path: Path) -> _Config:
    return _Config(index_dir=str(tmp_path / "index"))


def _doc(path: str, text: str) -> dict[str, Any]:
    return {"path": path, "text": text}


# --- a shard from before the move ---

# Written by the filesystem agent's IndexManager at e2ee0f4, before this module existed.
_OLD_INDEX = (
    "SXhGSQQAAAADAAAAAAAAAAAAEAAAAAAAAAAQAAAAAAABAAAAAAwAAAAAAAAAQ1t4PgAAAABDW3g/AAAAAPMENT8AAAAA"
    "8wQ1PwAAAADwW3E+AAAAAPBbcT/wW3E+"
)
_OLD_RECORDS = (
    '{"format_version": 3, "embedding_model": "example/model", "vectors_sha256": '
    '"f9a3a0842fab111669704eaf3f07f3b9da3ea99db15ca9c3b28fb4f30b057c25", "records": ['
    '{"abspath": "/srv/share/invoice.txt", "title": "Invoice", "chunk_index": 1, '
    '"chunk": "### Invoice\\n\\nPaid in March", "doc_key": "file:/srv/share/invoice.txt"}, '
    '{"abspath": "/srv/share/report.txt", "title": "Report", "chunk_index": 0, '
    '"chunk": "### Report\\n\\nQuarterly report", "doc_key": "file:/srv/share/report.txt"}, '
    '{"abspath": "/srv/share/invoice.txt", "title": "Invoice", "chunk_index": 0, '
    '"chunk": "### Invoice\\n\\nInvoice 2024-0042 for example.com", '
    '"doc_key": "file:/srv/share/invoice.txt"}]}'
)


def test_a_shard_from_before_the_move_loads_and_is_saved_as_it_was(config: _Config) -> None:
    index_path, meta_path = shard_paths(config, "finance")
    index_path.parent.mkdir(parents=True)
    index_path.write_bytes(base64.b64decode(_OLD_INDEX))
    meta_path.write_bytes(_OLD_RECORDS.encode())

    shard = _Index(config, "finance")
    assert shard.append_refusal() is None
    assert shard.total_vectors == 3
    query = _Embedder().embed(["### Report\n\nQuarterly report"])
    [(row, score)] = shard.dense_rows(query, 1)
    assert shard.doc_key_of(row) == "file:/srv/share/report.txt"
    assert score == pytest.approx(1.0)
    assert shard.neighbor_row(2, 1) == 0  # chunk 0 of the invoice is row 2, chunk 1 is row 0

    shard.save()
    assert index_path.read_bytes() == base64.b64decode(_OLD_INDEX)
    assert meta_path.read_text(encoding="utf-8") == _OLD_RECORDS
    assert keyword_path(config, "finance").exists()


# --- what a subclass gets ---


def test_a_minimal_subclass_saves_reloads_and_reuses_vectors(config: _Config) -> None:
    first = _Index(config, "HR")
    first.add_documents_incremental([_doc("a", "one two\n\nthree"), _doc("b", "four")])
    first.save()

    second = _Index(config, "HR")
    second.rebuild_from([_doc("a", "one two\n\nthree"), _doc("b", "five")])
    assert second.embedder.embedded == ["five"]
    assert (second.last_rebuild_stats.reused, second.last_rebuild_stats.embedded) == (2, 1)


def test_an_empty_key_is_refused_in_the_agents_words(config: _Config) -> None:
    with pytest.raises(ValueError, match="_Index requires a non-empty space_key"):
        _Index(config, "")


def test_log_lines_go_to_the_agents_logger(
    config: _Config, caplog: pytest.LogCaptureFixture
) -> None:
    # An agent writes only its own loggers to its log file.
    with caplog.at_level(logging.INFO):
        shard = _Index(config, "HR")
        shard.add_documents([_doc("a", "one")])
        shard.save()
    lines = [r for r in caplog.records if "[HR]" in r.getMessage()]
    assert lines
    assert {r.name for r in lines} == {"example.rag.index"}


def test_the_progress_bar_counts_only_embedded_chunks(config: _Config) -> None:
    counted: list[int] = []

    class Bar:
        def __enter__(self) -> Bar:
            return self

        def __exit__(self, *exc: object) -> None:
            counted.append(-1)

        def update(self, n: int, /) -> None:
            counted.append(n)

    class WithBar(_Index):
        def _progress_bar(self, total: int) -> Any:
            counted.append(total)
            return Bar()

    WithBar(config, "HR").add_documents([_doc("a", "one\n\ntwo\n\nthree")])
    assert counted == [3, 2, 1, -1]  # the total, two batches, closed


def test_a_dropped_shard_is_freed_without_a_garbage_collection(config: _Config) -> None:
    # The shard caches drop shards of hundreds of megabytes; a reference cycle would keep them.
    shard = _Index(config, "HR")
    shard.add_documents([_doc("a", "one")])
    alive = weakref.ref(shard)
    gc.disable()
    try:
        del shard
        assert alive() is None
    finally:
        gc.enable()


# --- holds_documents ---


def test_holds_documents_finds_a_document_on_disk_and_in_memory(config: _Config) -> None:
    writer = _Index(config, "HR")
    writer.add_documents([_doc("a", "one"), _doc("b", "two")])
    assert writer.holds_documents(["file:b"])
    writer.save()

    shard = _Index(config, "HR")
    assert shard.holds_documents(iter(["file:new", "file:a"]))
    assert not shard.holds_documents(["file:new"])
    assert not shard.holds_documents([])
    shard.rebuild_from([_doc("b", "two")])
    assert not shard.holds_documents(["file:a"])


def test_holds_documents_uses_the_shards_own_key_function(config: _Config) -> None:
    shard = _Index(config, "HR", doc_key_fn=lambda record: f"doc:{record['abspath']}")
    shard.add_documents([_doc("a", "one")])
    assert shard.holds_documents(["doc:a"])
    assert not shard.holds_documents(["file:a"])


def test_holds_documents_loads_no_model_for_a_new_shard(
    config: _Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_model(self: _Index) -> Any:
        raise AssertionError("the model was loaded")

    monkeypatch.setattr(_Index, "_create_embedder", no_model)
    assert not _Index(config, "HR").holds_documents(["file:a"])


# --- hybrid search over any agent's shards ---


def test_hybrid_hits_fuses_the_shards_of_a_minimal_agent(config: _Config) -> None:
    shards = []
    for key, text in (("HR", "leave policy"), ("IT", "ticket 2024-0042 closed\n\nother text")):
        shard = _Index(config, key)
        shard.add_documents([_doc(key.lower(), text)])
        shard.save()
        shards.append(shard)

    query = "what about 2024-0042?"
    hits = hybrid_hits(shards, query, _Embedder().embed([query]), 2, HybridSearchConfig())
    assert hits[0]["abspath"] == "it"
    assert hits[0]["pinned"] == "exact_code"
    assert len(hits) == 2

    only_hr = hybrid_hits(
        shards,
        query,
        _Embedder().embed([query]),
        2,
        HybridSearchConfig(),
        accept=lambda shard, row: shard.shard_key == "HR",
    )
    assert [hit["abspath"] for hit in only_hr] == ["hr"]


@pytest.mark.parametrize("failing", ["keyword_rows", "phrase_rows"])
def test_a_failing_keyword_side_warns_in_the_agents_log(
    config: _Config,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failing: str,
) -> None:
    def broken(*args: object, **kwargs: object) -> Any:
        raise MemoryError

    shard = _Index(config, "IT")
    shard.add_documents([_doc("a", "ticket 2024-0042")])
    monkeypatch.setattr(_Index, failing, broken)
    query = "ticket 2024-0042"
    hits = hybrid_hits([shard], query, _Embedder().embed([query]), 1, HybridSearchConfig())
    assert [hit["abspath"] for hit in hits] == ["a"]
    [warning] = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert warning.name == "example.rag.index"
    assert "2024-0042" not in caplog.text


@pytest.mark.parametrize(
    ("setting", "value"),
    [
        ("enabled", "yes"),
        ("keep_first_dense", 1),
        ("dense_top_k", 0),
        ("max_query_terms", True),
        ("rrf_k", -1),
        ("exact_code_places", 1.5),
    ],
)
def test_a_wrong_hybrid_setting_is_named(setting: str, value: object) -> None:
    cfg = HybridSearchConfig()
    assert validate_hybrid_config(cfg) is cfg
    setattr(cfg, setting, value)
    with pytest.raises(ValueError, match=rf"search\.hybrid\.{setting} must be"):
        validate_hybrid_config(cfg)


def test_the_modules_import_without_faiss() -> None:
    code = (
        "import sys; sys.modules['faiss'] = None\n"
        "import polder_sdk.shard_index, polder_sdk.hybrid_search, polder_sdk.diagram_chunks"
    )
    subprocess.run([sys.executable, "-c", code], check=True, timeout=60)
