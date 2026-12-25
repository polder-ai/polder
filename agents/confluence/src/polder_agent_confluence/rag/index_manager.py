"""FAISS index manager: the per-space sharded variant for Confluence.

Every Confluence space gets its own FAISS shard:

    data/confluence_HR.faiss     + confluence_meta_HR.json
    data/confluence_IT.faiss     + confluence_meta_IT.json
    ...

Rebuilds are reconstruct-based: `rebuild_from` reads the vector of every unchanged chunk
straight back out of the existing shard and only embeds the chunks of documents whose text
actually changed. Every record carries an explicit `doc_key` (space + page, or space + page +
file name for attachments), so attribution is a lookup instead of an assumption.
"""

import json
import logging
from pathlib import Path
from typing import Any

import faiss
import numpy as np

from polder_agent_confluence.config import EmbeddingsConfig
from polder_agent_confluence.processor.content_extractor import IMAGE_MARKER_RE, marker_key
from polder_agent_confluence.rag.embedder import get_corpus_embedder
from polder_sdk import faiss_io
from polder_sdk.chunking import chunk_paragraphs
from polder_sdk.document_context import CONTEXT_FIELD, DocumentContext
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

logger = logging.getLogger("confluence.rag.index")

# Contract C2 default; overridden per IndexManager from config media.max_per_source.
DEFAULT_MAX_IMAGES_PER_CHUNK: int = 4


def doc_key_for_record(record: dict) -> str | None:
    """Attribute one chunk record to its source document.

    A page is identified by its space + page id. Document attachments (O5) are
    separate index documents that keep their mother page's id, so they need the
    file name as well — without it two attachments on the same page would share
    a key. Records that carry neither stay unattributed and are never reused.
    """
    space_key = str(record.get("space_key") or "").strip()
    page_id = str(record.get("page_id") or "").strip()
    if str(record.get("source") or "") == "attachment":
        file_name = str(record.get("file_name") or "").strip()
        if not space_key or not file_name:
            return None
        return f"attachment:{space_key}:{page_id}:{file_name}"
    if not space_key or not page_id:
        return None
    return f"page:{space_key}:{page_id}"


def _shard_paths(config: EmbeddingsConfig, space_key: str) -> tuple[Path, Path]:
    """Compute the (faiss, json) path pair of one space shard.

    Example: index_dir=data, prefix=confluence, space_key=HR
        → data/confluence_HR.faiss + data/confluence_meta_HR.json
    """
    index_dir = Path(config.index_dir)
    prefix = config.index_prefix
    index_path = index_dir / f"{prefix}_{space_key}.faiss"
    meta_path = index_dir / f"{prefix}_meta_{space_key}.json"
    return index_path, meta_path


def images_for_chunk(
    chunk_text: str,
    images_by_name: dict[str, dict],
    max_images: int = DEFAULT_MAX_IMAGES_PER_CHUNK,
) -> list[dict]:
    """Map the C1 image markers inside one chunk to their media entries.

    Args:
        chunk_text: the chunk as it is embedded, markers included.
        images_by_name: ``{file_name: {media_id, mime, caption, width, height}}``
            for the document this chunk came from.
        max_images: cap from ``media.max_per_source``.

    Returns:
        Deduplicated ``images[]`` payload (contract C3) in marker order.
        Markers whose file name is unknown are silently skipped.
    """
    if not chunk_text or not images_by_name:
        return []

    # marker_key(), not a bare lower(): the marker inside the chunk carries
    # markdownify's escaping ("image\_1.png") while the lookup is keyed on the
    # real attachment name ("image_1.png"). Normalizing both sides is what
    # makes those two meet.
    by_key = {marker_key(name): entry for name, entry in images_by_name.items()}
    images: list[dict] = []
    seen: set[str] = set()

    for match in IMAGE_MARKER_RE.finditer(chunk_text):
        file_name = match.group("name").strip()
        entry = by_key.get(marker_key(file_name))
        if entry is None:
            continue
        media_id = entry.get("media_id") or ""
        if not media_id or media_id in seen:
            continue
        seen.add(media_id)
        images.append(
            {
                "media_id": media_id,
                "file_name": entry.get("file_name") or file_name,
                "mime": entry.get("mime") or "",
                "caption": entry.get("caption") or "",
                "width": entry.get("width"),
                "height": entry.get("height"),
                "attachment_id": entry.get("attachment_id") or "",
            }
        )
        if len(images) >= max_images:
            break

    return images


class IndexManager:
    """Manages a FAISS IndexFlatIP for ONE Confluence space."""

    def __init__(
        self,
        config: EmbeddingsConfig,
        space_key: str,
        max_images_per_chunk: int = DEFAULT_MAX_IMAGES_PER_CHUNK,
    ):
        if not space_key:
            raise ValueError("IndexManager requires a non-empty space_key")
        self.config = config
        self.space_key = space_key
        self.max_images_per_chunk = max_images_per_chunk
        self.index_path, self.meta_path = _shard_paths(config, space_key)
        # Resolved on first use — see the `embedder` property.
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

        Local sentence-transformers by default; the shared embedding-server
        only when `embeddings.service_for_rebuild` is on and the server is
        usable (opt-in, see get_corpus_embedder). Lazy on purpose:
        constructing an IndexManager must cost neither a model load nor an
        HTTP health probe, so embedding-free paths such as
        `polder-confluence-rebuild-index --migrate-metadata` touch neither. The decision
        itself is cached per process, not per shard.
        """
        if self._embedder is None:
            self._embedder = get_corpus_embedder(self.config)
        return self._embedder

    @embedder.setter
    def embedder(self, value: Any) -> None:
        """Injection point for tests that stub the encoder out."""
        self._embedder = value

    def _ensure_loaded(self):
        """Load index and metadata from disk if available."""
        if self._index is not None:
            return

        if self.index_path.exists():
            logger.info("[%s] Loading existing shard: %s", self.space_key, self.index_path)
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
                    self.space_key,
                    self._embedding_model,
                    self.config.model,
                )
            logger.info("[%s] Loaded shard (%d vectors)", self.space_key, self._index.ntotal)
        else:
            logger.info("[%s] Creating new empty shard", self.space_key)
            dim = self.embedder.dimension
            self._index = faiss.IndexFlatIP(dim)
            self._metadata = []
            self._metadata_format = SHARD_METADATA_FORMAT_VERSION

    def save(self):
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
            self.space_key,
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
            title = doc["title"]
            text = doc["text"]
            images_by_name = doc.get("_images_by_name") or {}
            context = DocumentContext.from_metadata(doc.get("_context"))
            base_meta = {
                k: v for k, v in (doc.get("metadata") or {}).items() if not str(k).startswith("_")
            }
            # Split, never truncate: `para[:chunk_max_chars]` used to drop the
            # tail of every long paragraph instead of making it a second chunk.
            paragraphs = chunk_paragraphs(
                text,
                self.config.chunk_max_chars,
                getattr(self.config, "chunk_overlap_chars", 0) or 0,
                getattr(self.config, "chunk_pack_chars", 0) or 0,
            )
            doc_key = doc_key_for_record(base_meta)

            # The labels go into the header of EVERY chunk, not into a chunk of
            # their own. A chunk holding only the label line does score higher,
            # but it hands the LLM a snippet without a single process step:
            # winning retrieval with an empty answer is no win. Ancestors stay
            # out of the text on purpose: in testing they diluted the labels
            # and lowered the target page's score.
            header = f"### {title}"
            label_line = context.header_line()
            if label_line:
                header = f"{header}\n{label_line}"
            context_meta = context.as_metadata()

            for i, para in enumerate(paragraphs):
                chunk_text = f"{header}\n\n{para}"
                chunks.append(chunk_text)
                meta = {
                    **base_meta,
                    "title": title,
                    "chunk_index": i,
                    "chunk": chunk_text,
                }
                if doc_key:
                    meta["doc_key"] = doc_key
                if context_meta:
                    meta[CONTEXT_FIELD] = context_meta
                images = images_for_chunk(
                    chunk_text,
                    images_by_name,
                    self.max_images_per_chunk,
                )
                if images:
                    meta["images"] = images
                chunk_meta.append(meta)
                doc_keys.append(doc_key)

        return chunks, chunk_meta, doc_keys

    def add_documents(self, documents: list[dict]) -> RebuildStats:
        """Chunk, embed, and add documents to the index.

        Each document should have:
            - 'title': str
            - 'text': str
            - 'metadata': dict (extra fields stored alongside the vector)
            - '_images_by_name': optional {file_name: {media_id, mime, caption,
              width, height}} used to resolve the C1 markers inside each chunk
              into an `images` list. Underscore-prefixed keys are internal and
              are never persisted into the shard metadata (contract C4).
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
        pool: Any,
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
            self.space_key,
            len(chunks),
            n_documents,
            stats.as_log_fragment(),
        )
        self.last_rebuild_stats = stats
        return stats

    def add_documents_incremental(self, documents: list[dict]) -> int:
        """Append-only: add documents without wiping the shard."""
        self._ensure_loaded()
        before = self._index.ntotal
        self.add_documents(documents)
        added = self._index.ntotal - before
        logger.info(
            "[%s] Incremental: +%d vectors (total %d)", self.space_key, added, self._index.ntotal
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

    def _reuse_pool(self) -> tuple[Any, str | None]:
        """Build the reuse pool from the shard currently on disk.

        Returns None when reuse is not provably safe; the reason is logged so
        an operator can see why a rebuild fell back to a full embed.
        """
        try:
            self._ensure_loaded()
        except Exception as exc:  # a corrupt shard must not abort the rebuild
            logger.warning(
                "[%s] Existing shard unreadable (%s): everything is embedded again",
                self.space_key,
                exc,
            )
            self._index = faiss.IndexFlatIP(self.embedder.dimension)
            self._metadata = []
            self._metadata_format = SHARD_METADATA_FORMAT_VERSION
            return None, f"existing shard unreadable: {exc}"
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
                "[%s] No vector reuse possible: %s: everything is embedded again",
                self.space_key,
                reason,
            )
        elif pool.unattributed_records:
            logger.warning(
                "[%s] %d of the %d metadata records cannot be attributed to a "
                "document: those documents are embedded again",
                self.space_key,
                pool.unattributed_records,
                len(self._metadata),
            )
        return pool, reason

    def rebuild_from(self, documents: list[dict], *, reuse: bool = True) -> int:
        """Rebuild this shard, reusing every unchanged vector.

        An IndexFlat stores its vectors verbatim, so every chunk whose document
        key and text are unchanged is read back out of the previous shard with
        ``reconstruct`` instead of being embedded again. Only the
        chunks of changed or new documents cost model time.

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
            self.space_key,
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
            for a, b in zip(shard_meta.records, records, strict=False)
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
        """Search with a pre-embedded query vector."""
        self._ensure_loaded()
        if self._index.ntotal == 0:
            return []

        dists, idxs = self._index.search(q_emb, min(k, self._index.ntotal))
        results = []
        for score, idx in zip(dists[0], idxs[0], strict=False):
            if idx < 0 or idx >= len(self._metadata):
                continue
            results.append({**self._metadata[idx], "score": float(score)})
        return results

    def search(self, query: str, k: int = 5) -> list[dict]:
        """Search this shard for the most relevant chunks."""
        self._ensure_loaded()
        if self._index.ntotal == 0:
            return []
        q_emb = self.embedder.embed([query])
        return self.search_with_embedded_query(q_emb, k)

    @property
    def total_vectors(self) -> int:
        self._ensure_loaded()
        return self._index.ntotal
