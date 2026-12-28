"""FAISS index manager: the per-project sharded variant for Jira.

Each Jira project gets its own FAISS shard:

    data/jira_PROJ.faiss     + jira_meta_PROJ.json
    data/jira_OPS.faiss      + jira_meta_OPS.json
    ...

This implements the "mini-RAG per project" model: keyword routing selects
which shards to query, keeping retrieval fast and focused.

Chunk metadata carries an `images` list. Jira is the documented exception
to the marker-based mapping the other agents use: attachments are rarely
referenced inline, and citation granularity is the whole issue anyway, so
every chunk of an issue gets that issue's images (capped at
`media.max_per_source`).

Rebuilds are reconstruct-based: ``rebuild_from`` reads the
vectors of every unchanged chunk straight out of the previous shard and only
embeds the chunks of issues whose text actually changed. Each record carries an
explicit ``doc_key`` (the issue key) so that attribution is a lookup rather
than an assumption.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import faiss
import numpy as np

from polder_agent_jira.config import EmbeddingsConfig, MediaConfig
from polder_agent_jira.processor.chunker import chunk_text
from polder_agent_jira.rag.embedder import get_corpus_embedder
from polder_sdk import faiss_io
from polder_sdk.metadata import (
    SHARD_METADATA_FORMAT_VERSION,
    load_shard_metadata,
    save_shard_metadata,
)
from polder_sdk.shard_files import read_shard, replace_files, vectors_digest
from polder_sdk.shard_reuse import (
    RebuildStats,
    VectorReusePool,
    assemble_shard,
    build_reuse_pool,
    plan_reuse,
    stamp_doc_keys,
)

logger = logging.getLogger("jira.rag.index")

# Keys carried on a document for internal use only; never persisted in a shard.
_INTERNAL_DOC_KEY = "_images_by_name"


def doc_key_for_record(record: dict) -> str | None:
    """Attribute one chunk record to its source issue.

    The issue key is this agent's document identity: one shard holds one
    project and every chunk of an issue carries it. Records without one stay
    unattributed and are therefore never reused.
    """
    issue_key = str(record.get("issue_key") or "").strip()
    return f"issue:{issue_key}" if issue_key else None


def issue_images(images_by_name: dict | None, cap: int) -> list[dict]:
    """Flatten `_images_by_name` into a capped, deduplicated `images` list.

    Args:
        images_by_name: `{file_name: {media_id, mime, caption, width, height,
            attachment_id}}`.
        cap: maximum number of images per chunk (`media.max_per_source`).
    """
    if not images_by_name or cap <= 0:
        return []

    out: list[dict] = []
    seen: set[str] = set()
    for file_name, info in images_by_name.items():
        if not isinstance(info, dict):
            continue
        media_id = info.get("media_id") or ""
        if not media_id or media_id in seen:
            continue
        seen.add(media_id)
        out.append(
            {
                "media_id": media_id,
                "file_name": info.get("file_name") or file_name,
                "mime": info.get("mime") or "",
                "caption": info.get("caption") or "",
                "width": info.get("width"),
                "height": info.get("height"),
                # Jira-native attachment id: synthesize and /search build the
                # /secure/attachment deep link from it at query time.
                "attachment_id": info.get("attachment_id") or "",
            }
        )
        if len(out) >= cap:
            break
    return out


def _shard_paths(config: EmbeddingsConfig, project_key: str) -> tuple[Path, Path]:
    index_dir = Path(config.index_dir)
    prefix = config.index_prefix
    index_path = index_dir / f"{prefix}_{project_key}.faiss"
    meta_path = index_dir / f"{prefix}_meta_{project_key}.json"
    return index_path, meta_path


class IndexManager:
    """Manages a FAISS IndexFlatIP for ONE Jira project."""

    def __init__(
        self,
        config: EmbeddingsConfig,
        project_key: str,
        max_images_per_chunk: int | None = None,
    ):
        if not project_key:
            raise ValueError("IndexManager requires a non-empty project_key")
        self.config = config
        self.project_key = project_key
        # Cap comes from media.max_per_source; readers (search.py) use the
        # config default because they only consume persisted metadata.
        self.max_images_per_chunk = (
            MediaConfig.max_per_source if max_images_per_chunk is None else max_images_per_chunk
        )
        self.index_path, self.meta_path = _shard_paths(config, project_key)
        # Resolved on first use; see the `embedder` property.
        self._embedder: Any = None
        self._index: Any = None
        self._metadata: list[dict] = []
        self._metadata_format: int = SHARD_METADATA_FORMAT_VERSION
        # The model that made the vectors in this shard, as far as its sidecar says.
        self._embedding_model: str = config.model
        # Filled by rebuild_from()/add_documents_incremental(); the rebuild
        # command reads it for the 'N reused / M newly embedded' log line.
        self.last_rebuild_stats = RebuildStats()

    @property
    def embedder(self) -> Any:
        """Encoder for this shard's text, resolved on first use.

        Local sentence-transformers by default; the shared embedding server
        only when `embeddings.service_for_rebuild` is on and the server is
        usable (opt-in, see get_corpus_embedder). Lazy on purpose:
        constructing an IndexManager must cost neither a model load nor an
        HTTP health probe, so embedding-free paths such as
        `polder-jira-rebuild-index --migrate-metadata` touch neither. The decision
        itself is cached per process, not per shard.
        """
        if self._embedder is None:
            self._embedder = get_corpus_embedder(self.config)
        return self._embedder

    @embedder.setter
    def embedder(self, value: Any) -> None:
        """Injection point for tests that stub the encoder out."""
        self._embedder = value

    def _ensure_loaded(self) -> None:
        if self._index is not None:
            return

        if self.index_path.exists():
            logger.info("[%s] Loading existing shard: %s", self.project_key, self.index_path)
            # Locals first: a pair that is refused must not stay behind half loaded.
            index, shard_meta = read_shard(self.index_path, self.meta_path)
            self._index = index
            self._metadata = shard_meta.records
            self._metadata_format = shard_meta.format_version
            self._embedding_model = shard_meta.embedding_model or self.config.model
            if self._embedding_model != self.config.model:
                logger.warning(
                    "[%s] Shard was embedded with %s, but embeddings.model is %s: search results "
                    "are unreliable until this shard is rebuilt",
                    self.project_key,
                    self._embedding_model,
                    self.config.model,
                )
            logger.info("[%s] Loaded shard (%d vectors)", self.project_key, self._index.ntotal)
        else:
            logger.info("[%s] Creating new empty shard", self.project_key)
            dim = self.embedder.dimension
            self._index = faiss.IndexFlatIP(dim)
            self._metadata = []
            self._metadata_format = SHARD_METADATA_FORMAT_VERSION

    def save(self) -> None:
        """Write index and metadata to temporary files, then swap both into place.

        A crash while writing leaves the previous shard as it was. A crash between the two
        swaps leaves a pair that read_shard refuses, and the next rebuild embeds it again.
        """
        self._ensure_loaded()
        self.index_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_index = self.index_path.with_name(self.index_path.name + ".tmp")
        tmp_meta = self.meta_path.with_name(self.meta_path.name + ".tmp")
        try:
            faiss_io.write_index(self._index, tmp_index)
            save_shard_metadata(
                self._metadata,
                tmp_meta,
                embedding_model=self._embedding_model,
                vectors_sha256=vectors_digest(self._index),
            )
            replace_files((tmp_meta, self.meta_path), (tmp_index, self.index_path))
        finally:
            for tmp in (tmp_index, tmp_meta):
                tmp.unlink(missing_ok=True)
        self._metadata_format = SHARD_METADATA_FORMAT_VERSION
        logger.info(
            "[%s] Saved shard (%d vectors) → %s",
            self.project_key,
            self._index.ntotal,
            self.index_path,
        )

    def _build_chunks(
        self,
        documents: list[dict],
    ) -> tuple[list[str], list[dict], list[str | None]]:
        """Turn documents into (chunk texts, chunk records, document keys).

        The three lists stay index-aligned so vectors and metadata can never
        drift apart.
        """
        chunks: list[str] = []
        chunk_meta: list[dict] = []
        doc_keys: list[str | None] = []

        for doc in documents:
            issue_key = doc["issue_key"]
            summary = doc.get("summary", "")
            text = doc["text"]
            images = issue_images(
                doc.get(_INTERNAL_DOC_KEY),
                self.max_images_per_chunk,
            )
            base_meta = {
                k: v for k, v in (doc.get("metadata") or {}).items() if not k.startswith("_")
            }
            doc_chunks = chunk_text(
                issue_key=issue_key,
                summary=summary,
                text=text,
                max_chars=self.config.chunk_max_chars,
                overlap_chars=self.config.chunk_overlap_chars,
            )
            doc_key = doc_key_for_record({"issue_key": issue_key})
            for i, ch in enumerate(doc_chunks):
                chunks.append(ch)
                meta = {
                    **base_meta,
                    "issue_key": issue_key,
                    "summary": summary,
                    "chunk_index": i,
                    "chunk": ch,
                }
                if doc_key:
                    meta["doc_key"] = doc_key
                if images:
                    # Jira exception: issue-level images on every chunk.
                    meta["images"] = images
                chunk_meta.append(meta)
                doc_keys.append(doc_key)

        return chunks, chunk_meta, doc_keys

    def add_documents(self, documents: list[dict]) -> RebuildStats:
        """Chunk, embed, and add documents.

        Each document dict must have:
            - 'issue_key': str (e.g. "PROJ-123")
            - 'summary':   str
            - 'text':      str (composed full_text)
            - 'metadata':  dict (status, updated, issue_type, project_key, ...)

        Optional internal key '_images_by_name' is mapped onto
        an `images` list on every chunk of the issue and is itself never
        written to the shard.
        """
        self._ensure_loaded()
        chunks, chunk_meta, doc_keys = self._build_chunks(documents)
        return self._add_prepared(
            chunks, chunk_meta, doc_keys, pool=None, n_documents=len(documents)
        )

    def _add_prepared(
        self,
        chunks: list[str],
        chunk_meta: list[dict],
        doc_keys: list[str | None],
        pool: VectorReusePool | None,
        n_documents: int,
    ) -> RebuildStats:
        """Append prepared chunks, reusing previous vectors where the plan allows."""
        if not chunks:
            stats = RebuildStats(unattributed_records=pool.unattributed_records if pool else 0)
            self.last_rebuild_stats = stats
            return stats

        def _add(vectors: np.ndarray, metas: list[dict]) -> None:
            self._index.add(vectors)
            self._metadata.extend(metas)

        stats = assemble_shard(
            chunks=chunks,
            metas=chunk_meta,
            plan=plan_reuse(chunks, doc_keys, pool),
            pool=pool,
            dimension=self.embedder.dimension,
            batch_size=self.config.batch_size,
            embed=self.embedder.embed,
            add=_add,
        )

        logger.info(
            "[%s] Added %d chunks from %d documents (%s)",
            self.project_key,
            len(chunks),
            n_documents,
            stats.as_log_fragment(),
        )
        self.last_rebuild_stats = stats
        return stats

    def add_documents_incremental(self, documents: list[dict]) -> int:
        self._ensure_loaded()
        before = self._index.ntotal
        self.add_documents(documents)
        added = self._index.ntotal - before
        logger.info(
            "[%s] Incremental: +%d vectors (total %d)", self.project_key, added, self._index.ntotal
        )
        return self._index.ntotal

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

    def _reuse_pool(self) -> tuple[VectorReusePool | None, str | None]:
        """Build the reuse pool from the shard currently on disk.

        Returns None when reuse is not provably safe; the reason is logged so
        an operator can see why a rebuild fell back to a full embed.
        """
        try:
            self._ensure_loaded()
        except Exception as exc:  # a corrupt shard must not abort the rebuild
            logger.warning(
                "[%s] Previous shard unreadable (%s) — everything is re-embedded",
                self.project_key,
                exc,
            )
            self._index = faiss.IndexFlatIP(self.embedder.dimension)
            self._metadata = []
            self._metadata_format = SHARD_METADATA_FORMAT_VERSION
            return None, f"previous shard unreadable: {exc}"
        pool, reason = build_reuse_pool(
            index=self._index,
            records=self._metadata,
            doc_key_fn=doc_key_for_record,
            dimension=self.embedder.dimension,
            format_version=self._metadata_format,
            shard_model=self._embedding_model,
            embedding_model=self.config.model,
        )
        if pool is None:
            logger.info(
                "[%s] No vector reuse possible: %s — everything is re-embedded",
                self.project_key,
                reason,
            )
        elif pool.unattributed_records:
            logger.warning(
                "[%s] %d of the %d metadata records cannot be attributed to a "
                "document — those documents are re-embedded",
                self.project_key,
                pool.unattributed_records,
                len(self._metadata),
            )
        return pool, reason

    def rebuild_from(self, documents: list[dict], *, reuse: bool = True) -> int:
        """Rebuild this shard, reusing every unchanged vector.

        An IndexFlat stores its vectors verbatim, so every chunk whose document
        key and text are unchanged is read back out of the previous shard with
        ``reconstruct`` instead of being embedded again. Only the
        chunks of changed or new issues cost model time.

        ``reuse=False`` (a forced rebuild) embeds every chunk and does not even
        read the previous shard.

        The on-disk shard is deliberately left in place until save() overwrites
        it: it is both the source of the reused vectors and the fallback should
        the rebuild be interrupted.
        """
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
        logger.info(
            "[%s] Rebuilt shard: %d documents, %d vectors (%s)",
            self.project_key,
            len(documents),
            self._index.ntotal,
            stats.as_log_fragment(),
        )
        return self._index.ntotal

    def migrate_metadata_format(self) -> tuple[bool, str]:
        """One-time, embedding-free sidecar upgrade to format 2.

        Reads the existing sidecar, stamps every record with its ``doc_key``
        and rewrites it in the envelope format. The FAISS index is never
        touched and no model is loaded, so this is safe to run on a live host.

        Returns:
            ``(changed, message)``; the message is meant for the log.
        """
        if not self.meta_path.exists():
            return False, "no metadata sidecar present"
        try:
            shard_meta = load_shard_metadata(self.meta_path)
        except (ValueError, json.JSONDecodeError) as exc:
            return False, f"sidecar unreadable: {exc}"

        records, attributed = stamp_doc_keys(shard_meta.records, doc_key_for_record)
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

    def search_with_embedded_query(self, q_emb: np.ndarray, k: int = 5) -> list[dict]:
        self._ensure_loaded()
        if self._index.ntotal == 0:
            return []
        dists, idxs = self._index.search(q_emb, min(k, self._index.ntotal))
        results = []
        for score, idx in zip(dists[0], idxs[0], strict=True):
            if idx < 0 or idx >= len(self._metadata):
                continue
            results.append({**self._metadata[idx], "score": float(score)})
        return results

    def search(self, query: str, k: int = 5) -> list[dict]:
        self._ensure_loaded()
        if self._index.ntotal == 0:
            return []
        q_emb = self.embedder.embed([query])
        return self.search_with_embedded_query(q_emb, k)

    @property
    def total_vectors(self) -> int:
        self._ensure_loaded()
        return int(self._index.ntotal)
