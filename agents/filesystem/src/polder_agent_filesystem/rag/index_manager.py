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

A chunk starts with a short header, which is embedded and stored with it: the file name, a
``Section:`` line with the headings above the chunk, and a ``Date:`` line with the file's
modification date (#297). ``embeddings.chunk_context: false`` leaves the last two out.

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
from polder_sdk.shard_index import ShardIndex, keyword_path, shard_paths
from polder_sdk.structure_chunks import (
    CHUNK_CONTEXT_FIELD,
    CHUNK_REPEATED_FIELD,
    chunk_with_paths,
    context_lines,
)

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
        Underscore-prefixed keys never reach the shard. ``metadata['extension']`` decides what
        is a heading (polder_sdk.structure_chunks), and ``metadata['modified_at']`` is the date
        in the header; a project document has none.
        """
        with_context = getattr(self.config, "chunk_context", True)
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
            # Mermaid diagram stays in one chunk (#362), and a long table is cut between
            # its rows (#297).
            date = str(base_meta.get("modified_at") or "")

            def header(path: str, title: str = title, date: str = date) -> str:
                # Without a title (project uploads: the agent never sees display names)
                # there is no heading line, rather than an empty one.
                context = context_lines(path, date) if with_context else ""
                lines = "\n".join(x for x in (f"### {title}" if title else "", context) if x)
                return f"{lines}\n\n" if lines else ""

            def header_chars(path: str, header: Callable[[str], str] = header) -> int:
                return len(header(path))

            pieces = chunk_with_paths(
                text,
                str(base_meta.get("extension") or ""),
                self.config.chunk_max_chars,
                getattr(self.config, "chunk_overlap_chars", 0) or 0,
                getattr(self.config, "chunk_pack_chars", 0) or 0,
                getattr(self.config, "chunk_diagram_max_chars", 0) or 0,
                header_chars=header_chars,
            )
            doc_key = self.doc_key_fn(base_meta)
            for i, (para, path, repeated) in enumerate(pieces):
                context = context_lines(path, date) if with_context else ""
                chunk_text = header(path) + para
                meta = {
                    **base_meta,
                    "title": title,
                    "chunk_index": i,
                    "chunk": chunk_text,
                }
                if context:
                    meta[CHUNK_CONTEXT_FIELD] = context
                if repeated:
                    meta[CHUNK_REPEATED_FIELD] = repeated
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
