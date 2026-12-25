"""Reconstruct-based FAISS shard rebuilds.

An ``IndexFlat`` stores the vectors themselves, so ``index.reconstruct(i)``
hands them back unchanged. A shard rebuild therefore almost never needs to
embed anything except the chunks of documents that actually changed;
everything else can be read back out of the existing shard.

Reusing a stored vector is not an approximation: for a fixed embedding model,
an embedding is a function of its input text, so the vector read back from the
previous shard is the one a fresh ``model.encode()`` would produce. That is why
this optimization needs **no** embedding-version bump. A shard that names another
model than the configured one is not reused. A shard without a model name (written
before the name was recorded) is trusted, and settings that change vectors without
changing the name (``max_seq_length``, the engine) still need a forced rebuild.

Two safety rails make that guarantee hold:

1. A chunk qualifies for reuse only when its **document key** and its
   **embedded chunk text** are byte-identical to what the sidecar recorded.
   Anything else is embedded from scratch.
2. Any doubt about the previous shard (missing, unreadable, another embedding
   model, a different dimensionality, a record count that does not match the
   index size, an index type without ``reconstruct``, or an unknown sidecar
   format) falls back to a full embed with a logged reason. Never guess.

This module deliberately does not import ``faiss``: it only calls methods on an
index object handed in by the caller. That keeps it clear of the fork-safety
constraints on ML imports and trivially testable with a fake.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

import numpy as np
from numpy.typing import NDArray

from polder_sdk.metadata import SHARD_METADATA_FORMAT_VERSION

logger = logging.getLogger(__name__)

# Maps one persisted chunk record onto the document it came from. Returns None
# when the record cannot be attributed; such a record never enters the reuse
# pool, so its document is simply embedded again.
DocKeyFn = Callable[[dict[str, Any]], str | None]

# The field holding the document key inside a format-2 record.
DOC_KEY_FIELD = "doc_key"
# The field holding the exact text that was embedded for this chunk.
CHUNK_TEXT_FIELD = "chunk"


class ReconstructIndex(Protocol):
    """The part of a FAISS index this module relies on.

    ``d`` (dimensionality) and ``ntotal`` (vector count) are read with
    ``getattr``, so an index without them simply does not qualify for reuse.
    """

    def reconstruct(self, key: int, /) -> NDArray[np.float32]:
        """Return the stored vector for row ``key``."""
        ...


@dataclass
class RebuildStats:
    """How a shard rebuild split between reused and freshly embedded vectors."""

    reused: int = 0
    embedded: int = 0
    # Operator-facing: why the previous shard could not be reused.
    fallback_reason: str | None = None
    # Records in the previous sidecar that could not be attributed to a document.
    unattributed_records: int = 0

    @property
    def total(self) -> int:
        """Number of vectors in the rebuilt shard."""
        return self.reused + self.embedded

    def as_log_fragment(self) -> str:
        """Operator log fragment, such as ``'12 reused / 3 newly embedded'``."""
        return f"{self.reused} reused / {self.embedded} newly embedded"


def document_key(record: dict[str, Any], doc_key_fn: DocKeyFn) -> str | None:
    """Derive a record's document key, preferring a fresh derivation.

    The persisted ``doc_key`` is only consulted when the record's own source
    fields no longer yield one, so a stale key can never mask the truth.
    """
    return doc_key_fn(record) or (record.get(DOC_KEY_FIELD) or None)


def stamp_doc_keys(
    records: Sequence[dict[str, Any]], doc_key_fn: DocKeyFn
) -> tuple[list[dict[str, Any]], int]:
    """Enrich records with their explicit ``doc_key`` (the format-2 migration).

    Embedding-free: only the sidecar is touched, never the FAISS index.

    Args:
        records: Chunk records, in shard order.
        doc_key_fn: Agent-specific attribution function.

    Returns:
        ``(records, attributed)``: a new list in the same order, and how many
        records could be attributed to a document. Unattributable records are
        passed through untouched and will not qualify for reuse.
    """
    out: list[dict[str, Any]] = []
    attributed = 0
    for record in records:
        key = document_key(record, doc_key_fn)
        if key:
            attributed += 1
            if record.get(DOC_KEY_FIELD) != key:
                record = {**record, DOC_KEY_FIELD: key}
        out.append(record)
    return out, attributed


class VectorReusePool:
    """Vectors of a previous shard, addressable by (document key, chunk text).

    Lookups are non-consuming on purpose: two chunks with identical text inside
    the same document must both get that same vector, and handing out the same
    row twice is exactly right because the vector is a function of the text.
    """

    def __init__(
        self,
        index: ReconstructIndex,
        rows_by_key: dict[tuple[str, str], int],
        dimension: int,
        unattributed_records: int = 0,
    ) -> None:
        self._index = index
        self._rows = rows_by_key
        self.dimension = dimension
        self.unattributed_records = unattributed_records

    def __len__(self) -> int:
        return len(self._rows)

    def lookup(self, doc_key: str | None, chunk_text: str) -> int | None:
        """Return the previous shard's row id for this chunk, or None."""
        if not doc_key:
            return None
        return self._rows.get((doc_key, chunk_text))

    def reconstruct_into(self, row: int, out: NDArray[np.float32]) -> None:
        """Copy the stored vector for ``row`` into ``out`` (shape ``(dim,)``)."""
        out[:] = self._index.reconstruct(int(row))


def build_reuse_pool(
    *,
    index: ReconstructIndex | None,
    records: Sequence[dict[str, Any]],
    doc_key_fn: DocKeyFn,
    dimension: int,
    format_version: int = SHARD_METADATA_FORMAT_VERSION,
    shard_model: str | None = None,
    embedding_model: str | None = None,
) -> tuple[VectorReusePool | None, str | None]:
    """Build a reuse pool from the previous shard, or explain why we cannot.

    Returns ``(pool, None)`` when reuse is safe, and ``(None, reason)``
    otherwise. ``reason`` is a short operator-facing phrase; the caller logs it
    and falls back to a full embed.

    ``shard_model`` is the model the sidecar names (None: not recorded) and
    ``embedding_model`` the configured one; two different names mean no reuse.
    """
    if index is None:
        return None, "no previous shard loaded"

    ntotal = int(getattr(index, "ntotal", 0) or 0)
    if ntotal == 0:
        return None, "previous shard is empty"

    if format_version > SHARD_METADATA_FORMAT_VERSION:
        return None, (
            f"unknown sidecar format version {format_version} "
            f"(this build supports up to {SHARD_METADATA_FORMAT_VERSION})"
        )

    if shard_model and embedding_model and shard_model != embedding_model:
        return None, (
            f"shard was embedded with {shard_model}, the configured model is {embedding_model}"
        )

    index_dim = int(getattr(index, "d", 0) or 0)
    if index_dim != dimension:
        return None, f"dimension mismatch: shard has {index_dim}, model produces {dimension}"

    if ntotal != len(records):
        return None, (
            f"shard and metadata out of sync: {ntotal} vectors versus {len(records)} records"
        )

    # Probe once: a non-flat index type (IVF without a direct map, PQ, ...)
    # cannot hand its vectors back and must never be silently half-reused.
    try:
        probe = index.reconstruct(0)
    except Exception as exc:  # any FAISS error means "no reuse"
        return None, f"index does not support reconstruct ({exc})"
    if probe is None or len(probe) != dimension:
        return None, "reconstruct returned a vector of the wrong length"

    rows_by_key: dict[tuple[str, str], int] = {}
    unattributed = 0
    for row, record in enumerate(records):
        if not isinstance(record, dict):
            unattributed += 1
            continue
        key = document_key(record, doc_key_fn)
        chunk = record.get(CHUNK_TEXT_FIELD)
        if not key or not isinstance(chunk, str) or not chunk:
            unattributed += 1
            continue
        # First writer wins: with duplicate (key, text) pairs either row holds
        # the very same vector, so the choice is arbitrary but must be stable.
        rows_by_key.setdefault((key, chunk), row)

    if not rows_by_key:
        return None, (
            f"none of the {len(records)} metadata records could be attributed to a document"
        )

    return VectorReusePool(index, rows_by_key, dimension, unattributed), None


def plan_reuse(
    chunks: Sequence[str],
    doc_keys: Sequence[str | None],
    pool: VectorReusePool | None,
) -> list[int]:
    """Decide per chunk where its vector comes from.

    Returns a list the same length as ``chunks``: the row id in the previous
    shard when the chunk can be reused, or ``-1`` when it must be embedded.
    A chunk is only matched when its document key *and* its exact text are
    what the previous sidecar recorded.
    """
    if len(chunks) != len(doc_keys):
        raise ValueError(
            f"chunks and doc_keys must be the same length ({len(chunks)}, {len(doc_keys)})"
        )
    if pool is None:
        return [-1] * len(chunks)
    plan: list[int] = []
    for text, key in zip(chunks, doc_keys, strict=True):
        row = pool.lookup(key, text)
        plan.append(-1 if row is None else row)
    return plan


def assemble_shard(
    *,
    chunks: Sequence[str],
    metas: Sequence[dict[str, Any]],
    plan: Sequence[int],
    pool: VectorReusePool | None,
    dimension: int,
    batch_size: int,
    embed: Callable[[list[str]], NDArray[np.floating[Any]]],
    add: Callable[[NDArray[np.float32], list[dict[str, Any]]], None],
    on_embed_progress: Callable[[int], None] | None = None,
) -> RebuildStats:
    """Fill a fresh shard, reusing every vector the plan marked as valid.

    Reused vectors are appended first (in their planned order), newly embedded
    ones after them. FAISS insertion order carries no meaning (search results
    are looked up through the metadata list), and grouping the two keeps the
    embedding batches full-size instead of fragmenting them around the reused
    chunks. When nothing changed the reused group *is* the whole shard, so the
    row order comes out identical to the previous build.

    Memory stays bounded to one batch: vectors are reconstructed or embedded
    per batch and handed straight to ``add``, never accumulated whole.

    Args:
        chunks: The exact texts that would be embedded, in build order.
        metas: The matching chunk records, same length and order as ``chunks``.
        plan: Output of :func:`plan_reuse`, same length and order.
        pool: Reuse pool the plan was made against, or None for a full embed.
        dimension: Embedding dimensionality.
        batch_size: Rows per ``add`` call and per embedding batch.
        embed: Embeds a batch of texts into a ``(n, dimension)`` float array.
        add: Appends one batch of float32 vectors plus its records to the shard.
        on_embed_progress: Called with the size of each embedded batch.

    Returns:
        RebuildStats with the reused/embedded split.
    """
    total = len(chunks)
    if not (total == len(metas) == len(plan)):
        raise ValueError(
            f"chunks, metas and plan must be the same length ({total}, {len(metas)}, {len(plan)})"
        )

    stats = RebuildStats(
        unattributed_records=pool.unattributed_records if pool else 0,
    )
    if total == 0:
        return stats

    reuse_positions = [i for i in range(total) if plan[i] >= 0]
    embed_positions = [i for i in range(total) if plan[i] < 0]
    stats.reused = len(reuse_positions)
    stats.embedded = len(embed_positions)

    if reuse_positions:
        if pool is None:
            raise ValueError("plan reuses rows but no pool was supplied")
        for start in range(0, len(reuse_positions), batch_size):
            window = reuse_positions[start : start + batch_size]
            matrix = np.empty((len(window), dimension), dtype="float32")
            for j, pos in enumerate(window):
                pool.reconstruct_into(plan[pos], matrix[j])
            add(matrix, [metas[p] for p in window])

    for start in range(0, len(embed_positions), batch_size):
        window = embed_positions[start : start + batch_size]
        vectors = np.asarray(embed([chunks[p] for p in window]), dtype="float32")
        add(vectors, [metas[p] for p in window])
        if on_embed_progress is not None:
            on_embed_progress(len(window))

    return stats
