"""Unit tests for reconstruct-based shard reuse, using a fake flat index."""

from __future__ import annotations

from typing import Any

import numpy as np
import pytest
from numpy.typing import NDArray

from polder_sdk.metadata import SHARD_METADATA_FORMAT_VERSION
from polder_sdk.shard_reuse import (
    DOC_KEY_FIELD,
    RebuildStats,
    VectorReusePool,
    assemble_shard,
    build_reuse_pool,
    document_key,
    plan_reuse,
    stamp_doc_keys,
)

DIM = 3


class FakeIndex:
    """Minimal stand-in for a FAISS ``IndexFlat``."""

    def __init__(self, vectors: NDArray[np.float32]) -> None:
        self._vectors = vectors
        self.ntotal = len(vectors)
        self.d = vectors.shape[1] if vectors.ndim == 2 else 0

    def reconstruct(self, key: int, /) -> NDArray[np.float32]:
        return np.asarray(self._vectors[key], dtype=np.float32).copy()


def _doc_key(record: dict[str, Any]) -> str | None:
    source = record.get("source")
    return str(source) if source else None


def _records() -> list[dict[str, Any]]:
    return [
        {"source": "a.md", "chunk": "alpha"},
        {"source": "a.md", "chunk": "beta"},
        {"source": "b.md", "chunk": "gamma"},
    ]


def _vectors(n: int = 3) -> NDArray[np.float32]:
    return np.arange(n * DIM, dtype=np.float32).reshape(n, DIM)


def _pool() -> VectorReusePool:
    pool, reason = build_reuse_pool(
        index=FakeIndex(_vectors()), records=_records(), doc_key_fn=_doc_key, dimension=DIM
    )
    assert reason is None
    assert pool is not None
    return pool


class TestDocumentKeys:
    def test_fresh_derivation_wins_over_persisted_key(self) -> None:
        assert document_key({"source": "new.md", DOC_KEY_FIELD: "old.md"}, _doc_key) == "new.md"

    def test_persisted_key_is_the_fallback(self) -> None:
        assert document_key({DOC_KEY_FIELD: "old.md"}, _doc_key) == "old.md"
        assert document_key({DOC_KEY_FIELD: ""}, _doc_key) is None

    def test_stamp_doc_keys_copies_changed_records_only(self) -> None:
        stamped_already = {"source": "c.md", DOC_KEY_FIELD: "c.md"}
        records = [{"source": "a.md"}, {"chunk": "orphan"}, stamped_already]
        out, attributed = stamp_doc_keys(records, _doc_key)

        assert attributed == 2
        assert out[0] == {"source": "a.md", DOC_KEY_FIELD: "a.md"}
        assert records[0] == {"source": "a.md"}
        assert out[1] is records[1]
        assert out[2] is stamped_already


class TestBuildReusePool:
    def test_builds_pool_for_attributable_records(self) -> None:
        records = [*_records(), {"chunk": "orphan"}, {"source": "c.md", "chunk": ""}]
        pool, reason = build_reuse_pool(
            index=FakeIndex(_vectors(5)), records=records, doc_key_fn=_doc_key, dimension=DIM
        )
        assert reason is None
        assert pool is not None
        assert len(pool) == 3
        assert pool.unattributed_records == 2
        assert pool.lookup("a.md", "beta") == 1
        assert pool.lookup("a.md", "gamma") is None
        assert pool.lookup(None, "alpha") is None

    def test_duplicate_key_and_text_keeps_first_row(self) -> None:
        records = [{"source": "a.md", "chunk": "same"}, {"source": "a.md", "chunk": "same"}]
        pool, _ = build_reuse_pool(
            index=FakeIndex(_vectors(2)), records=records, doc_key_fn=_doc_key, dimension=DIM
        )
        assert pool is not None
        assert pool.lookup("a.md", "same") == 0

    def test_reconstruct_into_copies_the_stored_vector(self) -> None:
        out = np.zeros(DIM, dtype=np.float32)
        _pool().reconstruct_into(2, out)
        np.testing.assert_array_equal(out, _vectors()[2])

    @pytest.mark.parametrize(
        ("index", "records", "dimension", "fragment"),
        [
            (None, _records(), DIM, "no previous shard"),
            (FakeIndex(np.empty((0, DIM), dtype=np.float32)), [], DIM, "empty"),
            (FakeIndex(_vectors()), _records(), DIM + 1, "dimension mismatch"),
            (FakeIndex(_vectors()), _records()[:2], DIM, "out of sync"),
            (FakeIndex(_vectors()), [{"chunk": "x"}] * 3, DIM, "none of the 3"),
        ],
    )
    def test_refuses_unsafe_reuse(
        self, index: FakeIndex | None, records: list[dict[str, Any]], dimension: int, fragment: str
    ) -> None:
        pool, reason = build_reuse_pool(
            index=index, records=records, doc_key_fn=_doc_key, dimension=dimension
        )
        assert pool is None
        assert reason is not None
        assert fragment in reason

    @pytest.mark.parametrize(
        ("shard_model", "reused"), [("model-a", True), (None, True), ("model-b", False)]
    )
    def test_reuses_only_vectors_of_the_configured_model(
        self, shard_model: str | None, reused: bool
    ) -> None:
        """A shard that names no model was written before the name was recorded: trusted."""
        pool, reason = build_reuse_pool(
            index=FakeIndex(_vectors()),
            records=_records(),
            doc_key_fn=_doc_key,
            dimension=DIM,
            shard_model=shard_model,
            embedding_model="model-a",
        )
        assert (pool is not None) is reused
        if not reused:
            assert reason == "shard was embedded with model-b, the configured model is model-a"

    def test_refuses_newer_sidecar_format(self) -> None:
        pool, reason = build_reuse_pool(
            index=FakeIndex(_vectors()),
            records=_records(),
            doc_key_fn=_doc_key,
            dimension=DIM,
            format_version=SHARD_METADATA_FORMAT_VERSION + 1,
        )
        assert pool is None
        assert reason is not None
        assert "unknown sidecar format version" in reason

    def test_older_sidecar_format_is_accepted(self) -> None:
        pool, reason = build_reuse_pool(
            index=FakeIndex(_vectors()),
            records=_records(),
            doc_key_fn=_doc_key,
            dimension=DIM,
            format_version=1,
        )
        assert pool is not None
        assert reason is None

    def test_refuses_index_without_reconstruct(self) -> None:
        class NoReconstruct(FakeIndex):
            def reconstruct(self, key: int, /) -> NDArray[np.float32]:
                raise RuntimeError("not supported")

        pool, reason = build_reuse_pool(
            index=NoReconstruct(_vectors()), records=_records(), doc_key_fn=_doc_key, dimension=DIM
        )
        assert pool is None
        assert reason == "index does not support reconstruct (not supported)"

    def test_refuses_wrong_reconstruct_length(self) -> None:
        class ShortVectors(FakeIndex):
            def reconstruct(self, key: int, /) -> NDArray[np.float32]:
                return super().reconstruct(key)[:-1]

        pool, reason = build_reuse_pool(
            index=ShortVectors(_vectors()), records=_records(), doc_key_fn=_doc_key, dimension=DIM
        )
        assert pool is None
        assert reason == "reconstruct returned a vector of the wrong length"


class TestPlanReuse:
    def test_matches_on_document_key_and_exact_text(self) -> None:
        plan = plan_reuse(
            ["alpha", "beta changed", "gamma", "alpha"],
            ["a.md", "a.md", "b.md", "b.md"],
            _pool(),
        )
        assert plan == [0, -1, 2, -1]

    def test_without_pool_everything_is_embedded(self) -> None:
        assert plan_reuse(["x", "y"], ["a", None], None) == [-1, -1]

    def test_length_mismatch_raises(self) -> None:
        with pytest.raises(ValueError, match="same length"):
            plan_reuse(["x"], [], None)


class TestAssembleShard:
    def _run(
        self,
        chunks: list[str],
        plan: list[int],
        pool: VectorReusePool | None,
        batch_size: int = 2,
    ) -> tuple[RebuildStats, list[NDArray[np.float32]], list[list[dict[str, Any]]], list[int]]:
        added: list[NDArray[np.float32]] = []
        added_metas: list[list[dict[str, Any]]] = []
        progress: list[int] = []

        def embed(texts: list[str]) -> NDArray[np.float64]:
            return np.full((len(texts), DIM), -1.0)

        def add(vectors: NDArray[np.float32], metas: list[dict[str, Any]]) -> None:
            added.append(vectors)
            added_metas.append(metas)

        stats = assemble_shard(
            chunks=chunks,
            metas=[{"chunk": c} for c in chunks],
            plan=plan,
            pool=pool,
            dimension=DIM,
            batch_size=batch_size,
            embed=embed,
            add=add,
            on_embed_progress=progress.append,
        )
        return stats, added, added_metas, progress

    def test_reused_vectors_first_then_embedded_in_batches(self) -> None:
        chunks = ["new1", "alpha", "new2", "gamma", "new3"]
        stats, added, metas, progress = self._run(chunks, [-1, 0, -1, 2, -1], _pool())

        assert (stats.reused, stats.embedded, stats.total) == (2, 3, 5)
        assert stats.as_log_fragment() == "2 reused / 3 newly embedded"
        assert [[m["chunk"] for m in batch] for batch in metas] == [
            ["alpha", "gamma"],
            ["new1", "new2"],
            ["new3"],
        ]
        np.testing.assert_array_equal(added[0], _vectors()[[0, 2]])
        assert all(batch.dtype == np.float32 for batch in added)
        np.testing.assert_array_equal(added[2], np.full((1, DIM), -1.0, dtype=np.float32))
        assert progress == [2, 1]

    def test_unchanged_shard_keeps_row_order(self) -> None:
        stats, added, _, progress = self._run(["alpha", "beta", "gamma"], [0, 1, 2], _pool(), 10)
        assert (stats.reused, stats.embedded) == (3, 0)
        np.testing.assert_array_equal(added[0], _vectors())
        assert progress == []

    def test_empty_input_returns_pool_stats(self) -> None:
        stats, added, _, _ = self._run([], [], _pool())
        assert stats == RebuildStats(unattributed_records=0)
        assert added == []

    def test_length_mismatch_raises(self) -> None:
        with pytest.raises(ValueError, match="same length"):
            self._run(["x"], [], None)

    def test_reuse_without_pool_raises(self) -> None:
        with pytest.raises(ValueError, match="no pool"):
            self._run(["alpha"], [0], None)
