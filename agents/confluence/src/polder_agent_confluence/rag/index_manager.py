"""FAISS index manager: the per-space sharded variant for Confluence.

Every Confluence space gets its own FAISS shard:

    data/confluence_HR.faiss     + confluence_meta_HR.json
    data/confluence_IT.faiss     + confluence_meta_IT.json
    ...

Rebuilds are reconstruct-based: `rebuild_from` reads the vector of every unchanged chunk
straight back out of the existing shard and only embeds the chunks of documents whose text
actually changed. Every record carries an explicit `doc_key` (space + page, or space + page +
file name for attachments), so attribution is a lookup instead of an assumption.

A chunk starts with a short header, which is embedded and stored with it: the page title, a
``Labels:`` line, and a ``Section:`` line with the headings above the chunk (#462).
``embeddings.chunk_context: false`` leaves the last one out.

Loading, saving, rebuilding, searching, and the keyword index next to each shard
(``{prefix}_kw_{space_key}.sqlite``, #478) are shared with the other agents: see
:mod:`polder_sdk.shard_index`.
"""

import logging
from collections.abc import Callable
from typing import Any, ClassVar

# Not used here (polder_sdk.shard_index imports it inside its functions), but kept: the server
# then loads faiss when it starts, not during its first question, and always before torch.
import faiss  # noqa: F401

from polder_agent_confluence.config import EmbeddingsConfig
from polder_agent_confluence.processor.content_extractor import IMAGE_MARKER_RE, marker_key
from polder_agent_confluence.rag.embedder import get_corpus_embedder
from polder_sdk.document_context import CONTEXT_FIELD, DocumentContext
from polder_sdk.shard_index import ShardIndex, shard_paths
from polder_sdk.structure_chunks import (
    CHUNK_CONTEXT_FIELD,
    CHUNK_REPEATED_FIELD,
    chunk_with_paths,
    context_lines,
)

logger = logging.getLogger("confluence.rag.index")

# Contract C2 default; overridden per IndexManager from config media.max_per_source.
DEFAULT_MAX_IMAGES_PER_CHUNK: int = 4

# Sources whose text is not Markdown: a "#" in the text of a PDF is no heading.
_PLAIN_TEXT_SOURCES = frozenset({"attachment", "local_file", "pdf_export"})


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


# The name the rest of the agent uses for the shared path helper.
_shard_paths = shard_paths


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


class IndexManager(ShardIndex):
    """Manages a FAISS IndexFlatIP for ONE Confluence space.

    A document is ``{'title': str, 'text': str, 'metadata': dict}``, where ``metadata`` is stored
    alongside every vector. Two optional keys steer the build and never reach the shard, like any
    underscore-prefixed metadata key (contract C4): ``_images_by_name``, ``{file_name: {media_id,
    mime, caption, width, height}}``, resolves the C1 markers inside each chunk into its
    ``images`` list, and ``_context`` holds the page's labels and ancestors.
    """

    unit_label: ClassVar[str] = "space_key"
    logger: ClassVar[logging.Logger] = logger
    config: EmbeddingsConfig

    def __init__(
        self,
        config: EmbeddingsConfig,
        space_key: str,
        max_images_per_chunk: int = DEFAULT_MAX_IMAGES_PER_CHUNK,
        hybrid: bool = True,
    ):
        """``hybrid`` is ``search.hybrid.enabled``: off, ``save()`` writes no keyword index."""
        super().__init__(config, space_key, hybrid=hybrid)
        self.space_key = space_key
        self.max_images_per_chunk = max_images_per_chunk

    @staticmethod
    def doc_key_for_record(record: dict) -> str | None:
        """See the module function of the same name."""
        return doc_key_for_record(record)

    def _create_embedder(self) -> Any:
        return get_corpus_embedder(self.config)

    def _build_chunks(
        self,
        documents: list[dict],
    ) -> tuple[list[str], list[dict], list[str | None]]:
        """Turn documents into (chunk texts, chunk records, document keys).

        The three lists stay index-aligned so vectors and metadata can never
        drift apart.
        """
        with_context = getattr(self.config, "chunk_context", True)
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
            # The labels go into the header of EVERY chunk, not into a chunk of
            # their own. A chunk holding only the label line does score higher,
            # but it hands the LLM a snippet without a single process step:
            # winning retrieval with an empty answer is no win. Ancestors stay
            # out of the text on purpose: in testing they diluted the labels
            # and lowered the target page's score.
            label_line = context.header_line()
            context_meta = context.as_metadata()

            def under_title(path: str, label_line: str = label_line) -> str:
                section = context_lines(path) if with_context else ""
                return "\n".join(line for line in (label_line, section) if line)

            def header(
                path: str, title: str = title, under: Callable[[str], str] = under_title
            ) -> str:
                return "\n".join(x for x in (f"### {title}", under(path)) if x) + "\n\n"

            def header_chars(path: str, header: Callable[[str], str] = header) -> int:
                return len(header(path))

            # Split, never truncate: `para[:chunk_max_chars]` used to drop the
            # tail of every long paragraph instead of making it a second chunk. A Mermaid
            # diagram stays in one chunk, and a chunk ends at a heading (#462).
            markdown = base_meta.get("source") not in _PLAIN_TEXT_SOURCES
            pieces = chunk_with_paths(
                # The blank line: a page that starts with a horizontal rule has no front matter.
                f"\n{text}" if markdown else text,
                "md" if markdown else "",
                self.config.chunk_max_chars,
                getattr(self.config, "chunk_overlap_chars", 0) or 0,
                getattr(self.config, "chunk_pack_chars", 0) or 0,
                getattr(self.config, "chunk_diagram_max_chars", 0) or 0,
                header_chars=header_chars,
            )
            doc_key = doc_key_for_record(base_meta)

            for i, (para, path, repeated) in enumerate(pieces):
                chunk_context = under_title(path)
                chunk_text = header(path) + para
                chunks.append(chunk_text)
                meta = {
                    **base_meta,
                    "title": title,
                    "chunk_index": i,
                    "chunk": chunk_text,
                }
                if doc_key:
                    meta["doc_key"] = doc_key
                if chunk_context:
                    meta[CHUNK_CONTEXT_FIELD] = chunk_context
                if repeated:
                    meta[CHUNK_REPEATED_FIELD] = repeated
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
