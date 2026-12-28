"""Tests for polder_sdk.shard_files: a FAISS index and its sidecar as one pair.

Tests with a real index are skipped when faiss is not installed: the SDK does not depend on it.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from polder_sdk import faiss_io, shard_files
from polder_sdk.faiss_io import read_index, write_index
from polder_sdk.metadata import save_shard_metadata
from polder_sdk.shard_files import (
    ShardPairError,
    read_shard,
    replace_files,
    shard_stamp,
    vectors_digest,
)

DIM = 8


def _index(n: int = 4, seed: int = 1) -> Any:
    faiss = pytest.importorskip("faiss")
    index = faiss.IndexFlatIP(DIM)
    index.add(np.random.default_rng(seed).random((n, DIM), dtype=np.float32))
    return index


def _records(n: int = 4) -> list[dict[str, Any]]:
    return [{"doc_key": "a", "chunk_index": i, "chunk": f"text {i}"} for i in range(n)]


@pytest.fixture
def paths(tmp_path: Path) -> tuple[Path, Path]:
    return tmp_path / "shard.faiss", tmp_path / "shard_meta.json"


# --- shard_stamp ---


def test_the_stamp_changes_with_either_file(paths: tuple[Path, Path]) -> None:
    index_path, meta_path = paths
    index_path.write_bytes(b"index")
    alone = shard_stamp(index_path, meta_path)
    assert alone is not None
    assert alone[2:] == (0, 0)

    meta_path.write_text("one", encoding="utf-8")
    with_sidecar = shard_stamp(index_path, meta_path)
    meta_path.write_text("other", encoding="utf-8")
    other_sidecar = shard_stamp(index_path, meta_path)
    index_path.write_bytes(b"another index")
    other_index = shard_stamp(index_path, meta_path)

    assert len({alone, with_sidecar, other_sidecar, other_index}) == 4


def test_no_stamp_without_an_index(paths: tuple[Path, Path]) -> None:
    index_path, meta_path = paths
    meta_path.write_text("[]", encoding="utf-8")
    assert shard_stamp(index_path, meta_path) is None


# --- vectors_digest ---


def test_the_digest_survives_a_round_trip_through_the_file(tmp_path: Path) -> None:
    index = _index()
    write_index(index, tmp_path / "shard.faiss")
    digest = vectors_digest(index)
    assert digest is not None
    assert vectors_digest(read_index(tmp_path / "shard.faiss")) == digest


def test_the_digest_depends_on_the_order_of_the_rows() -> None:
    faiss = pytest.importorskip("faiss")
    vectors = np.random.default_rng(1).random((3, DIM), dtype=np.float32)
    one, other = faiss.IndexFlatIP(DIM), faiss.IndexFlatIP(DIM)
    one.add(vectors)
    other.add(vectors[[1, 0, 2]].copy())
    assert vectors_digest(one) != vectors_digest(other)


def test_the_digest_covers_the_rows_after_the_first_step(monkeypatch: pytest.MonkeyPatch) -> None:
    index = _index(5)
    whole = vectors_digest(index)
    monkeypatch.setattr(shard_files, "_DIGEST_ROWS", 2)
    assert vectors_digest(index) == whole


def test_no_digest_for_an_index_that_cannot_return_its_vectors() -> None:
    class _NoReconstruct:
        ntotal = 3
        d = DIM

    assert vectors_digest(_NoReconstruct()) is None


# --- read_shard ---


def test_reads_a_matching_pair(paths: tuple[Path, Path]) -> None:
    index = _index()
    write_index(index, paths[0])
    save_shard_metadata(
        _records(), paths[1], embedding_model="model-a", vectors_sha256=vectors_digest(index)
    )

    loaded, shard = read_shard(*paths)

    assert loaded.ntotal == 4
    assert shard.records == _records()
    assert shard.embedding_model == "model-a"


def test_a_sidecar_without_a_digest_is_checked_on_its_count(paths: tuple[Path, Path]) -> None:
    write_index(_index(), paths[0])
    save_shard_metadata(_records(), paths[1])
    assert read_shard(*paths)[0].ntotal == 4

    save_shard_metadata(_records(3), paths[1])
    with pytest.raises(ShardPairError, match="4 vectors versus 3 records"):
        read_shard(*paths)


def test_refuses_other_vectors_of_the_same_count(paths: tuple[Path, Path]) -> None:
    write_index(_index(seed=1), paths[0])
    save_shard_metadata(_records(), paths[1], vectors_sha256=vectors_digest(_index(seed=2)))
    with pytest.raises(ShardPairError, match="out of sync: the metadata describes other vectors"):
        read_shard(*paths)


def test_refuses_a_missing_sidecar_even_for_an_empty_index(paths: tuple[Path, Path]) -> None:
    faiss = pytest.importorskip("faiss")
    write_index(faiss.IndexFlatIP(DIM), paths[0])
    with pytest.raises(ShardPairError, match="no metadata file"):
        read_shard(*paths)


# --- read_shard while a file is locked ---

_READERS = [
    pytest.param(faiss_io, "read_index", id="index"),
    pytest.param(shard_files, "load_shard_metadata", id="sidecar"),
]


def _lock_reads(
    monkeypatch: pytest.MonkeyPatch, owner: object, name: str, attempts: int
) -> list[float]:
    """Fail the first ``attempts`` reads the way Windows does; returns the waits, not slept."""
    waits: list[float] = []
    real = getattr(owner, name)
    failures = iter(range(attempts))

    def _read(path: Path) -> Any:
        if next(failures, None) is not None:
            raise PermissionError("the file is in use")
        return real(path)

    monkeypatch.setattr(owner, name, _read)
    monkeypatch.setattr(shard_files.time, "sleep", waits.append)
    return waits


def _save_pair(paths: tuple[Path, Path]) -> None:
    index = _index()
    write_index(index, paths[0])
    save_shard_metadata(_records(), paths[1], vectors_sha256=vectors_digest(index))


@pytest.mark.parametrize(("owner", "name"), _READERS)
def test_reads_again_while_a_file_is_being_swapped(
    paths: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, owner: object, name: str
) -> None:
    _save_pair(paths)
    waits = _lock_reads(monkeypatch, owner, name, 2)

    loaded, shard = read_shard(*paths)

    assert loaded.ntotal == 4
    assert shard.records == _records()
    assert waits == [0.02, 0.05]


@pytest.mark.parametrize(("owner", "name"), _READERS)
def test_gives_up_reading_a_file_that_stays_locked(
    paths: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, owner: object, name: str
) -> None:
    _save_pair(paths)
    waits = _lock_reads(monkeypatch, owner, name, 5)

    with pytest.raises(PermissionError):
        read_shard(*paths)

    assert sum(waits) == pytest.approx(0.37)


def test_a_pair_that_does_not_match_is_not_read_again(
    paths: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    write_index(_index(), paths[0])
    save_shard_metadata(_records(3), paths[1])
    waits = _lock_reads(monkeypatch, faiss_io, "read_index", 0)

    with pytest.raises(ShardPairError):
        read_shard(*paths)

    assert waits == []


def test_reads_a_file_that_windows_holds_locked_for_a_moment(
    paths: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    if sys.platform != "win32":
        pytest.skip("share modes are Windows-only")
    import _winapi

    _save_pair(paths)
    # Share mode 0: nobody else can open the file until the handle is closed.
    held = [
        _winapi.CreateFile(str(paths[0]), _winapi.GENERIC_READ, 0, 0, _winapi.OPEN_EXISTING, 0, 0)
    ]
    waits: list[float] = []

    def _release(delay: float) -> None:
        waits.append(delay)
        while held:
            _winapi.CloseHandle(held.pop())

    monkeypatch.setattr(shard_files.time, "sleep", _release)
    try:
        loaded, _ = read_shard(*paths)
    finally:
        while held:
            _winapi.CloseHandle(held.pop())

    assert loaded.ntotal == 4
    assert waits == [0.02]


# --- replace_files ---


def _swaps(folder: Path, *names: str) -> list[tuple[Path, Path]]:
    swaps = []
    for name in names:
        tmp, target = folder / f"{name}.tmp", folder / name
        tmp.write_text("new", encoding="utf-8")
        target.write_text("old", encoding="utf-8")
        swaps.append((tmp, target))
    return swaps


def test_every_file_is_flushed_before_the_first_swap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []
    real_fsync, real_replace = os.fsync, shard_files._replace

    def _fsync(fd: int) -> None:
        calls.append("flush")
        real_fsync(fd)

    def _replace(tmp: Path, target: Path) -> None:
        calls.append(target.name)
        real_replace(tmp, target)

    monkeypatch.setattr(os, "fsync", _fsync)
    monkeypatch.setattr(shard_files, "_replace", _replace)
    swaps = _swaps(tmp_path, "sidecar", "index")

    replace_files(*swaps)

    assert calls == ["flush", "flush", "sidecar", "index"]
    assert [target.read_text(encoding="utf-8") for _, target in swaps] == ["new", "new"]
    assert not any(tmp.exists() for tmp, _ in swaps)


def _lock(monkeypatch: pytest.MonkeyPatch, attempts: int) -> list[float]:
    """Fail the first ``attempts`` swaps the way Windows does; returns the waits, not slept."""
    waits: list[float] = []
    real = Path.replace
    failures = iter(range(attempts))

    def _replace(self: Path, target: Path) -> Path:
        if next(failures, None) is not None:
            raise PermissionError("the file is in use")
        return real(self, target)

    monkeypatch.setattr(Path, "replace", _replace)
    monkeypatch.setattr(shard_files.time, "sleep", waits.append)
    return waits


def test_waits_for_a_reader_that_holds_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    waits = _lock(monkeypatch, 5)
    swaps = _swaps(tmp_path, "index")

    replace_files(*swaps)

    assert waits == [0.1, 0.2, 0.4, 0.8, 1.6]
    assert swaps[0][1].read_text(encoding="utf-8") == "new"


def test_gives_up_on_a_file_that_stays_locked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    waits = _lock(monkeypatch, 100)
    swaps = _swaps(tmp_path, "index")

    with pytest.raises(PermissionError):
        replace_files(*swaps)

    assert sum(waits) == pytest.approx(6.3)
    assert swaps[0][1].read_text(encoding="utf-8") == "old"
