"""Shared metadata serialization for FAISS indices.

Uses JSON: safe to load, human-readable, and versionable.

Sidecar formats:

* **Format 1 (legacy)**: the file is a bare JSON list. A record's position *is*
  its FAISS id; nothing records which document a record belongs to.
* **Format 2**: the file is an envelope
  ``{"format_version": 2, "records": [...]}`` and every record carries an
  explicit ``doc_key`` next to its ``chunk_index``. That turns "which vectors
  belong to this document" into a lookup instead of an assumption, which is
  what makes the reconstruct-based rebuild in ``polder_sdk.shard_reuse``
  possible.
* **Format 3**: a record may also carry a ``context`` block with the labels,
  ancestors, and kinds of its document (``polder_sdk.document_context``).
  Purely additive: a reader that does not know the field reads a format-3
  sidecar exactly like format 2, and ``build_reuse_pool`` only rejects sidecars
  *newer* than this build knows, so existing format-2 shards keep reusing their
  vectors.
  The envelope may also hold two optional keys, before ``records``:
  ``embedding_model``, the configured model that made the vectors, and
  ``vectors_sha256``, the digest of the vectors these records describe
  (``polder_sdk.shard_files``). Additive as well: older builds ignore them, and
  a sidecar without them is still read.

All formats are read; ``save_shard_metadata`` always writes the current
version. ``load_metadata``/``save_metadata`` keep their original signature (a
bare list), so existing readers keep working unchanged.

Usage::

    from polder_sdk.metadata import load_metadata, save_metadata
    from polder_sdk.metadata import load_shard_metadata, save_shard_metadata
"""

import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)

# Current sidecar envelope version written by save_shard_metadata().
SHARD_METADATA_FORMAT_VERSION = 3
# A bare JSON list, as written before the envelope format existed.
LEGACY_SHARD_METADATA_FORMAT_VERSION = 1

# How much of a sidecar peek_embedding_model() reads: the envelope keys before "records".
_HEAD_CHARS = 4096


@dataclass(frozen=True)
class ShardMetadata:
    """One shard's metadata sidecar plus the format it was stored in."""

    records: list[dict[str, Any]]
    format_version: int
    # None in a sidecar written before these keys existed.
    embedding_model: str | None = None
    vectors_sha256: str | None = None


class _NumpyEncoder(json.JSONEncoder):
    """JSON encoder that converts numpy types to native Python types."""

    def default(self, obj: Any) -> Any:
        if isinstance(obj, np.integer):
            return int(obj)
        if isinstance(obj, np.floating):
            return float(obj)
        if isinstance(obj, np.ndarray):
            return obj.tolist()
        return super().default(obj)


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _unwrap(payload: Any) -> ShardMetadata:
    """Normalize a decoded sidecar payload into a ShardMetadata.

    Accepts both the legacy bare list and the envelope. Anything else is a
    corrupt or foreign file and raises, so callers can fall back to a full
    rebuild instead of silently indexing garbage.
    """
    if isinstance(payload, list):
        return ShardMetadata(payload, LEGACY_SHARD_METADATA_FORMAT_VERSION)
    if isinstance(payload, dict):
        records = payload.get("records")
        version = payload.get("format_version")
        if isinstance(records, list) and isinstance(version, int):
            return ShardMetadata(
                records,
                version,
                embedding_model=_text(payload.get("embedding_model")),
                vectors_sha256=_text(payload.get("vectors_sha256")),
            )
    raise ValueError(f"unrecognized metadata sidecar format: {type(payload).__name__}")


def load_shard_metadata(path: str | Path) -> ShardMetadata:
    """Load a metadata sidecar including its format version.

    Reads both format 1 (bare list) and the envelope formats.

    Args:
        path: Path to the JSON metadata file.

    Returns:
        ShardMetadata with the records and the format version found. A missing
        file yields an empty sidecar in the current format.

    Raises:
        ValueError: If the file does not contain a recognizable sidecar format.
        json.JSONDecodeError: If the file is not valid JSON.
    """
    json_p = Path(path)

    if json_p.exists():
        with open(json_p, encoding="utf-8") as f:
            payload = json.load(f)
        shard = _unwrap(payload)
        logger.debug(
            "Loaded metadata from %s (%d entries, format %d)",
            json_p,
            len(shard.records),
            shard.format_version,
        )
        return shard

    logger.warning("No metadata found at %s", json_p)
    return ShardMetadata([], SHARD_METADATA_FORMAT_VERSION)


def peek_embedding_model(path: str | Path) -> str | None:
    """The model a sidecar names, read from its first few kilobytes only.

    For a planner that asks this of every shard on every run: a sidecar holds the text of all its
    chunks, and parsing that to learn one name would cost more than the run itself. None when the
    file is missing or unreadable, is no envelope, or names no model (written before the name was
    recorded): nothing is known then, which is no reason to act.
    """
    try:
        with open(path, encoding="utf-8") as f:
            head = f.read(_HEAD_CHARS)
    except (OSError, UnicodeDecodeError):
        return None
    # save_shard_metadata() writes "records" last. The name cannot be found inside a string
    # value: JSON escapes the quotes there.
    envelope, found, _ = head.partition('"records"')
    if not found:
        return None
    try:
        payload = json.loads(envelope.rstrip().removesuffix(",") + "}")
    except json.JSONDecodeError:
        return None
    return _text(payload.get("embedding_model")) if isinstance(payload, dict) else None


def load_metadata(path: str | Path) -> list[dict[str, Any]]:
    """Load metadata from JSON.

    Format-agnostic: both the bare list (format 1) and the envelope formats
    yield the same list of records, so existing readers keep working unchanged.

    Args:
        path: Path to the JSON metadata file.

    Returns:
        List of metadata dicts.
    """
    return load_shard_metadata(path).records


def save_metadata(data: list[dict[str, Any]], path: str | Path) -> None:
    """Save metadata as a bare JSON list.

    Numpy types are converted automatically through ``_NumpyEncoder``.

    Args:
        data: List of metadata dicts.
        path: Target path for the JSON file.
    """
    json_p = Path(path)
    json_p.parent.mkdir(parents=True, exist_ok=True)
    with open(json_p, "w", encoding="utf-8") as f:
        json.dump(data, f, cls=_NumpyEncoder, ensure_ascii=False)
    logger.debug("Saved metadata to %s (%d entries)", json_p, len(data))


def save_shard_metadata(
    records: list[dict[str, Any]],
    path: str | Path,
    format_version: int = SHARD_METADATA_FORMAT_VERSION,
    *,
    embedding_model: str | None = None,
    vectors_sha256: str | None = None,
) -> None:
    """Save a metadata sidecar in the envelope format.

    Args:
        records: Chunk records, in exactly the same order as the vectors in the
            matching FAISS shard.
        path: Target path for the JSON file.
        format_version: Format version to stamp; defaults to the current one.
        embedding_model: Configured model that made the vectors; left out when None.
        vectors_sha256: ``shard_files.vectors_digest`` of the matching vectors;
            left out when None.
    """
    json_p = Path(path)
    json_p.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {"format_version": format_version}
    if embedding_model is not None:
        payload["embedding_model"] = embedding_model
    if vectors_sha256 is not None:
        payload["vectors_sha256"] = vectors_sha256
    payload["records"] = records
    with open(json_p, "w", encoding="utf-8") as f:
        json.dump(payload, f, cls=_NumpyEncoder, ensure_ascii=False)
    logger.debug(
        "Saved metadata to %s (%d entries, format %d)",
        json_p,
        len(records),
        format_version,
    )
