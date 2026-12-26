"""The server never answers with the vectors of one shard version and the texts of another (#507).

A rebuild swaps two files, one after the other. In between, and after a crash there, the two do not
belong together: search keeps the version it had. Real FAISS files, a fake embedder.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import numpy as np
import pytest

from polder_agent_confluence.config import EmbeddingsConfig, Settings
from polder_agent_confluence.rag import search as search_mod
from polder_agent_confluence.rag.index_manager import IndexManager, _shard_paths
from polder_sdk import faiss_io, shard_files

OLD = ["old text one", "old text two"]
NEW = ["new text one", "new text two"]


class _Embedder:
    """The vector is a function of the text, so a wrong pair is visible."""

    dimension = 8

    def embed(self, texts: list[str], **_kwargs: object) -> np.ndarray:
        rows = [hashlib.blake2b(t.encode("utf-8"), digest_size=8).digest() for t in texts]
        out = np.array([list(row) for row in rows], dtype="float32")
        return out / np.linalg.norm(out, axis=1, keepdims=True)


@pytest.fixture(autouse=True)
def _clean_cache():
    search_mod.invalidate_shard_cache()
    yield
    search_mod.invalidate_shard_cache()


@pytest.fixture
def config(tmp_path: Path) -> EmbeddingsConfig:
    return EmbeddingsConfig(model="test-model", index_dir=str(tmp_path), index_prefix="confluence")


def _save(config: EmbeddingsConfig, texts: list[str], key: str = "ONE") -> None:
    mgr = IndexManager(config, space_key=key)
    mgr.embedder = _Embedder()
    mgr.rebuild_from(
        [
            {"title": "Page", "text": text, "metadata": {"space_key": "ONE", "page_id": str(i)}}
            for i, text in enumerate(texts)
        ]
    )
    mgr.save()


def _age(config: EmbeddingsConfig) -> None:
    """Give the shard files an old time, so a coarse file clock cannot hide the next save."""
    for path in _shard_paths(config, "ONE"):
        os.utime(path, (1_700_000_000, 1_700_000_000))


def _texts(mgr: IndexManager | None) -> list[str]:
    """The texts of a shard, after a check that every vector belongs to its text."""
    assert mgr is not None
    chunks = [str(record["chunk"]) for record in mgr._metadata]
    for row, vector in enumerate(_Embedder().embed(chunks)):
        np.testing.assert_allclose(mgr._index.reconstruct(row), vector, rtol=1e-6)
    return sorted(chunk.split("\n\n")[-1] for chunk in chunks)


def _tear(config: EmbeddingsConfig) -> None:
    """The state after a crash between the swaps: the new sidecar next to the old index."""
    index_path, _ = _shard_paths(config, "ONE")
    old_index = index_path.read_bytes()
    _save(config, NEW)
    index_path.write_bytes(old_index)


@pytest.fixture
def loads(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    """Every index file read from disk."""
    seen: list[Path] = []
    real = faiss_io.read_index

    def _read(path: Path) -> object:
        seen.append(Path(path))
        return real(path)

    monkeypatch.setattr(faiss_io, "read_index", _read)
    return seen


def test_a_search_during_the_swap_gets_the_previous_version(config, monkeypatch):
    _save(config, OLD)
    _age(config)
    assert _texts(search_mod._get_shard(config, "ONE")) == OLD

    during: list[list[str]] = []
    real = shard_files._replace

    def _replace(tmp: Path, target: Path) -> None:
        real(tmp, target)
        during.append(_texts(search_mod._get_shard(config, "ONE")))

    monkeypatch.setattr(shard_files, "_replace", _replace)
    _save(config, NEW)

    assert during[:-1] == [OLD] * (len(during) - 1)
    assert len(during) >= 2
    assert during[-1] == NEW


def test_a_new_sidecar_alone_reloads_the_shard(config):
    _save(config, OLD)
    before = search_mod._get_shard(config, "ONE")
    assert before is not None
    _, meta_path = _shard_paths(config, "ONE")
    payload = json.loads(meta_path.read_text(encoding="utf-8"))
    payload["records"][0]["note"] = "corrected"
    meta_path.write_text(json.dumps(payload), encoding="utf-8")

    after = search_mod._get_shard(config, "ONE")

    assert after is not None
    assert after._metadata[0]["note"] == "corrected"


def test_a_pair_that_stays_broken_is_read_once(config, loads, caplog):
    _save(config, OLD)
    _age(config)
    assert _texts(search_mod._get_shard(config, "ONE")) == OLD
    _tear(config)
    loads.clear()

    for _question in range(3):
        assert _texts(search_mod._get_shard(config, "ONE")) == OLD

    assert len(loads) == 1
    assert "the previous version stays in use" in caplog.text


def test_without_a_previous_version_the_other_shards_still_answer(
    config, loads, caplog, monkeypatch
):
    _save(config, OLD)
    _tear(config)
    _save(config, ["another shard"], key="TWO")
    settings = Settings()
    settings.embeddings = config
    monkeypatch.setattr(search_mod, "get_query_embedder", lambda _config: _Embedder())
    loads.clear()  # the setup reads shards too

    for _question in range(2):
        hits = search_mod.search("another shard", settings, k=5, space_keys=["ONE", "TWO"])
        assert [hit["chunk"].split("\n\n")[-1] for hit in hits] == ["another shard"]

    assert search_mod._get_shard(config, "ONE") is None
    assert len(loads) == 2  # each shard once
    assert "polder-confluence-rebuild-index --space ONE --force" in caplog.text


def _lock(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    """Every index read fails the way Windows does during a swap; returns the attempts."""
    attempts: list[Path] = []

    def _read(path: Path) -> object:
        attempts.append(Path(path))
        raise PermissionError("the file is in use")

    monkeypatch.setattr(shard_files, "_READ_DELAYS_S", ())
    monkeypatch.setattr(faiss_io, "read_index", _read)
    return attempts


def test_a_locked_shard_keeps_the_previous_version_and_is_tried_again(config, monkeypatch, caplog):
    _save(config, OLD)
    _age(config)
    assert _texts(search_mod._get_shard(config, "ONE")) == OLD
    _save(config, NEW)

    with monkeypatch.context() as locked:
        attempts = _lock(locked)
        for _question in range(2):
            assert _texts(search_mod._get_shard(config, "ONE")) == OLD
        assert len(attempts) == 2

    assert "the previous version stays in use" in caplog.text
    assert _texts(search_mod._get_shard(config, "ONE")) == NEW


def test_a_locked_shard_without_a_previous_version_is_an_error(config, monkeypatch):
    _save(config, OLD)

    with monkeypatch.context() as locked:
        _lock(locked)
        with pytest.raises(PermissionError):
            search_mod._get_shard(config, "ONE")

    assert not search_mod._shard_cache
    assert _texts(search_mod._get_shard(config, "ONE")) == OLD
