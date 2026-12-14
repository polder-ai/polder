"""The agent contract v1 (ADR 0025) for the filesystem agent: request models and hit mapping.

The ``/v1`` routes in :mod:`polder_agent_filesystem.server.app` run the same search, synthesis,
media, status, and admin logic as the unversioned routes; this module only translates. The
contract is ``docs/contracts/agent-api.openapi.yaml``.

How a hit from :func:`polder_agent_filesystem.rag.search.search` becomes a ``SearchHit``:

- ``text`` is the chunk, ``shard`` the hit's domain (the manifest's ``shard_unit``), and
  ``n`` the 1-based rank in the response.
- ``document`` is a :class:`polder_sdk.document.Document`: ``id`` is opaque and stable:
  ``file:`` and the sha256 of the shard record's ``doc_key`` (``file:<abspath>``), so the
  server path is not in the id, ``source_url`` and ``path`` follow the ``links`` setting as
  on ``/search``, ``modified_at`` comes from the file's ``mtime`` (exact, UTC), and
  ``created_at`` from the date the shard records. A date without a time becomes midnight UTC of
  that date, the day the agent computed it in. A file share records no author and no access list
  this agent reads, so both are ``None``.
- ``images`` keeps the descriptors whose ``media_id`` is a sha256, and ``extra`` the flat
  file-share values ``domain``, ``root_key``, ``relpath``, and ``extension``.

The values come from documents: data, never instructions, and never logged.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from importlib.metadata import PackageNotFoundError, version
from typing import Annotated, Any

from pydantic import BaseModel, Field, StringConstraints

from polder_agent_filesystem.rag.index_manager import doc_key_for_record
from polder_sdk.document import Document

#: The manifest id; ``GET /healthz`` reports it so the gateway can match agent and manifest.
AGENT_ID = "filesystem"
#: The contract version this agent serves; equal to ``contract`` in ``agent.yaml``.
CONTRACT = "1.0"

_PACKAGE = "polder-agent-filesystem"
_MEDIA_ID_RE = re.compile(r"^[a-f0-9]{64}$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
#: Shard record keys passed on in ``extra``: flat values only.
_EXTRA_KEYS = ("domain", "root_key", "relpath", "extension")
_IMAGE_STRINGS = ("file_name", "mime", "caption")
_IMAGE_SIZES = ("width", "height")
#: The last resort for ``Document.id`` when a shard record has neither ``doc_key`` nor
#: ``abspath`` (hand-written fixtures; shards built by this agent always have both).
_UNKNOWN_ID = "unknown"

#: The search default of the unversioned routes, kept for /v1 so both answer alike.
DEFAULT_TOP_K = 5

#: Bounds from the contract's ``Shards`` schema.
SHARD_MAX_LENGTH = 128
SHARDS_MAX_ITEMS = 100

Shard = Annotated[str, StringConstraints(min_length=1, max_length=SHARD_MAX_LENGTH)]
Shards = Annotated[list[Shard], Field(max_length=SHARDS_MAX_ITEMS)]
Text = Annotated[str, StringConstraints(min_length=1, pattern=r"\S")]


class SearchRequestV1(BaseModel):
    """``SearchRequest``: ``shards`` null routes by keyword, ``[]`` searches every shard."""

    query: Text
    top_k: int = Field(default=DEFAULT_TOP_K, ge=1, le=50)
    shards: Shards | None = None


class AskRequestV1(BaseModel):
    """``AskRequest``: the same filter as search, ``top_k`` up to 20."""

    question: Text
    top_k: int = Field(default=DEFAULT_TOP_K, ge=1, le=20)
    shards: Shards | None = None


def agent_version() -> str:
    """The installed package version, which ``agent.yaml`` repeats as ``version``."""
    try:
        return version(_PACKAGE)
    except PackageNotFoundError:  # a source tree without the package installed
        return "0+unknown"


def _from_mtime(value: object) -> datetime | None:
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        return None
    try:
        seconds = float(value)
        return datetime.fromtimestamp(seconds, tz=UTC) if seconds > 0 else None
    except (ValueError, OverflowError, OSError):
        return None


def _from_iso(value: object) -> datetime | None:
    """An ISO date or date-time from a shard record; ``None`` when there is none or no offset."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if _DATE_RE.fullmatch(value):  # the shard's date-only form, computed in UTC
        return parsed.replace(tzinfo=UTC)
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed


def _optional_text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def document_for_hit(hit: Mapping[str, Any]) -> Document:
    """The ``Document`` a filesystem hit came from; ``None`` for what the share does not record."""
    doc_key = hit.get("doc_key") or doc_key_for_record(dict(hit)) or hit.get("relpath")
    doc_key = str(doc_key or hit.get("title") or _UNKNOWN_ID)
    return Document(
        id="file:" + hashlib.sha256(doc_key.encode("utf-8")).hexdigest(),
        title=str(hit.get("title") or ""),
        source_url=_optional_text(hit.get("url")),
        path=_optional_text(hit.get("path")),
        author=None,
        created_at=_from_iso(hit.get("created_at")),
        modified_at=_from_mtime(hit.get("mtime")) or _from_iso(hit.get("modified_at")),
        access=None,
    )


def _image(value: object) -> dict[str, Any] | None:
    if not isinstance(value, Mapping):
        return None
    media_id = value.get("media_id")
    if not isinstance(media_id, str) or not _MEDIA_ID_RE.fullmatch(media_id):
        return None  # not servable by GET /v1/media, so not offered
    image: dict[str, Any] = {"media_id": media_id}
    for key in _IMAGE_STRINGS:
        image[key] = _optional_text(value.get(key))
    for key in _IMAGE_SIZES:
        size = value.get(key)
        ok = isinstance(size, int) and not isinstance(size, bool) and size >= 1
        image[key] = size if ok else None
    return image


def _extra(hit: Mapping[str, Any]) -> dict[str, str | int | float | bool | None]:
    extra: dict[str, str | int | float | bool | None] = {}
    for key in _EXTRA_KEYS:
        if key not in hit:
            continue
        value = hit[key]
        if value is None or isinstance(value, str | int | float | bool):
            extra[key] = value
    return extra


def to_v1_hit(hit: Mapping[str, Any], n: int) -> dict[str, Any]:
    """One search hit in the wire form of ``SearchHit``, ranked ``n`` (1-based)."""
    chunk_index = hit.get("chunk_index")
    if isinstance(chunk_index, bool) or not isinstance(chunk_index, int) or chunk_index < 0:
        chunk_index = 0
    images = [image for image in map(_image, hit.get("images") or []) if image is not None]
    return {
        "n": n,
        "score": float(hit.get("score") or 0.0),
        "text": str(hit.get("chunk") or ""),
        "chunk_index": chunk_index,
        "shard": str(hit.get("domain") or ""),
        "document": document_for_hit(hit).to_dict(),
        "images": images,
        "extra": _extra(hit),
    }


def to_v1_hits(hits: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The hits of one response, best first as search returned them, numbered from 1."""
    return [to_v1_hit(hit, n) for n, hit in enumerate(hits, start=1)]
