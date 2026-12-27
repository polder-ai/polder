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

Loading, saving, rebuilding, searching, and the keyword index next to each shard
(``{prefix}_kw_{project_key}.sqlite``, #478) are shared with the other agents: see
:mod:`polder_sdk.shard_index`.
"""

from __future__ import annotations

import logging
from typing import Any, ClassVar

# Not used here (polder_sdk.shard_index imports it inside its functions), but kept: the server
# then loads faiss when it starts, not during its first question, and always before torch.
import faiss  # noqa: F401

from polder_agent_jira.config import EmbeddingsConfig, MediaConfig
from polder_agent_jira.processor.chunker import chunk_text
from polder_agent_jira.rag.embedder import get_corpus_embedder
from polder_sdk.shard_index import ShardIndex, shard_paths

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


# The name the rest of the agent uses for the shared path helper.
_shard_paths = shard_paths


class IndexManager(ShardIndex):
    """Manages a FAISS IndexFlatIP for ONE Jira project.

    A document is ``{'issue_key': 'PROJ-123', 'summary': str, 'text': str, 'metadata': dict}``:
    ``text`` is the composed full text, ``metadata`` (status, updated, project_key, ...) is stored
    alongside every vector. The optional key ``_images_by_name`` becomes an ``images`` list on
    every chunk of the issue and is itself never written to the shard.
    """

    unit_label: ClassVar[str] = "project_key"
    logger: ClassVar[logging.Logger] = logger
    config: EmbeddingsConfig

    def __init__(
        self,
        config: EmbeddingsConfig,
        project_key: str,
        max_images_per_chunk: int | None = None,
        hybrid: bool = True,
    ):
        """``hybrid`` is ``search.hybrid.enabled``: off, ``save()`` writes no keyword index."""
        super().__init__(config, project_key, hybrid=hybrid)
        self.project_key = project_key
        # Cap comes from media.max_per_source; readers (search.py) use the
        # config default because they only consume persisted metadata.
        self.max_images_per_chunk = (
            MediaConfig.max_per_source if max_images_per_chunk is None else max_images_per_chunk
        )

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
                diagram_max_chars=self.config.chunk_diagram_max_chars,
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
