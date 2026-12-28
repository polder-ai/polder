"""Tests for the per-domain shard-aware IndexManager.

The real SentenceTransformer is replaced with a deterministic hash-based
fake so tests never load bge-m3. Shard paths come from this agent's
index_dir/index_prefix config shape instead of direct path fields.
"""

import numpy as np
import pytest

from polder_agent_filesystem.config import EmbeddingsConfig
from polder_agent_filesystem.rag import embedder as embedder_module
from polder_agent_filesystem.rag import index_manager as index_manager_module
from polder_agent_filesystem.rag.index_manager import IndexManager, _shard_paths
from polder_sdk import shard_index
from polder_sdk.shard_files import ShardPairError


class _FakeModel:
    """Mini stub standing in for sentence_transformers.SentenceTransformer."""

    def __init__(self, dim: int = 8):
        self._dim = dim

    def get_sentence_embedding_dimension(self):
        return self._dim

    def encode(self, texts, **kwargs):
        # Deterministic: hash of text -> vector. Not semantic, but unique
        # per chunk and enough to tell search results apart.
        out = np.zeros((len(texts), self._dim), dtype="float32")
        for i, t in enumerate(texts):
            h = hash(t)
            for j in range(self._dim):
                out[i, j] = ((h >> (j * 4)) & 0xF) / 15.0
            n = np.linalg.norm(out[i])
            if n > 0:
                out[i] /= n
        return out


@pytest.fixture(autouse=True)
def patch_shared_model(monkeypatch):
    """Replace the embedder's shared-model singleton with the fake for every test."""
    fake = _FakeModel(dim=8)
    monkeypatch.setattr(embedder_module, "_shared_models", {})
    monkeypatch.setattr(embedder_module, "_get_shared_model", lambda config: (fake, "cpu"))


@pytest.fixture
def tmp_config(tmp_path):
    return EmbeddingsConfig(
        model="fake-bge-m3",
        device="cpu",
        max_seq_length=128,
        batch_size=4,
        chunk_max_chars=500,
        chunk_overlap_chars=0,
        index_dir=str(tmp_path),
        index_prefix="fsdocs",
    )


def _doc(title: str, text: str, **extra_meta) -> dict:
    return {
        "title": title,
        "text": text,
        "metadata": {"domain": "general", "relpath": title, **extra_meta},
    }


# --- path derivation ---


def test_shard_paths_derived_from_config(tmp_config, tmp_path):
    idx, meta = _shard_paths(tmp_config, "general")
    assert idx == tmp_path / "fsdocs_general.faiss"
    assert meta == tmp_path / "fsdocs_meta_general.json"


def test_shard_paths_unique_per_domain(tmp_config):
    a, _ = _shard_paths(tmp_config, "general")
    b, _ = _shard_paths(tmp_config, "hr")
    assert a != b


# --- IndexManager init ---


def test_index_manager_requires_domain(tmp_config):
    with pytest.raises(ValueError, match="non-empty domain"):
        IndexManager(tmp_config, domain="")


def test_index_manager_creates_empty_shard(tmp_config):
    mgr = IndexManager(tmp_config, domain="general")
    assert mgr.total_vectors == 0


# --- add_documents_incremental ---


def test_incremental_append_adds_chunks(tmp_config):
    mgr = IndexManager(tmp_config, domain="general")
    mgr.add_documents_incremental([_doc("Doc A", "First paragraph.\n\nSecond paragraph.")])
    assert mgr.total_vectors == 2


def test_incremental_append_persists_after_save_and_reload(tmp_config):
    mgr = IndexManager(tmp_config, domain="general")
    mgr.add_documents_incremental([_doc("A", "para1\n\npara2")])
    mgr.save()
    assert mgr.total_vectors == 2

    mgr2 = IndexManager(tmp_config, domain="general")
    assert mgr2.total_vectors == 2


def test_incremental_grows_existing_shard(tmp_config):
    mgr = IndexManager(tmp_config, domain="general")
    mgr.add_documents_incremental([_doc("A", "para1")])
    mgr.save()
    assert mgr.total_vectors == 1

    mgr2 = IndexManager(tmp_config, domain="general")
    mgr2.add_documents_incremental([_doc("B", "para1")])
    mgr2.save()
    assert mgr2.total_vectors == 2

    mgr3 = IndexManager(tmp_config, domain="general")
    assert mgr3.total_vectors == 2


# --- rebuild_from ---


def test_rebuild_from_wipes_existing(tmp_config):
    mgr = IndexManager(tmp_config, domain="general")
    mgr.add_documents_incremental([_doc("Old", "stale\n\ndata")])
    mgr.save()
    assert mgr.total_vectors == 2

    mgr2 = IndexManager(tmp_config, domain="general")
    mgr2.rebuild_from([_doc("Fresh", "new")])
    mgr2.save()

    mgr3 = IndexManager(tmp_config, domain="general")
    assert mgr3.total_vectors == 1


def test_rebuild_from_empty_produces_valid_empty_shard(tmp_config):
    mgr = IndexManager(tmp_config, domain="general")
    mgr.add_documents_incremental([_doc("Old", "stale")])
    mgr.save()
    assert mgr.total_vectors == 1

    mgr2 = IndexManager(tmp_config, domain="general")
    mgr2.rebuild_from([])
    mgr2.save()
    assert mgr2.total_vectors == 0

    mgr3 = IndexManager(tmp_config, domain="general")
    assert mgr3.total_vectors == 0


# --- shards are isolated per domain ---


def test_shards_are_isolated_per_domain(tmp_config):
    general = IndexManager(tmp_config, domain="general")
    general.add_documents_incremental([_doc("general doc", "text")])
    general.save()

    hr = IndexManager(tmp_config, domain="hr")
    assert hr.total_vectors == 0
    hr.add_documents_incremental([_doc("hr doc", "text")])
    hr.save()

    general2 = IndexManager(tmp_config, domain="general")
    hr2 = IndexManager(tmp_config, domain="hr")
    assert general2.total_vectors == 1
    assert hr2.total_vectors == 1


# --- crash-safety: save() must not touch disk until the new shard is ready ---
# Regression coverage: rebuild_index.py used to unlink the on-disk shard
# before the (potentially many-minutes-long) embedding pass, so a kill/crash
# mid-rebuild permanently deleted the shard.


def test_rebuild_from_does_not_touch_disk_before_save(tmp_config):
    mgr = IndexManager(tmp_config, domain="general")
    mgr.add_documents_incremental([_doc("Old", "original content")])
    mgr.save()
    index_path, meta_path = _shard_paths(tmp_config, "general")
    original_index_bytes = index_path.read_bytes()
    original_meta_bytes = meta_path.read_bytes()

    mgr2 = IndexManager(tmp_config, domain="general")
    mgr2.rebuild_from([_doc("New1", "a"), _doc("New2", "b")])
    # Deliberately no save() — simulates a crash mid-rebuild.

    assert index_path.read_bytes() == original_index_bytes
    assert meta_path.read_bytes() == original_meta_bytes


def test_save_failure_before_index_write_leaves_original_shard_untouched(
    tmp_config,
    monkeypatch,
):
    mgr = IndexManager(tmp_config, domain="general")
    mgr.add_documents_incremental([_doc("Old", "original content")])
    mgr.save()
    index_path, meta_path = _shard_paths(tmp_config, "general")
    original_index_bytes = index_path.read_bytes()
    original_meta_bytes = meta_path.read_bytes()

    def _boom(*args, **kwargs):
        raise RuntimeError("simulated disk failure")

    monkeypatch.setattr(index_manager_module.faiss, "write_index", _boom)

    mgr2 = IndexManager(tmp_config, domain="general")
    mgr2.rebuild_from([_doc("New", "replacement content")])
    with pytest.raises(RuntimeError):
        mgr2.save()

    assert index_path.read_bytes() == original_index_bytes
    assert meta_path.read_bytes() == original_meta_bytes
    assert not index_path.with_name(index_path.name + ".tmp").exists()
    assert not meta_path.with_name(meta_path.name + ".tmp").exists()


def test_save_failure_after_index_write_leaves_original_shard_untouched(
    tmp_config,
    monkeypatch,
):
    """Failure between the two temp writes (meta write raises) must not
    leave a partially-swapped shard or an orphaned .tmp file behind."""
    mgr = IndexManager(tmp_config, domain="general")
    mgr.add_documents_incremental([_doc("Old", "original content")])
    mgr.save()
    index_path, meta_path = _shard_paths(tmp_config, "general")
    original_index_bytes = index_path.read_bytes()
    original_meta_bytes = meta_path.read_bytes()

    def _boom(*args, **kwargs):
        raise RuntimeError("simulated metadata write failure")

    monkeypatch.setattr(shard_index, "save_shard_metadata", _boom)

    mgr2 = IndexManager(tmp_config, domain="general")
    mgr2.rebuild_from([_doc("New", "replacement content")])
    with pytest.raises(RuntimeError):
        mgr2.save()

    assert index_path.read_bytes() == original_index_bytes
    assert meta_path.read_bytes() == original_meta_bytes
    assert not index_path.with_name(index_path.name + ".tmp").exists()
    assert not meta_path.with_name(meta_path.name + ".tmp").exists()


def test_save_success_leaves_no_tmp_files_behind(tmp_config):
    mgr = IndexManager(tmp_config, domain="general")
    mgr.rebuild_from([_doc("Doc", "content")])
    mgr.save()

    index_path, meta_path = _shard_paths(tmp_config, "general")
    assert index_path.exists()
    assert meta_path.exists()
    assert not index_path.with_name(index_path.name + ".tmp").exists()
    assert not meta_path.with_name(meta_path.name + ".tmp").exists()


# --- image markers in a chunk -> that chunk's images[] metadata ---
# Mapping is deliberately marker-based: a document-level fallback would pin
# every screenshot in a 60-page manual onto all of its chunks.


def _image(media_id: str, file_name: str) -> dict:
    return {
        "media_id": media_id,
        "file_name": file_name,
        "mime": "image/png",
        "caption": "",
        "width": 800,
        "height": 600,
    }


def _meta_for(mgr, needle: str) -> dict:
    """Chunk metadata by content — add_documents length-sorts its batches."""
    return next(m for m in mgr._metadata if needle in m["chunk"])


def _doc_with_images(text: str, images_by_name: dict) -> dict:
    doc = _doc("Manual.docx", text)
    doc["_images_by_name"] = images_by_name
    return doc


def test_marker_maps_only_the_chunk_it_appears_in(tmp_config):
    mgr = IndexManager(tmp_config, domain="general")
    mgr.add_documents_incremental(
        [
            _doc_with_images(
                "Step 1: open the menu.\n\n[image: image1.png — Save button]",
                {"image1.png": _image("a" * 64, "image1.png")},
            )
        ]
    )

    with_marker = _meta_for(mgr, "[image: image1.png")
    without = _meta_for(mgr, "Step 1")
    assert with_marker["images"] == [_image("a" * 64, "image1.png")]
    assert "images" not in without


def test_marker_without_ocr_excerpt_also_maps(tmp_config):
    mgr = IndexManager(tmp_config, domain="general")
    mgr.add_documents_incremental(
        [
            _doc_with_images(
                "[image: image1.png]",
                {"image1.png": _image("a" * 64, "image1.png")},
            )
        ]
    )
    assert _meta_for(mgr, "[image:")["images"][0]["media_id"] == "a" * 64


def test_unknown_marker_name_is_ignored(tmp_config):
    mgr = IndexManager(tmp_config, domain="general")
    mgr.add_documents_incremental(
        [
            _doc_with_images(
                "[image: missing.png — old text]",
                {"image1.png": _image("a" * 64, "image1.png")},
            )
        ]
    )
    assert "images" not in _meta_for(mgr, "missing")


def test_repeated_marker_is_deduped_by_media_id(tmp_config):
    mgr = IndexManager(tmp_config, domain="general")
    mgr.add_documents_incremental(
        [
            _doc_with_images(
                "[image: image1.png — a]\n[image: copy.png — b]",
                {
                    "image1.png": _image("a" * 64, "image1.png"),
                    "copy.png": _image("a" * 64, "copy.png"),
                },  # same bytes, other name
            )
        ]
    )
    assert len(_meta_for(mgr, "[image:")["images"]) == 1


def test_images_per_chunk_are_capped(tmp_config):
    names = [f"image{i}.png" for i in range(1, 7)]
    mgr = IndexManager(tmp_config, domain="general", max_images_per_chunk=4)
    mgr.add_documents_incremental(
        [
            _doc_with_images(
                "\n".join(f"[image: {n}]" for n in names),
                {n: _image(f"{i}" * 64, n) for i, n in enumerate(names)},
            )
        ]
    )
    assert len(_meta_for(mgr, "[image:")["images"]) == 4


def test_images_by_name_is_never_persisted_into_the_shard(tmp_config):
    mgr = IndexManager(tmp_config, domain="general")
    doc = _doc_with_images(
        "[image: image1.png — button]",
        {"image1.png": _image("a" * 64, "image1.png")},
    )
    doc["metadata"]["_internal_build_hint"] = "never persist me"
    mgr.add_documents_incremental([doc])
    mgr.save()

    _, meta_path = _shard_paths(tmp_config, "general")
    raw = meta_path.read_text(encoding="utf-8")
    assert "_images_by_name" not in raw
    assert "_internal_build_hint" not in raw
    assert '"images"' in raw  # the mapped result IS persisted


def test_documents_without_images_are_unaffected(tmp_config):
    mgr = IndexManager(tmp_config, domain="general")
    mgr.add_documents_incremental([_doc("Doc A", "First paragraph.")])
    assert "images" not in _meta_for(mgr, "First paragraph")


def test_ensure_loaded_refuses_an_index_metadata_desync(tmp_config):
    mgr = IndexManager(tmp_config, domain="general")
    mgr.add_documents_incremental([_doc("A", "para1\n\npara2")])
    mgr.save()
    _index_path, meta_path = _shard_paths(tmp_config, "general")

    # Corrupt the pairing: truncate metadata to fewer entries than vectors.
    import json

    payload = json.loads(meta_path.read_text(encoding="utf-8"))
    payload["records"] = payload["records"][:1]
    meta_path.write_text(json.dumps(payload), encoding="utf-8")

    mgr2 = IndexManager(tmp_config, domain="general")
    for _attempt in range(2):  # the second call must not answer from a half-loaded shard
        with pytest.raises(ShardPairError, match="2 vectors versus 1 records"):
            _ = mgr2.total_vectors
