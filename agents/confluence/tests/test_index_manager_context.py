"""Document context in the chunks.

Two design choices are pinned down here, both based on measurements:

* the label line goes into the header of *every* chunk, not into a chunk of its own. A
  label-only chunk scored higher, but delivers a snippet without process steps: it wins the
  retrieval and loses the answer;
* ancestors stay out of the text. With the breadcrumb added, the target page's score dropped.

The embedder and FAISS are stubbed; no model is loaded and no shard is written.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np

from polder_agent_confluence.config import EmbeddingsConfig
from polder_agent_confluence.rag.index_manager import IndexManager
from polder_sdk.document_context import CONTEXT_FIELD, DocumentContext

_CONTEXT = DocumentContext(
    labels=["mailclient", "signature"], ancestors=["Main menu", "FAQ", "Mail client"]
)


class _FakeIndex:
    def __init__(self) -> None:
        self.ntotal = 0

    def add(self, embeddings) -> None:
        self.ntotal += len(embeddings)


class _FakeEmbedder:
    dimension = 4

    def embed(self, texts: list[str], **_kwargs: object) -> np.ndarray:
        return np.zeros((len(texts), self.dimension), dtype="float32")


def _manager(tmp_path: Path) -> IndexManager:
    mgr = IndexManager(
        EmbeddingsConfig(index_dir=str(tmp_path), chunk_max_chars=2000), space_key="HANDBOOK"
    )
    mgr.embedder = _FakeEmbedder()
    mgr._index = _FakeIndex()
    mgr._metadata = []
    return mgr


def _doc(context: dict | None, text: str = "Paragraph one.\n\nParagraph two.") -> dict:
    doc = {
        "title": "Create a signature",
        "text": text,
        "metadata": {"space_key": "HANDBOOK", "page_id": "10001"},
    }
    if context is not None:
        doc["_context"] = context
    return doc


def test_every_chunk_carries_the_label_line(tmp_path: Path) -> None:
    mgr = _manager(tmp_path)
    mgr.add_documents([_doc(_CONTEXT.as_metadata())])
    assert len(mgr._metadata) == 2
    for record in mgr._metadata:
        assert record["chunk"].startswith(
            "### Create a signature\nLabels: mailclient, signature\n\n"
        )


def test_the_chunk_still_carries_its_content(tmp_path: Path) -> None:
    """The whole reason the labels do not get a chunk of their own."""
    mgr = _manager(tmp_path)
    mgr.add_documents([_doc(_CONTEXT.as_metadata())])
    assert "Paragraph one." in mgr._metadata[0]["chunk"]
    assert "Paragraph two." in mgr._metadata[1]["chunk"]


def test_ancestors_stay_out_of_the_chunk_text(tmp_path: Path) -> None:
    """A breadcrumb in the text diluted the labels and lowered the score."""
    mgr = _manager(tmp_path)
    mgr.add_documents([_doc(_CONTEXT.as_metadata())])
    chunk = mgr._metadata[0]["chunk"]
    assert "Main menu" not in chunk
    assert "FAQ" not in chunk


def test_the_context_block_holds_both(tmp_path: Path) -> None:
    mgr = _manager(tmp_path)
    mgr.add_documents([_doc(_CONTEXT.as_metadata())])
    stored = DocumentContext.from_metadata(mgr._metadata[0][CONTEXT_FIELD])
    assert stored == _CONTEXT


def test_a_page_without_context_is_unchanged(tmp_path: Path) -> None:
    """No labels means byte-identical chunks, and therefore vector reuse."""
    mgr = _manager(tmp_path)
    mgr.add_documents([_doc(None)])
    assert mgr._metadata[0]["chunk"].startswith("### Create a signature\n\n")
    assert CONTEXT_FIELD not in mgr._metadata[0]


def test_ancestors_alone_do_not_touch_the_text(tmp_path: Path) -> None:
    mgr = _manager(tmp_path)
    mgr.add_documents([_doc(DocumentContext(ancestors=["Mail client"]).as_metadata())])
    assert mgr._metadata[0]["chunk"].startswith("### Create a signature\n\n")
    # ... but the metadata DOES carry them, so the ranking can weigh them.
    assert DocumentContext.from_metadata(mgr._metadata[0][CONTEXT_FIELD]).ancestors == (
        "Mail client",
    )


def test_the_snippet_strips_the_label_line(tmp_path: Path) -> None:
    """The UI shows the content, not our header, and not the label line either."""
    from polder_agent_confluence.rag.synthesize import _build_sources_payload

    mgr = _manager(tmp_path)
    mgr.add_documents([_doc(_CONTEXT.as_metadata())])
    payload = _build_sources_payload([dict(mgr._metadata[0], score=0.9)])
    assert payload[0]["snippet"].startswith("Paragraph one.")
    assert "Labels:" not in payload[0]["snippet"]
    assert payload[0]["context"]["labels"] == ["mailclient", "signature"]
