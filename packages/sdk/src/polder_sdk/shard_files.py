"""A shard is two files that belong together: the FAISS index and its metadata sidecar.

Vector ``i`` belongs to record ``i``, and nothing in the index says so. A reader that pairs the
index of one version with the sidecar of another answers with the wrong texts, and a rebuild that
does so stores the wrong vectors for good. Two files cannot be swapped in one step, so the pair is
checked instead: the sidecar holds a digest of the vectors it describes (``vectors_sha256``), and
:func:`read_shard` refuses a pair that does not match. :func:`replace_files` keeps the time between
the swaps short, and :func:`shard_stamp` tells a cache that either file changed.

This module does not import faiss: only :func:`read_shard` needs it, through ``faiss_io``.
"""

from __future__ import annotations

import hashlib
import os
import time
from pathlib import Path
from typing import Any

import numpy as np

from polder_sdk import faiss_io
from polder_sdk.metadata import ShardMetadata, load_shard_metadata

# Rows hashed per step, so a digest needs no second copy of all vectors in memory.
_DIGEST_ROWS = 8192

# Waits between the attempts to swap a file, about six seconds in total. On Windows a reader that
# has the file open blocks the swap for as long as the read takes.
_REPLACE_DELAYS_S = (0.1, 0.2, 0.4, 0.8, 1.6, 3.2)

# Waits between the attempts to read a pair, 0.37 seconds in total. Short, because a question is
# waiting: on Windows a file cannot be opened at the moment it is being swapped.
_READ_DELAYS_S = (0.02, 0.05, 0.1, 0.2)

# (index mtime_ns, index size, sidecar mtime_ns, sidecar size)
ShardStamp = tuple[int, int, int, int]


class ShardPairError(ValueError):
    """The vectors and the metadata of a shard do not belong together."""


def shard_stamp(
    index_path: str | os.PathLike[str], meta_path: str | os.PathLike[str]
) -> ShardStamp | None:
    """Identify the two files on disk: any change to either one gives another stamp.

    None without an index file. Without a sidecar the last two numbers are zero.
    """
    try:
        index = os.stat(index_path)
    except FileNotFoundError:
        return None
    try:
        meta = os.stat(meta_path)
    except FileNotFoundError:
        return index.st_mtime_ns, index.st_size, 0, 0
    return index.st_mtime_ns, index.st_size, meta.st_mtime_ns, meta.st_size


def vectors_digest(index: Any) -> str | None:
    """SHA-256 over the vectors of ``index`` in row order, or None when it cannot return them.

    Taken from the vectors in memory, not from the file: the file may be replaced between
    reading and hashing it.
    """
    try:
        total, dimension = int(index.ntotal), int(index.d)
        digest = hashlib.sha256(f"{total}:{dimension}:".encode())
        for start in range(0, total, _DIGEST_ROWS):
            rows = index.reconstruct_n(start, min(_DIGEST_ROWS, total - start))
            digest.update(np.ascontiguousarray(rows, dtype="float32").tobytes())
    except (AttributeError, RuntimeError):
        return None
    return digest.hexdigest()


def read_shard(
    index_path: str | os.PathLike[str], meta_path: str | os.PathLike[str]
) -> tuple[Any, ShardMetadata]:
    """Read a shard: ``(FAISS index, sidecar)``, record ``i`` describing vector ``i``.

    A sidecar without a digest (written before it existed) is checked on its record count only.

    Raises:
        ShardPairError: When the sidecar is missing or describes other vectors.
        ValueError: When the sidecar is not valid JSON or not a sidecar.
        RuntimeError: When FAISS cannot parse the index.
        OSError: When a file cannot be opened; ``PermissionError`` only after the waits.
    """
    for delay in _READ_DELAYS_S:
        try:
            return _read_pair(index_path, meta_path)
        except PermissionError:
            time.sleep(delay)
    return _read_pair(index_path, meta_path)


def _read_pair(
    index_path: str | os.PathLike[str], meta_path: str | os.PathLike[str]
) -> tuple[Any, ShardMetadata]:
    """One attempt of :func:`read_shard`: both files are read, so a retry never mixes versions."""
    index = faiss_io.read_index(index_path)
    meta = Path(meta_path)
    if not meta.exists():
        raise ShardPairError("shard and metadata out of sync: no metadata file")
    shard = load_shard_metadata(meta)
    if index.ntotal != len(shard.records):
        raise ShardPairError(
            f"shard and metadata out of sync: {index.ntotal} vectors versus "
            f"{len(shard.records)} records"
        )
    if shard.vectors_sha256 is not None:
        digest = vectors_digest(index)
        if digest is not None and digest != shard.vectors_sha256:
            raise ShardPairError(
                "shard and metadata out of sync: the metadata describes other vectors"
            )
    return index, shard


def _replace(tmp: Path, target: Path) -> None:
    """Swap one file into place, waiting for a reader that holds ``target`` open (Windows)."""
    for delay in _REPLACE_DELAYS_S:
        try:
            tmp.replace(target)
            return
        except PermissionError:
            time.sleep(delay)
    tmp.replace(target)


def replace_files(*swaps: tuple[Path, Path]) -> None:
    """Swap every ``(temporary file, target)`` into place, in the given order.

    All files are flushed to disk before the first swap: a power loss then cannot leave a renamed
    but empty file, and flushing a large index does not widen the time between the swaps.

    Raises ``PermissionError`` when a target stays locked for about six seconds.
    """
    for tmp, _target in swaps:
        with tmp.open("r+b") as f:  # Windows flushes only a file that is open for writing
            os.fsync(f.fileno())
    for tmp, target in swaps:
        _replace(tmp, target)
