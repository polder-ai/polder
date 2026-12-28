"""Tests for the C4 chunk → images[] mapping in the index manager.

The embedder and the FAISS index are stubbed out: no model is loaded and no
shard is written, so the test stays offline and fast.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np

from polder_agent_confluence.config import EmbeddingsConfig
from polder_agent_confluence.rag.index_manager import IndexManager, images_for_chunk

_MEDIA_A = "a" * 64
_MEDIA_B = "b" * 64
_MEDIA_C = "c" * 64


def _entry(media_id: str, file_name: str) -> dict:
    return {
        "media_id": media_id,
        "file_name": file_name,
        "mime": "image/png",
        "caption": "",
        "width": 800,
        "height": 600,
    }


class _FakeIndex:
    """Minimal stand-in for faiss.IndexFlatIP."""

    def __init__(self) -> None:
        self.ntotal = 0

    def add(self, embeddings) -> None:
        self.ntotal += len(embeddings)


class _FakeEmbedder:
    dimension = 4

    def embed(self, texts: list[str], **_kwargs: object) -> np.ndarray:
        return np.zeros((len(texts), self.dimension), dtype="float32")


def _manager(tmp_path: Path, max_images: int = 4) -> IndexManager:
    config = EmbeddingsConfig(index_dir=str(tmp_path), chunk_max_chars=2000)
    mgr = IndexManager(config, space_key="HANDBOOK", max_images_per_chunk=max_images)
    mgr.embedder = _FakeEmbedder()
    # Pre-seeding _index short-circuits _ensure_loaded(), which would otherwise
    # ask the real embedder for its dimension and load bge-m3.
    mgr._index = _FakeIndex()
    mgr._metadata = []
    return mgr


def test_images_for_chunk_maps_markers_in_order() -> None:
    chunk = "### T\n\nStep 1 [image: a.png — OCR] and [image: b.png]"
    images = images_for_chunk(
        chunk, {"a.png": _entry(_MEDIA_A, "a.png"), "b.png": _entry(_MEDIA_B, "b.png")}
    )
    assert [i["media_id"] for i in images] == [_MEDIA_A, _MEDIA_B]
    assert images[0]["file_name"] == "a.png"
    assert images[0]["mime"] == "image/png"
    assert images[0]["width"] == 800


def test_images_for_chunk_dedupes_and_skips_unknown_names() -> None:
    chunk = "[image: a.png] [image: a.png — once more] [image: gone.png]"
    images = images_for_chunk(chunk, {"a.png": _entry(_MEDIA_A, "a.png")})
    assert [i["media_id"] for i in images] == [_MEDIA_A]


def test_images_for_chunk_respects_the_cap() -> None:
    lookup = {f"{n}.png": _entry(str(n) * 64, f"{n}.png") for n in "abc"}
    chunk = " ".join(f"[image: {n}.png]" for n in "abc")
    assert len(images_for_chunk(chunk, lookup, max_images=2)) == 2


def test_images_for_chunk_matches_markdown_escaped_names() -> None:
    """A real Confluence name survives markdownify's escaping.

    Markers are injected before the HTML→markdown conversion, so every
    markdown-special character in the file name comes back escaped. The
    attachments table keeps the unescaped name; the lookup has to bridge that
    or every screenshot whose name contains an underscore is dropped — which
    is exactly what happened to 59% of the corpus.
    """
    real = "image2025-11-28_13-46-54.png"
    escaped = r"image2025-11-28\_13-46-54.png"
    images = images_for_chunk(f"### T\n\n[image: {escaped} — OCR]", {real: _entry(_MEDIA_A, real)})
    assert [i["media_id"] for i in images] == [_MEDIA_A]
    # The payload carries the real name, never the escaped spelling: the UI
    # builds its ?preview= deeplink from it.
    assert images[0]["file_name"] == real


def test_extract_page_text_marker_survives_markdownify() -> None:
    """End-to-end guard on the escaping: extractor out → matcher in."""
    from polder_agent_confluence.processor.content_extractor import extract_page_text

    real = "schema_v2_final.png"
    html = f'<p>See here:</p><p><ac:image><ri:attachment ri:filename="{real}"/></ac:image></p>'
    text = extract_page_text(html, {real: {"media_id": _MEDIA_B, "ocr_excerpt": "Step 1"}})
    assert "[image:" in text
    images = images_for_chunk(text, {real: _entry(_MEDIA_B, real)})
    assert [i["media_id"] for i in images] == [_MEDIA_B]


def test_images_for_chunk_handles_empty_input() -> None:
    assert images_for_chunk("", {"a.png": _entry(_MEDIA_A, "a.png")}) == []
    assert images_for_chunk("[image: a.png]", {}) == []


def test_add_documents_attaches_images_per_chunk(tmp_path: Path) -> None:
    mgr = _manager(tmp_path)
    mgr.add_documents(
        [
            {
                "title": "Signature",
                "text": (
                    "First paragraph with [image: a.png — Mail client].\n\n"
                    "Second paragraph without an image.\n\n"
                    "Third paragraph with [image: b.png]."
                ),
                "metadata": {"space_key": "HANDBOOK", "page_id": "12345", "source": "zip"},
                "_images_by_name": {
                    "a.png": _entry(_MEDIA_A, "a.png"),
                    "b.png": _entry(_MEDIA_B, "b.png"),
                    "c.png": _entry(_MEDIA_C, "c.png"),
                },
            }
        ]
    )

    metas = mgr._metadata
    assert len(metas) == 3
    assert [m["media_id"] for m in metas[0]["images"]] == [_MEDIA_A]
    assert "images" not in metas[1]  # no marker → no images key
    assert [m["media_id"] for m in metas[2]["images"]] == [_MEDIA_B]
    # c.png was never referenced in the text, so it never reaches a chunk.
    assert all(_MEDIA_C not in [i["media_id"] for i in m.get("images", [])] for m in metas)


def test_add_documents_never_persists_underscore_keys(tmp_path: Path) -> None:
    mgr = _manager(tmp_path)
    mgr.add_documents(
        [
            {
                "title": "Signature",
                "text": "Paragraph with [image: a.png].",
                "metadata": {"space_key": "HANDBOOK", "page_id": "12345", "_secret": "nope"},
                "_images_by_name": {"a.png": _entry(_MEDIA_A, "a.png")},
            }
        ]
    )

    meta = mgr._metadata[0]
    assert not [k for k in meta if k.startswith("_")]
    assert "_images_by_name" not in meta
    assert meta["space_key"] == "HANDBOOK"


def test_add_documents_without_images_keeps_previous_shape(tmp_path: Path) -> None:
    mgr = _manager(tmp_path)
    mgr.add_documents(
        [
            {
                "title": "No pictures",
                "text": "Text only.",
                "metadata": {"space_key": "HANDBOOK", "page_id": "9", "url": "", "source": "zip"},
            }
        ]
    )
    meta = mgr._metadata[0]
    assert "images" not in meta
    assert meta["chunk"] == "### No pictures\n\nText only."
    assert meta["chunk_index"] == 0
