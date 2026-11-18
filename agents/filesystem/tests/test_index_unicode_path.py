"""A shard in a data folder with non-ASCII characters saves, loads and serves search (#77).

On Windows, ``faiss.write_index(index, str(path))`` opened the path in the ANSI code page, so
indexing failed with "could not open ...faiss.tmp" for a data folder under a user profile such as
``Jörg``.
"""

import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from polder_agent_filesystem.config import EmbeddingsConfig
from polder_agent_filesystem.rag import search as search_module
from polder_agent_filesystem.rag.index_manager import IndexManager, _shard_paths

DIM = 8


class _FakeEmbedder:
    """Deterministic stand-in for the corpus embedder; never loads a model."""

    dimension = DIM

    def embed(self, texts, show_progress_bar=False):
        out = np.zeros((len(texts), DIM), dtype="float32")
        for i, text in enumerate(texts):
            out[i, sum(map(ord, text)) % DIM] = 1.0
        return out


@pytest.fixture
def unicode_config(tmp_path):
    index_dir = tmp_path / "Pölder ü 日本" / "index"
    return EmbeddingsConfig(
        model="fake-model",
        device="cpu",
        max_seq_length=128,
        batch_size=4,
        chunk_max_chars=500,
        chunk_overlap_chars=0,
        index_dir=str(index_dir),
        index_prefix="fsdocs",
    )


@pytest.fixture(autouse=True)
def _clean_shard_cache():
    search_module.invalidate_shard_cache()
    yield
    search_module.invalidate_shard_cache()


def _doc(title: str, text: str) -> dict:
    return {
        "title": title,
        "text": text,
        "metadata": {"domain": "general", "relpath": title},
    }


def test_shard_saves_and_loads_in_a_non_ascii_folder(unicode_config):
    mgr = IndexManager(unicode_config, domain="general")
    mgr.embedder = _FakeEmbedder()
    mgr.rebuild_from([_doc("Notitie", "Eerste alinea.\n\nTweede alinea.")])

    mgr.save()

    index_path, meta_path = _shard_paths(unicode_config, "general")
    assert index_path.is_file()
    assert meta_path.is_file()
    assert not index_path.with_name(index_path.name + ".tmp").exists()

    reloaded = IndexManager(unicode_config, domain="general")
    assert reloaded.total_vectors == 2
    query = _FakeEmbedder().embed(["### Notitie\n\nEerste alinea."])
    hits = reloaded.search_with_embedded_query(query, k=2)
    assert {hit["title"] for hit in hits} == {"Notitie"}


def test_search_shard_cache_loads_a_shard_from_a_non_ascii_folder(unicode_config):
    mgr = IndexManager(unicode_config, domain="general")
    mgr.embedder = _FakeEmbedder()
    mgr.rebuild_from([_doc("Notitie", "Eerste alinea.")])
    mgr.save()

    assert search_module.discover_shards(unicode_config) == ["general"]
    shard = search_module._get_shard(unicode_config, "general")

    assert shard is not None
    assert shard.total_vectors == 1
