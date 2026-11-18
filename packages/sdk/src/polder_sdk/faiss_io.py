"""Read and write FAISS index files on any path, including paths with non-ASCII characters.

``faiss.read_index(str(path))`` and ``faiss.write_index(index, str(path))`` pass the path to the C
``fopen``. On Windows that interprets it in the ANSI code page, so a data folder under a user
profile such as ``Jörg`` fails with "could not open ...". These helpers open the file in Python
(which uses the wide Windows API) and stream the bytes through FAISS's callback reader and
writer. The bytes on disk are exactly what ``faiss.write_index`` writes, so existing indexes load
unchanged and older builds read what these helpers write.

faiss is imported on first use: the SDK does not depend on it, only the agents that index do. The
type stubs shipped with faiss 1.15 omit the ``PyCallback*`` classes, hence the ``type: ignore``.

Usage::

    from polder_sdk.faiss_io import read_index, write_index

    write_index(index, index_dir / "shard.faiss")
    index = read_index(index_dir / "shard.faiss")
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any


def write_index(index: Any, path: str | os.PathLike[str]) -> None:
    """Write ``index`` to ``path`` in the regular FAISS file format.

    Creates or truncates the file; the parent folder must exist. Raises ``OSError`` when the file
    cannot be opened and ``RuntimeError`` when FAISS fails to serialize the index.
    """
    import faiss

    with Path(path).open("wb") as f:
        writer = faiss.PyCallbackIOWriter(f.write)  # type: ignore[attr-defined, unused-ignore]
        faiss.write_index(index, writer)


def read_index(path: str | os.PathLike[str]) -> Any:
    """Read a FAISS index from ``path``, written by :func:`write_index` or ``faiss.write_index``.

    Raises ``FileNotFoundError`` (an ``OSError``) when the file does not exist and
    ``RuntimeError`` when FAISS cannot parse it.
    """
    import faiss

    with Path(path).open("rb") as f:
        reader = faiss.PyCallbackIOReader(f.read)  # type: ignore[attr-defined, unused-ignore]
        return faiss.read_index(reader)
