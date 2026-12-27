"""One vector shard of an agent: the FAISS index, its records, and its keyword index.

Every agent keeps one shard per source unit (a domain, a Confluence space, a Jira project).
:class:`ShardIndex` holds what those shards share: loading, saving, adding documents, rebuilding,
and searching. An agent subclasses it and supplies what is its own: how documents become chunks
(``_build_chunks``), which document a record belongs to (``doc_key_for_record``), the encoder
(``_create_embedder``), the name of its unit (``unit_label``), its ``logger``, and, when it wants
one, a progress bar (``_progress_bar``).

Metadata (de)serialization goes through the shared polder_sdk.metadata (JSON,
numpy-aware) instead of an inline re-implementation.

Rebuilds are reconstruct-based: ``rebuild_from`` reads the vectors of every
unchanged chunk straight out of the previous shard and only embeds the chunks
of documents whose text actually changed. Each record carries an explicit
``doc_key`` so that attribution is a lookup rather than an
assumption.

Next to each shard lies its keyword index (``{prefix}_kw_{shard_key}.sqlite``, #296): an FTS5
table over the same records, rowid = record position, written by ``save()`` in the same
atomic swap as the shard. It carries a fingerprint of the records it was built from; a
missing or stale file (a shard from before #296, a crash between the two writes) is rebuilt
in memory, in a background thread, on first use, and written to disk by the next index
rebuild. Until it is ready that shard is searched dense only. With hybrid search off, or
on a Python whose SQLite lacks FTS5, no keyword index is written and the shard is exactly
what it was before #296.

The log lines go to the agent's own ``logger``: an agent writes only its own loggers to its log
file. This module imports faiss inside functions only, as the SDK does not depend on it.
"""

from __future__ import annotations

import functools
import json
import logging
import sqlite3
import threading
import time
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable
from contextlib import AbstractContextManager, nullcontext
from pathlib import Path
from typing import Any, ClassVar, Protocol

import numpy as np

from polder_sdk import faiss_io
from polder_sdk.keyword_index import DEFAULT_MAX_TERMS, KeywordIndex, fts5_available
from polder_sdk.keyword_index import fingerprint as keyword_fingerprint
from polder_sdk.metadata import (
    SHARD_METADATA_FORMAT_VERSION,
    load_shard_metadata,
    save_shard_metadata,
)
from polder_sdk.shard_files import read_shard, replace_files, vectors_digest
from polder_sdk.shard_reuse import (
    DocKeyFn,
    RebuildStats,
    VectorReusePool,
    assemble_shard,
    build_reuse_pool,
    document_key,
    plan_reuse,
    stamp_doc_keys,
)
from polder_sdk.structure_chunks import keyword_text

# Emit a progress log line at most once per this many seconds during
# embedding — keeps piped/JSON logs informative without flooding them.
_PROGRESS_LOG_INTERVAL_S = 60.0


class ShardIndexConfig(Protocol):
    """The settings of an agent's ``embeddings`` section that a shard needs."""

    model: str
    batch_size: int
    index_dir: str
    index_prefix: str


class ProgressBar(Protocol):
    """What ``_progress_bar`` yields; a ``tqdm`` bar is one."""

    def update(self, n: int, /) -> object:
        """Count ``n`` more embedded chunks."""
        ...


class _NoProgressBar:
    """The default: no bar, only the periodic log lines."""

    def update(self, n: int, /) -> None:
        """Do nothing."""


def _fmt_duration(seconds: float) -> str:
    """Render a duration as a compact '1h05m' / '9m30s' / '45s' string."""
    seconds = int(seconds)
    if seconds >= 3600:
        return f"{seconds // 3600}h{(seconds % 3600) // 60:02d}m"
    if seconds >= 60:
        return f"{seconds // 60}m{seconds % 60:02d}s"
    return f"{seconds}s"


def shard_paths(config: ShardIndexConfig, shard_key: str) -> tuple[Path, Path]:
    """Compute the (faiss, json) path pair for one shard."""
    index_dir = Path(config.index_dir)
    prefix = config.index_prefix
    return (
        index_dir / f"{prefix}_{shard_key}.faiss",
        index_dir / f"{prefix}_meta_{shard_key}.json",
    )


def keyword_path(config: ShardIndexConfig, shard_key: str) -> Path:
    """Path of one shard's keyword index (#296), next to its .faiss file."""
    return Path(config.index_dir) / f"{config.index_prefix}_kw_{shard_key}.sqlite"


@functools.cache
def _has_fts5(logger: logging.Logger) -> bool:
    """Whether this interpreter's SQLite has FTS5; probed, and logged when missing, once."""
    available = fts5_available()
    if not available:
        logger.warning(
            "This Python's SQLite has no FTS5: no keyword index is written and search is dense only"
        )
    return available


def _record_texts(records: list[dict[str, Any]]) -> list[str]:
    """The text the keyword index holds for each record, in shard order.

    The chunk itself, without its ``Date:`` line when it has one. A record from before that line
    existed gives the same text as ever, so the keyword index on disk stays current.
    """
    return [keyword_text(r) for r in records]


class ShardIndex(ABC):
    """Manages a FAISS IndexFlatIP for ONE shard."""

    #: What a shard of this agent is, for error messages: ``domain``, ``space_key``, ...
    unit_label: ClassVar[str]
    #: The agent's own logger (see the module docstring).
    logger: ClassVar[logging.Logger]

    def __init__(
        self,
        config: ShardIndexConfig,
        shard_key: str,
        *,
        doc_key_fn: DocKeyFn | None = None,
        hybrid: bool = True,
    ):
        """``doc_key_fn`` attributes a chunk record to its document for vector reuse.

        The default is :meth:`doc_key_for_record`. ``hybrid`` is
        ``search.hybrid.enabled``: off, ``save()`` writes no keyword index (and removes one
        left from before), so the files on disk are what they were before #296.
        """
        if not shard_key:
            raise ValueError(f"{type(self).__name__} requires a non-empty {self.unit_label}")
        self.config = config
        self.shard_key = shard_key
        self.doc_key_fn: DocKeyFn = doc_key_fn or self.doc_key_for_record
        self.index_path, self.meta_path = shard_paths(config, shard_key)
        self.keyword_path = keyword_path(config, shard_key)
        self.hybrid = hybrid
        # Loaded, or built in a background thread, on first keyword search; see
        # _ready_keyword_index. The generation counts record changes, so a build that
        # finishes after the records changed is dropped instead of installed.
        self._keyword_index: KeywordIndex | None = None
        self._keyword_lock = threading.Lock()
        self._keyword_generation = 0
        self._keyword_pending = False
        self._keyword_failed = False
        self._keyword_thread: threading.Thread | None = None
        # Resolved on first use — see the `embedder` property.
        self._embedder: Any = None
        # A faiss.Index once loaded (see _ensure_loaded); typed loosely because
        # the index is read from disk and only its FAISS methods are used.
        self._index: Any = None
        self._metadata: list[dict[str, Any]] = []
        self._metadata_format: int = SHARD_METADATA_FORMAT_VERSION
        # The model that made the vectors in this shard, as far as its sidecar says.
        self._embedding_model: str = config.model
        # (records list id, record count, (document key, chunk_index) -> row): built on the
        # first neighbor lookup (#435) and rebuilt when the records change.
        self._chunk_rows: tuple[int, int, dict[tuple[str, int], int]] | None = None
        # Filled by rebuild_from()/add_documents_incremental(); rebuild_index.py
        # reads it for the 'N reused / M newly embedded' log line.
        self.last_rebuild_stats = RebuildStats()

    @abstractmethod
    def _build_chunks(
        self,
        documents: list[dict[str, Any]],
    ) -> tuple[list[str], list[dict[str, Any]], list[str | None]]:
        """Turn documents into (chunk texts, chunk records, document keys).

        The three lists stay index-aligned; every later step permutes them
        together so vectors and metadata can never drift apart. Each record holds the embedded
        text as ``chunk``, its place in the document as ``chunk_index``, and, when
        ``doc_key_fn`` yields one, its ``doc_key``.
        """

    @staticmethod
    @abstractmethod
    def doc_key_for_record(record: dict[str, Any]) -> str | None:
        """Attribute one chunk record to its source document; None when that is impossible.

        A record without a key is never reused in a rebuild. A static method, so a shard that
        keeps it as ``doc_key_fn`` does not refer to itself: one that leaves the shard cache
        is freed at once, not at the next garbage collection.
        """

    @abstractmethod
    def _create_embedder(self) -> Any:
        """The encoder for this shard's text; see :attr:`embedder`."""

    def _progress_bar(self, total: int) -> AbstractContextManager[ProgressBar]:
        """A bar for the ``total`` chunks one call embeds; the default shows none."""
        return nullcontext(_NoProgressBar())

    @property
    def embedder(self) -> Any:
        """Encoder for this shard's text, resolved on first use.

        Local sentence-transformers by default; the shared embedding-server
        only when `embeddings.service_for_rebuild` is on and the server is
        usable (opt-in, see the agent's get_corpus_embedder). Lazy on purpose:
        constructing a ShardIndex must cost neither a model load nor an
        HTTP health probe, so embedding-free paths such as
        `rebuild_index.py --migrate-metadata` touch neither. The decision
        itself is cached per process, not per shard.
        """
        if self._embedder is None:
            self._embedder = self._create_embedder()
        return self._embedder

    @embedder.setter
    def embedder(self, value: Any) -> None:
        """Injection point for tests that stub the encoder out."""
        self._embedder = value

    def _ensure_loaded(self) -> None:
        if self._index is not None:
            return
        import faiss

        if self.index_path.exists():
            self.logger.info("[%s] Loading shard: %s", self.shard_key, self.index_path)
            # Locals first: a pair that is refused must not stay behind half loaded.
            index, shard_meta = read_shard(self.index_path, self.meta_path)
            self._index = index
            self._metadata = shard_meta.records
            self._metadata_format = shard_meta.format_version
            self._embedding_model = shard_meta.embedding_model or self.config.model
            self._set_keyword_index(None)
            if self._embedding_model != self.config.model:
                self.logger.warning(
                    "[%s] Shard was embedded with %s, but embeddings.model is %s: search results "
                    "are unreliable until this shard is rebuilt",
                    self.shard_key,
                    self._embedding_model,
                    self.config.model,
                )
        else:
            self.logger.info("[%s] Creating new empty shard", self.shard_key)
            self._index = faiss.IndexFlatIP(self.embedder.dimension)
            self._metadata = []
            self._metadata_format = SHARD_METADATA_FORMAT_VERSION

    def save(self) -> None:
        """Persist index + metadata, swapping them into place atomically.

        Writes to temp files first and only replaces the real shard files
        once both are fully written on disk — a crash or kill at any point
        during the (potentially long) embedding run leaves the previous
        on-disk shard completely untouched, instead of missing or half
        written. A crash between the swaps leaves a pair that readers refuse
        (polder_sdk.shard_files) and the next rebuild embeds again.

        The keyword index is rebuilt from the records and swapped in between
        the two. Should a crash fall between the swaps, its fingerprint no
        longer matches the records, and a reader rebuilds it in memory. With
        hybrid search off or without FTS5 none is written; should building or
        writing it fail, the shard is saved without one. In both cases a file
        left from before is removed, as it describes other records.
        """
        self._ensure_loaded()
        self.index_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_index = self.index_path.with_name(self.index_path.name + ".tmp")
        tmp_meta = self.meta_path.with_name(self.meta_path.name + ".tmp")
        tmp_keyword = self.keyword_path.with_name(self.keyword_path.name + ".tmp")
        keyword_index = self._build_keyword_index_for_save()
        try:
            faiss_io.write_index(self._index, tmp_index)
            save_shard_metadata(
                self._metadata,
                tmp_meta,
                embedding_model=self._embedding_model,
                vectors_sha256=vectors_digest(self._index),
            )
            if keyword_index is not None:
                try:
                    keyword_index.write(tmp_keyword)
                except sqlite3.Error as exc:
                    self.logger.warning(
                        "[%s] Keyword index not written (%s): the shard is saved without one",
                        self.shard_key,
                        type(exc).__name__,
                    )
                    keyword_index.close()
                    keyword_index = None
            swaps = [(tmp_meta, self.meta_path)]
            if keyword_index is not None:
                swaps.append((tmp_keyword, self.keyword_path))
            else:
                self._remove_keyword_file()
            replace_files(*swaps, (tmp_index, self.index_path))
        except BaseException:
            if keyword_index is not None:
                keyword_index.close()
            raise
        finally:
            for tmp in (tmp_index, tmp_meta, tmp_keyword):
                tmp.unlink(missing_ok=True)
        self._set_keyword_index(keyword_index)
        self._metadata_format = SHARD_METADATA_FORMAT_VERSION
        if keyword_index is not None:
            self.logger.info(
                "[%s] Saved shard (%d vectors); keyword index written (%d chunks)",
                self.shard_key,
                self._index.ntotal,
                keyword_index.rows,
            )
        else:
            self.logger.info("[%s] Saved shard (%d vectors)", self.shard_key, self._index.ntotal)

    def _build_keyword_index_for_save(self) -> KeywordIndex | None:
        """The keyword index ``save()`` writes, or None: hybrid off, no FTS5, or it failed."""
        if not self.hybrid or not _has_fts5(self.logger):
            return None
        try:
            return KeywordIndex.build(_record_texts(self._metadata))
        except (sqlite3.Error, MemoryError) as exc:
            self.logger.warning(
                "[%s] Keyword index not built (%s): the shard is saved without one",
                self.shard_key,
                type(exc).__name__,
            )
            return None

    def _remove_keyword_file(self) -> None:
        """Remove a keyword index left on disk; harmless if it stays (its fingerprint is stale)."""
        try:
            self.keyword_path.unlink(missing_ok=True)
        except OSError as exc:
            self.logger.warning(
                "[%s] Old keyword index not removed (%s)", self.shard_key, type(exc).__name__
            )

    def _set_keyword_index(self, index: KeywordIndex | None) -> None:
        """Install ``index`` (None: none yet) for the current records; closes the one it replaces.

        Also marks a change of records: a background build still running is dropped when done.
        """
        with self._keyword_lock:
            old = self._keyword_index
            self._keyword_index = index
            self._keyword_generation += 1
            self._keyword_pending = False
            self._keyword_failed = False
        if old is not None and old is not index:
            old.close()

    def add_documents(self, documents: list[dict[str, Any]]) -> RebuildStats:
        """Chunk, embed and add documents.

        Each document is a dict in the shape the agent's ``_build_chunks`` takes.
        """
        self._ensure_loaded()
        chunks, chunk_meta, doc_keys = self._build_chunks(documents)
        return self._add_prepared(
            chunks, chunk_meta, doc_keys, pool=None, n_documents=len(documents)
        )

    def _add_prepared(
        self,
        chunks: list[str],
        chunk_meta: list[dict[str, Any]],
        doc_keys: list[str | None],
        pool: VectorReusePool | None,
        n_documents: int,
    ) -> RebuildStats:
        """Append prepared chunks, reusing previous vectors where the plan allows."""
        self._set_keyword_index(None)  # the records change: a cached keyword index is stale
        total = len(chunks)
        if not total:
            stats = RebuildStats(unattributed_records=pool.unattributed_records if pool else 0)
            self.last_rebuild_stats = stats
            return stats

        batch_size = self.config.batch_size
        plan = plan_reuse(chunks, doc_keys, pool)
        n_reuse = sum(1 for row in plan if row >= 0)
        n_embed = total - n_reuse
        n_batches = (n_embed + batch_size - 1) // batch_size
        self.logger.info(
            "[%s] %d chunks from %d documents: %d reused / %d newly embedded (%d batches of %d)",
            self.shard_key,
            total,
            n_documents,
            n_reuse,
            n_embed,
            n_batches,
            batch_size,
        )

        started = time.monotonic()
        state = {"done": 0, "last_log": started}

        def _add(vectors: np.ndarray, metas: list[dict[str, Any]]) -> None:
            self._index.add(vectors)
            self._metadata.extend(metas)

        # The bar counts the chunks that are genuinely embedded; reused vectors are
        # effectively free.
        with self._progress_bar(n_embed) as pbar:

            def _progress(n: int) -> None:
                pbar.update(n)
                state["done"] += n
                done = state["done"]
                now = time.monotonic()
                if done < n_embed and now - state["last_log"] >= _PROGRESS_LOG_INTERVAL_S:
                    rate = done / (now - started)
                    eta = (n_embed - done) / rate if rate > 0 else 0.0
                    self.logger.info(
                        "[%s] Embedding progress: %d/%d chunks (%.0f%%) — elapsed %s, ETA %s",
                        self.shard_key,
                        done,
                        n_embed,
                        100.0 * done / n_embed,
                        _fmt_duration(now - started),
                        _fmt_duration(eta),
                    )
                    state["last_log"] = now

            stats = assemble_shard(
                chunks=chunks,
                metas=chunk_meta,
                plan=plan,
                pool=pool,
                dimension=self.embedder.dimension,
                batch_size=batch_size,
                embed=lambda batch: self.embedder.embed(batch, show_progress_bar=False),
                add=_add,
                on_embed_progress=_progress,
            )

        self.logger.info(
            "[%s] Added %d chunks from %d documents in %s (%s)",
            self.shard_key,
            total,
            n_documents,
            _fmt_duration(time.monotonic() - started),
            stats.as_log_fragment(),
        )
        self.last_rebuild_stats = stats
        return stats

    def add_documents_incremental(self, documents: list[dict[str, Any]]) -> int:
        """Append-only: add documents without wiping the shard."""
        self._ensure_loaded()
        before = self._index.ntotal
        self.add_documents(documents)
        added = self._index.ntotal - before
        self.logger.info(
            "[%s] Incremental: +%d vectors (total %d)", self.shard_key, added, self._index.ntotal
        )
        return int(self._index.ntotal)

    def append_refusal(self) -> str | None:
        """Why documents cannot be appended to the shard on disk; None when they can.

        An ``OSError`` is not an answer: a file that is locked for a moment must fail this run,
        not cost a full re-embed.
        """
        if not self.index_path.exists():
            return None  # a new shard; do not load the model just to answer this
        try:
            self._ensure_loaded()
        except (ValueError, RuntimeError) as exc:  # not a pair, not JSON, not a FAISS file
            return f"previous shard unreadable: {exc}"
        if self._embedding_model != self.config.model:
            return (
                f"shard was embedded with {self._embedding_model}, "
                f"the configured model is {self.config.model}"
            )
        return None

    def holds_documents(self, doc_keys: Iterable[str]) -> bool:
        """Whether the shard holds a chunk of any of these documents.

        ``doc_keys`` are keys as ``doc_key_fn`` makes them. Adding a document that is already in
        the shard would leave its old chunks next to the new ones: rebuild instead. Like
        :meth:`append_refusal`, a shard that does not exist yet is answered without loading the
        model. Ask that method first: a shard that cannot be read raises here.
        """
        wanted = set(doc_keys)
        if not wanted or (self._index is None and not self.index_path.exists()):
            return False
        self._ensure_loaded()
        return any(document_key(record, self.doc_key_fn) in wanted for record in self._metadata)

    def _reuse_pool(self) -> tuple[VectorReusePool | None, str | None]:
        """Build the reuse pool from the shard currently on disk.

        Returns None when reuse is not provably safe; the reason is logged so
        an operator can see why a rebuild fell back to a full embed.
        """
        import faiss

        try:
            self._ensure_loaded()
        except Exception as exc:  # a corrupt shard must not abort the rebuild
            self.logger.warning(
                "[%s] Previous shard unreadable (%s) — everything is re-embedded",
                self.shard_key,
                exc,
            )
            self._index = faiss.IndexFlatIP(self.embedder.dimension)
            self._metadata = []
            self._metadata_format = SHARD_METADATA_FORMAT_VERSION
            return None, f"previous shard unreadable: {exc}"
        pool, reason = build_reuse_pool(
            index=self._index,
            records=self._metadata,
            doc_key_fn=self.doc_key_fn,
            dimension=self.embedder.dimension,
            format_version=self._metadata_format,
            shard_model=self._embedding_model,
            embedding_model=self.config.model,
        )
        if pool is None:
            self.logger.info(
                "[%s] No vector reuse possible: %s — everything is re-embedded",
                self.shard_key,
                reason,
            )
        elif pool.unattributed_records:
            self.logger.warning(
                "[%s] %d of the %d metadata records cannot be attributed to a "
                "document — those documents are re-embedded",
                self.shard_key,
                pool.unattributed_records,
                len(self._metadata),
            )
        return pool, reason

    def rebuild_from(self, documents: list[dict[str, Any]], *, reuse: bool = True) -> int:
        """Replace this shard's contents, reusing every unchanged vector.

        An IndexFlat stores its vectors verbatim, so every chunk whose document
        key and text are unchanged is read back out of the previous shard with
        ``reconstruct`` instead of being embedded again. Only the
        chunks of changed or new documents cost model time.

        ``reuse=False`` (a forced rebuild) embeds every chunk and does not even
        read the previous shard.

        Only resets in-memory state — the on-disk shard is left untouched
        until save() swaps in the newly built one. Do not skip save(): the
        old shard remains authoritative on disk until it does.
        """
        import faiss

        pool: VectorReusePool | None = None
        reason: str | None = "reuse is off (forced rebuild)"
        if reuse:
            pool, reason = self._reuse_pool()
        chunks, chunk_meta, doc_keys = self._build_chunks(documents)

        self._index = faiss.IndexFlatIP(self.embedder.dimension)
        self._metadata = []
        self._embedding_model = self.config.model
        stats = self._add_prepared(
            chunks, chunk_meta, doc_keys, pool=pool, n_documents=len(documents)
        )
        stats.fallback_reason = reason
        self.logger.info(
            "[%s] Rebuilt shard: %d documents, %d vectors (%s)",
            self.shard_key,
            len(documents),
            self._index.ntotal,
            stats.as_log_fragment(),
        )
        return int(self._index.ntotal)

    def migrate_metadata_format(self) -> tuple[bool, str]:
        """One-time, embedding-free sidecar upgrade to format 2.

        Reads the existing sidecar, stamps every record with its ``doc_key``
        and rewrites it in the envelope format. The FAISS index is never
        touched and no model is loaded, so this is safe to run on a live host.

        Returns:
            ``(changed, message)`` — the message is meant for the log.
        """
        if not self.meta_path.exists():
            return False, "no metadata sidecar present"
        try:
            shard_meta = load_shard_metadata(self.meta_path)
        except (ValueError, json.JSONDecodeError) as exc:
            return False, f"sidecar unreadable: {exc}"

        records, attributed = stamp_doc_keys(shard_meta.records, self.doc_key_for_record)
        already_current = shard_meta.format_version == SHARD_METADATA_FORMAT_VERSION and all(
            a.get("doc_key") == b.get("doc_key")
            for a, b in zip(shard_meta.records, records, strict=True)
        )
        if already_current:
            return False, (
                f"already in format {SHARD_METADATA_FORMAT_VERSION} "
                f"({attributed}/{len(records)} records attributed)"
            )

        tmp_meta = self.meta_path.with_name(self.meta_path.name + ".tmp")
        try:
            # The vectors did not change, so neither did their model and digest.
            save_shard_metadata(
                records,
                tmp_meta,
                embedding_model=shard_meta.embedding_model,
                vectors_sha256=shard_meta.vectors_sha256,
            )
            replace_files((tmp_meta, self.meta_path))
        finally:
            tmp_meta.unlink(missing_ok=True)
        return True, (
            f"format {shard_meta.format_version} -> "
            f"{SHARD_METADATA_FORMAT_VERSION}, {attributed}/{len(records)} "
            "records attributed"
        )

    def search_with_embedded_query(self, q_emb: np.ndarray, k: int = 5) -> list[dict[str, Any]]:
        """Search with a pre-embedded query vector."""
        return [{**self._metadata[row], "score": score} for row, score in self.dense_rows(q_emb, k)]

    def dense_rows(self, q_emb: np.ndarray, k: int) -> list[tuple[int, float]]:
        """The ``k`` nearest records as ``(row, score)``, best first; row indexes the records."""
        self._ensure_loaded()
        if self._index.ntotal == 0:
            return []
        dists, idxs = self._index.search(q_emb, min(k, self._index.ntotal))
        results = []
        for score, idx in zip(dists[0], idxs[0], strict=True):
            if idx < 0 or idx >= len(self._metadata):
                continue
            results.append((int(idx), float(score)))
        return results

    def record(self, row: int) -> dict[str, Any]:
        """The metadata record at ``row`` (a copy, so callers may add fields)."""
        self._ensure_loaded()
        return dict(self._metadata[row])

    def record_value(self, row: int, key: str) -> Any:
        """One field of the record at ``row``, without copying the record (for filters)."""
        self._ensure_loaded()
        return self._metadata[row].get(key)

    def _chunk_position(self, record: dict[str, Any]) -> tuple[str, int] | None:
        """``(document key, chunk_index)`` of one chunk record; None when either is missing.

        The key is the record's ``doc_key``, or for a record written before keys were stamped,
        what :meth:`doc_key_for_record` derives.
        """
        doc_key = record.get("doc_key") or self.doc_key_for_record(record)
        index = record.get("chunk_index")
        if not doc_key or isinstance(index, bool) or not isinstance(index, int):
            return None
        return str(doc_key), index

    def doc_key_of(self, row: int) -> str | None:
        """The key of the document the chunk at ``row`` belongs to, or None when it has none."""
        self._ensure_loaded()
        position = self._chunk_position(self._metadata[row])
        return None if position is None else position[0]

    def _chunk_row_map(self) -> dict[tuple[str, int], int]:
        """``(document key, chunk_index) -> row`` for the records loaded now.

        An agent may store chunks length-sorted (see :meth:`_build_chunks`), so the chunks of one
        document are not adjacent rows; this map finds them. Built on first use and again
        after the records change; two threads building it at once both get a correct map.
        """
        self._ensure_loaded()
        records = self._metadata
        cached = self._chunk_rows
        if cached is not None and cached[0] == id(records) and cached[1] == len(records):
            return cached[2]
        rows: dict[tuple[str, int], int] = {}
        for row, record in enumerate(records):
            position = self._chunk_position(record)
            if position is not None:
                rows.setdefault(position, row)
        self._chunk_rows = (id(records), len(records), rows)
        return rows

    def row_of(self, doc_key: str, chunk_index: int) -> int | None:
        """The row of chunk ``chunk_index`` of document ``doc_key``, or None when absent."""
        return self._chunk_row_map().get((doc_key, chunk_index))

    def neighbor_row(self, row: int, offset: int) -> int | None:
        """The row of the chunk ``offset`` places from ``row`` in the same document (#435).

        None when ``row`` is out of range, its record names no document or chunk index, or
        the document has no chunk there. A neighbor is never taken from another document.
        """
        self._ensure_loaded()
        if not 0 <= row < len(self._metadata):
            return None
        position = self._chunk_position(self._metadata[row])
        if position is None:
            return None
        return self._chunk_row_map().get((position[0], position[1] + offset))

    def similarity(self, q_emb: np.ndarray, row: int) -> float:
        """The dense score of record ``row`` for the query, as the dense search reports it.

        For a keyword hit the dense side did not return: its ``score`` then means the same
        as every other hit's, so a score floor downstream treats it alike. For a row without a
        vector (a shard whose index and metadata are out of step) it is 0.0, never an error
        that would fail the whole search.
        """
        self._ensure_loaded()
        if not 0 <= row < self._index.ntotal:
            return 0.0
        try:
            vector = np.asarray(self._index.reconstruct(int(row)), dtype=np.float32)
        except RuntimeError:  # an index type that cannot reconstruct; FAISS raises this
            return 0.0
        return float(np.dot(np.asarray(q_emb, dtype=np.float32).reshape(-1), vector))

    def _ready_keyword_index(self) -> KeywordIndex | None:
        """This shard's keyword index when it is ready; never waits for a build.

        The first call loads the file on disk when it is current. Otherwise it starts one
        background build from the records and returns None, as every call does until the
        build is done: the shard is then searched dense only. A failed build is not retried
        for this shard (a reload of the shard tries again).
        """
        self._ensure_loaded()
        if not _has_fts5(self.logger):
            return None
        with self._keyword_lock:
            if self._keyword_index is not None or self._keyword_pending or self._keyword_failed:
                return self._keyword_index
            # Claim the load, so concurrent searches go on dense only instead of waiting.
            self._keyword_pending = True
            generation = self._keyword_generation
            texts = _record_texts(self._metadata)
        try:
            loaded, reason = KeywordIndex.load(self.keyword_path, keyword_fingerprint(texts))
        except (sqlite3.Error, MemoryError, OSError) as exc:
            loaded, reason = None, f"keyword index unreadable ({type(exc).__name__})"
        if loaded is not None:
            return self._install_keyword_index(loaded, generation)
        self.logger.info(
            "[%s] %s: building the keyword index in memory in the background (%d chunks); "
            "dense only until it is ready, and the next index rebuild writes it to disk",
            self.shard_key,
            reason,
            len(texts),
        )
        thread = threading.Thread(
            target=self._build_keyword_index,
            args=(texts, generation),
            name=f"keyword-index-{self.shard_key}",
            daemon=True,
        )
        with self._keyword_lock:
            self._keyword_thread = thread
        thread.start()
        return None

    def _install_keyword_index(self, index: KeywordIndex, generation: int) -> KeywordIndex | None:
        """Install ``index`` when the records are still those it was made from, else drop it."""
        with self._keyword_lock:
            if generation == self._keyword_generation:
                self._keyword_index = index
                self._keyword_pending = False
                return index
        index.close()
        return None

    def _build_keyword_index(self, texts: list[str], generation: int) -> None:
        """Background thread: build the keyword index for ``texts`` and install it."""
        try:
            index = KeywordIndex.build(texts)
        except (sqlite3.Error, MemoryError) as exc:
            self.logger.warning(
                "[%s] Keyword index not built (%s): this shard is searched dense only",
                self.shard_key,
                type(exc).__name__,
            )
            with self._keyword_lock:
                if generation == self._keyword_generation:
                    self._keyword_pending = False
                    self._keyword_failed = True
            return
        if self._install_keyword_index(index, generation) is not None:
            self.logger.info("[%s] Keyword index ready (%d chunks)", self.shard_key, len(texts))

    def wait_for_keyword_index(self, timeout: float | None = None) -> bool:
        """Wait for a background keyword build, if one runs; True when an index is ready.

        For tools and tests; the search never waits.
        """
        with self._keyword_lock:
            thread = self._keyword_thread
        if thread is not None:
            thread.join(timeout)
        with self._keyword_lock:
            return self._keyword_index is not None

    def keyword_rows(
        self,
        query: str,
        k: int,
        accept: Callable[[int], bool] | None = None,
        *,
        max_terms: int = DEFAULT_MAX_TERMS,
    ) -> list[tuple[int, float]]:
        """The ``k`` best BM25 matches as ``(row, bm25 score)``, best first.

        ``accept`` gets a row and filters before the cut, so a chunk the caller would drop
        never takes the place of one it keeps. Only rows with both a record and a vector
        count. Empty while the keyword index is not ready (see :meth:`_ready_keyword_index`).
        """
        index, usable = self._keyword_view(accept)
        return [] if index is None else index.search(query, k, usable, max_terms=max_terms)

    def phrase_rows(
        self, phrase: str, k: int, accept: Callable[[int], bool] | None = None
    ) -> list[tuple[int, float]]:
        """As :meth:`keyword_rows`, for the chunks that hold exactly ``phrase`` (#513)."""
        index, usable = self._keyword_view(accept)
        return [] if index is None else index.search_phrase(phrase, k, usable)

    def _keyword_view(
        self, accept: Callable[[int], bool] | None
    ) -> tuple[KeywordIndex | None, Callable[[int], bool]]:
        """The keyword index when it is ready, and ``accept`` narrowed to usable rows."""
        self._ensure_loaded()
        rows = min(len(self._metadata), self._index.ntotal)
        index = self._ready_keyword_index() if rows else None
        return index, lambda row: 0 <= row < rows and (accept is None or accept(row))

    def ensure_keyword_index(self) -> tuple[bool, str]:
        """Write the keyword index of the shard on disk when it is missing or stale.

        Embedding-free: no model is loaded and the shard files are left alone. Returns
        ``(written, message)`` for the log. A shard that does not exist yet is left alone, and
        nothing is written with hybrid search off or without FTS5.
        """
        if not self.index_path.exists():
            return False, "no shard on disk"
        if not self.hybrid:
            return False, "hybrid search is off"
        if not _has_fts5(self.logger):
            return False, "SQLite has no FTS5"
        self._ensure_loaded()
        texts = _record_texts(self._metadata)
        loaded, reason = KeywordIndex.load(self.keyword_path, keyword_fingerprint(texts))
        if loaded is not None:
            loaded.close()
            return False, "keyword index is current"
        index = KeywordIndex.build(texts)
        tmp = self.keyword_path.with_name(self.keyword_path.name + ".tmp")
        try:
            index.write(tmp)
            replace_files((tmp, self.keyword_path))
        except BaseException:
            index.close()
            raise
        finally:
            tmp.unlink(missing_ok=True)
        self._set_keyword_index(index)
        return True, f"{reason}: keyword index written ({len(texts)} chunks)"

    @property
    def total_vectors(self) -> int:
        self._ensure_loaded()
        return int(self._index.ntotal)
