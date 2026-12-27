"""FAISS index manager — per-DOMAIN sharded variant for the filesystem agent.

Each domain gets its own FAISS shard:

    data/fsdocs_finance.faiss  + fsdocs_meta_finance.json
    data/fsdocs_hr.faiss       + fsdocs_meta_hr.json
    ...

Metadata (de)serialization goes through the shared polder_sdk.metadata (JSON,
numpy-aware) instead of an inline re-implementation.

Chunks carry an optional ``images`` list: add_documents scans each chunk for
the ``[image: name — …]`` image markers the parsers wrote into full_text
and resolves those names against the document's ``_images_by_name`` map. The
mapping is marker-based on purpose — a document-level fallback would attach
every screenshot in a 60-page manual to every one of its chunks.

Rebuilds are reconstruct-based: ``rebuild_from`` reads the vectors of every
unchanged chunk straight out of the previous shard and only embeds the chunks
of documents whose text actually changed. Each record carries an explicit
``doc_key`` (the file's abspath) so that attribution is a lookup rather than an
assumption.

Loading, saving, rebuilding, searching, and the keyword index next to each shard
(``{prefix}_kw_{domain}.sqlite``, #296) are shared with the other agents: see
:mod:`polder_sdk.shard_index`.
"""

import logging
import re
from collections.abc import Callable
from typing import Any, ClassVar

# Not used here (polder_sdk.shard_index imports it inside its functions), but kept: the server
# then loads faiss when it starts, not during its first question, and always before torch.
import faiss  # noqa: F401
from tqdm import tqdm  # type: ignore[import-untyped, unused-ignore]

from polder_agent_filesystem.config import EmbeddingsConfig
from polder_agent_filesystem.rag.embedder import get_corpus_embedder
from polder_sdk.diagram_chunks import chunk_text as chunk_document
from polder_sdk.shard_index import ShardIndex, keyword_path, shard_paths

logger = logging.getLogger("filesystem.rag.index")

# Image marker: "[image: <name>.png — <first 200 characters of OCR>]".
# The OCR half is optional (no Tesseract, or an image without readable text).
# The marker keyword is written by the parsers (processor/parser_registry.py)
# and is part of the stored full_text format, so it must match them exactly.
_IMAGE_MARKER_RE = re.compile(r"\[image: (?P<name>[^\n\]]+?)(?: — [^\]]*)?\]")

# Fallback cap when no media config is threaded in (search-side IndexManagers
# never add documents); rebuild_index.py passes media.max_per_source.
_DEFAULT_MAX_IMAGES_PER_CHUNK = 4


def _public_metadata(metadata: dict) -> dict:
    """Drop build-time keys: '_'-prefixed fields never reach a shard."""
    return {k: v for k, v in metadata.items() if not k.startswith("_")}


def doc_key_for_record(record: dict) -> str | None:
    """Attribute one chunk record to its source file.

    The absolute path is this agent's document identity: the database keys
    files on it and it survives a re-parse unchanged. Records without one
    (hand-written fixtures, pre-abspath shards) stay unattributed and are
    therefore never reused.
    """
    abspath = str(record.get("abspath") or "").strip()
    return f"file:{abspath}" if abspath else None


def _images_for_chunk(text: str, images_by_name: dict, cap: int) -> list[dict]:
    """Resolve the image markers in one chunk to its image descriptors (deduped)."""
    out: list[dict] = []
    seen: set[str] = set()
    for match in _IMAGE_MARKER_RE.finditer(text):
        info = images_by_name.get(match.group("name").strip())
        if not info:
            continue
        media_id = info.get("media_id", "")
        if media_id in seen:
            continue
        seen.add(media_id)
        out.append(info)
        if len(out) >= cap:
            break
    return out


# The names the rest of the agent uses for the shared path helpers.
_shard_paths = shard_paths
_keyword_path = keyword_path


class IndexManager(ShardIndex):
    """Manages a FAISS IndexFlatIP for ONE domain."""

    unit_label: ClassVar[str] = "domain"
    logger: ClassVar[logging.Logger] = logger
    config: EmbeddingsConfig

    def __init__(
        self,
        config: EmbeddingsConfig,
        domain: str,
        max_images_per_chunk: int = _DEFAULT_MAX_IMAGES_PER_CHUNK,
        doc_key_fn: Callable[[dict], str | None] = doc_key_for_record,
        hybrid: bool = True,
    ):
        """``doc_key_fn`` attributes a chunk record to its document for vector reuse.

        The default keys on the file's abspath; a project shard keys on its document id
        (projects/ingest.py), because its records carry no path. ``hybrid`` is
        ``search.hybrid.enabled``: off, ``save()`` writes no keyword index (and removes one
        left from before), so the files on disk are what they were before #296.
        """
        super().__init__(config, domain, doc_key_fn=doc_key_fn, hybrid=hybrid)
        self.domain = domain
        self.max_images_per_chunk = max(0, max_images_per_chunk)

    @staticmethod
    def doc_key_for_record(record: dict) -> str | None:
        """See the module function of the same name; ``doc_key_fn`` replaces it for reuse."""
        return doc_key_for_record(record)

    def _create_embedder(self) -> Any:
        return get_corpus_embedder(self.config)

    def _progress_bar(self, total: int) -> Any:
        # disable=None: live bar on a TTY, silent when piped — piped runs get
        # the periodic ETA log lines instead.
        return tqdm(
            total=total,
            desc=f"[{self.domain}] embedding",
            unit="chunk",
            mininterval=1.0,
            disable=None,
        )

    def _build_chunks(
        self,
        documents: list[dict],
    ) -> tuple[list[str], list[dict], list[str | None]]:
        """Turn documents into (chunk texts, chunk records, document keys).

        The three lists stay index-aligned; every later step permutes them
        together so vectors and metadata can never drift apart.

        Each document: {'title': str, 'text': str, 'metadata': dict} plus an
        optional build-time '_images_by_name' map that turns the
        image markers inside a chunk into that chunk's ``images`` metadata.
        Underscore-prefixed keys never reach the shard.
        """
        chunks: list[str] = []
        chunk_meta: list[dict] = []
        doc_keys: list[str | None] = []

        for doc in documents:
            title = doc["title"]
            text = doc["text"]
            base_meta = _public_metadata(doc.get("metadata", {}))
            images_by_name = doc.get("_images_by_name") or {}
            # Split, don't truncate: `para[:max_chars]` used to drop the tail
            # of every long paragraph instead of making it a second chunk. A
            # Mermaid diagram stays in one chunk (diagram_chunks, #362).
            paragraphs = chunk_document(
                text,
                self.config.chunk_max_chars,
                getattr(self.config, "chunk_overlap_chars", 0) or 0,
                getattr(self.config, "chunk_pack_chars", 0) or 0,
                getattr(self.config, "chunk_diagram_max_chars", 0) or 0,
            )
            doc_key = self.doc_key_fn(base_meta)
            for i, para in enumerate(paragraphs):
                # Without a title (project uploads: the agent never sees display names)
                # the chunk is the paragraph alone, not an empty heading.
                chunk_text = f"### {title}\n\n{para}" if title else para
                meta = {
                    **base_meta,
                    "title": title,
                    "chunk_index": i,
                    "chunk": chunk_text,
                }
                if doc_key:
                    meta["doc_key"] = doc_key
                if images_by_name and self.max_images_per_chunk:
                    images = _images_for_chunk(para, images_by_name, self.max_images_per_chunk)
                    if images:
                        meta["images"] = images
                chunks.append(chunk_text)
                chunk_meta.append(meta)
                doc_keys.append(doc_key)

        # Length-sort so each batch pads to a similar ceiling instead of the
        # longest chunk in an arbitrary mix — a large CPU-time win when
        # paragraph lengths vary. Per-text embeddings are unaffected; FAISS
        # insertion order carries no meaning (chunk/meta stay paired).
        order = sorted(range(len(chunks)), key=lambda i: len(chunks[i]))
        return (
            [chunks[i] for i in order],
            [chunk_meta[i] for i in order],
            [doc_keys[i] for i in order],
        )
