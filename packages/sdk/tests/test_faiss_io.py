"""Tests for polder_sdk.faiss_io: FAISS index files on paths with non-ASCII characters.

``faiss.write_index(index, str(path))`` hands the path to the C ``fopen``, which on Windows reads
it in the ANSI code page, so a data folder under a user profile such as ``Jörg`` cannot be opened.
The helpers stream through a Python file object instead. Skipped when faiss is not installed: the
SDK does not depend on it.
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import numpy as np
import pytest

faiss = pytest.importorskip("faiss")

from polder_sdk.faiss_io import read_index, write_index  # noqa: E402

DIM = 8

#: A folder name with accented Latin and CJK characters, so no single-byte Windows code page can
#: encode the path.
UNICODE_DIR = "Pölder ü 日本"


def _vectors(n: int = 20) -> np.ndarray:
    rng = np.random.default_rng(77)
    vectors = rng.random((n, DIM), dtype=np.float32)
    vectors /= np.linalg.norm(vectors, axis=1, keepdims=True)
    return vectors


def _flat() -> Any:
    index = faiss.IndexFlatIP(DIM)
    index.add(_vectors())
    return index


def _id_map() -> Any:
    index = faiss.IndexIDMap(faiss.IndexFlatIP(DIM))
    index.add_with_ids(_vectors(), np.arange(100, 120, dtype=np.int64))
    return index


def _hnsw() -> Any:
    index = faiss.IndexHNSWFlat(DIM, 8, faiss.METRIC_INNER_PRODUCT)
    index.add(_vectors())
    return index


INDEX_FACTORIES: dict[str, Callable[[], Any]] = {
    "flat": _flat,
    "idmap": _id_map,
    "hnsw": _hnsw,
}


def _windows_ansi_is_utf8() -> bool:
    """True when Windows runs with the UTF-8 ANSI code page, where narrow paths work."""
    import ctypes

    return bool(ctypes.windll.kernel32.GetACP() == 65001)  # type: ignore[attr-defined]


@pytest.fixture
def unicode_dir(tmp_path: Path) -> Path:
    folder = tmp_path / UNICODE_DIR
    folder.mkdir()
    return folder


@pytest.mark.parametrize("kind", sorted(INDEX_FACTORIES))
def test_round_trip_in_a_non_ascii_folder(unicode_dir: Path, kind: str) -> None:
    index = INDEX_FACTORIES[kind]()
    path = unicode_dir / f"shard_{kind}.faiss"

    write_index(index, path)
    loaded = read_index(path)

    assert path.is_file()
    assert type(loaded) is type(index)
    assert loaded.ntotal == index.ntotal
    query = _vectors(3)
    expected = index.search(query, 5)
    actual = loaded.search(query, 5)
    np.testing.assert_array_equal(actual[1], expected[1])
    np.testing.assert_allclose(actual[0], expected[0], rtol=1e-6)


def test_accepts_a_str_path(unicode_dir: Path) -> None:
    path = str(unicode_dir / "shard.faiss")

    write_index(_flat(), path)

    assert read_index(path).ntotal == 20


@pytest.mark.skipif(sys.platform != "win32", reason="narrow fopen paths are a Windows problem")
def test_plain_faiss_cannot_write_into_a_non_ascii_folder_on_windows(unicode_dir: Path) -> None:
    """Proves the round trip above exercises the bug: plain faiss fails on this very folder."""
    if _windows_ansi_is_utf8():
        pytest.skip("the ANSI code page is UTF-8 here, so narrow paths happen to work")

    with pytest.raises(RuntimeError):
        faiss.write_index(_flat(), str(unicode_dir / "plain.faiss"))


@pytest.mark.parametrize("kind", sorted(INDEX_FACTORIES))
def test_reads_an_index_written_by_plain_faiss(tmp_path: Path, kind: str) -> None:
    """Existing shards, written by ``faiss.write_index``, keep loading."""
    index = INDEX_FACTORIES[kind]()
    path = tmp_path / f"legacy_{kind}.faiss"
    faiss.write_index(index, str(path))

    loaded = read_index(path)

    assert type(loaded) is type(index)
    assert loaded.ntotal == index.ntotal
    np.testing.assert_array_equal(loaded.search(_vectors(3), 5)[1], index.search(_vectors(3), 5)[1])


@pytest.mark.parametrize("kind", sorted(INDEX_FACTORIES))
def test_writes_the_same_bytes_as_plain_faiss(tmp_path: Path, kind: str) -> None:
    """Same on-disk format both ways, so older builds can read what this one writes."""
    index = INDEX_FACTORIES[kind]()
    plain = tmp_path / "plain.faiss"
    streamed = tmp_path / "streamed.faiss"

    faiss.write_index(index, str(plain))
    write_index(index, streamed)

    assert streamed.read_bytes() == plain.read_bytes()


def test_read_of_a_missing_file_raises_file_not_found(unicode_dir: Path) -> None:
    with pytest.raises(FileNotFoundError):
        read_index(unicode_dir / "missing.faiss")
