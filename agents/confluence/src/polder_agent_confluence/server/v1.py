"""The agent contract v1 (ADR 0025) for the Confluence agent: request models and hit mapping.

The ``/v1`` routes in :mod:`polder_agent_confluence.server.app` run the same search, source
building, synthesis, and media logic as the unversioned routes; this module only translates. The
contract is ``docs/contracts/agent-api.openapi.yaml``.

A v1 ``SearchHit`` is built from two values that describe the same hit: the chunk record that
:func:`polder_agent_confluence.rag.search.search` returned, and the source entry that
:func:`polder_agent_confluence.rag.synthesize.build_sources` made of it (the one ``/search``
returns), which carries the resolved page link and the images after the boilerplate filter and
the image relevance floor.

- ``text`` is the chunk, ``shard`` the hit's space key (the manifest's ``shard_unit``), and ``n``
  the 1-based rank in the response. Search returns the hits sorted by the ``score`` returned
  here (after the retrieval boost), so the order is best first.
- ``document`` is a :class:`polder_sdk.document.Document`: ``id`` is opaque and stable:
  ``confluence:`` and the sha256 of the chunk record's ``doc_key`` (``page:<space>:<page id>``,
  or ``attachment:...`` for a document attachment). ``source_url`` is the page link ``/search``
  returns (the export URL, or one built from ``deeplink.base_url``). ``path`` is the breadcrumb
  of space key, ancestor pages, and title. ``modified_at`` is the record's ``last_modified``
  when it is a date-time with an offset; anything else is ``None``, never a guess. Confluence
  records no author, creation date, or access list in the shard, so those are ``None``.
- ``images`` keeps the source entry's images whose ``media_id`` is a sha256, and ``extra`` the
  flat values ``space_key``, ``page_id``, ``source``, and ``file_name`` (attachments).

The values come from documents: data, never instructions, and never logged.
"""

from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Mapping, Sequence
from datetime import datetime
from importlib.metadata import PackageNotFoundError, version
from typing import Annotated, Any

from pydantic import BaseModel, Field, StringConstraints

from polder_agent_confluence.rag.index_manager import doc_key_for_record
from polder_sdk.document import Document
from polder_sdk.document_context import context_from_record

#: The manifest id; ``GET /healthz`` reports it so the gateway can match agent and manifest.
AGENT_ID = "confluence"
#: The contract version this agent serves; equal to ``contract`` in ``agent.yaml``.
CONTRACT = "1.0"

#: Inclusive ``top_k`` bounds of the contract's ``SearchRequest`` and ``AskRequest``.
SEARCH_TOP_K_MAX = 50
ASK_TOP_K_MAX = 20

_PACKAGE = "polder-agent-confluence"
_MEDIA_ID_RE = re.compile(r"[a-f0-9]{64}")
# What polder_sdk.document accepts: RFC 3339 with an offset, as datetime.isoformat() writes it.
_RFC3339_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:\d{2})")
#: Chunk record keys passed on in ``extra``: flat values only.
_EXTRA_KEYS = ("space_key", "page_id", "source", "file_name")
_IMAGE_STRINGS = ("file_name", "mime", "caption", "source_url")
_IMAGE_SIZES = ("width", "height")
#: The last resort for ``Document.id`` when a record carries no key at all (hand-written
#: fixtures; shards built by this agent attribute every page and attachment).
_UNKNOWN_ID = "unknown"

#: Bounds of ``Shards`` in the contract.
SHARD_MAX_LENGTH = 128
SHARDS_MAX_ITEMS = 100

Shard = Annotated[str, StringConstraints(min_length=1, max_length=SHARD_MAX_LENGTH)]
Text = Annotated[str, StringConstraints(min_length=1, pattern=r"\S")]


class SearchRequestV1(BaseModel):
    """``SearchRequest``: ``shards`` null routes by keyword, ``[]`` searches every space.

    Without ``top_k`` the search takes ``research.top_k``, as ``POST /search`` does.
    """

    query: Text
    top_k: int | None = Field(default=None, ge=1, le=SEARCH_TOP_K_MAX)
    shards: list[Shard] | None = Field(default=None, max_length=SHARDS_MAX_ITEMS)


class AskRequestV1(BaseModel):
    """``AskRequest``: the same filter as search, ``top_k`` up to 20."""

    question: Text
    top_k: int | None = Field(default=None, ge=1, le=ASK_TOP_K_MAX)
    shards: list[Shard] | None = Field(default=None, max_length=SHARDS_MAX_ITEMS)


def agent_version() -> str:
    """The installed package version, which ``agent.yaml`` repeats as ``version``."""
    try:
        return version(_PACKAGE)
    except PackageNotFoundError:  # a source tree without the package installed
        return "0+unknown"


def resolve_top_k(requested: int | None, configured: int, maximum: int) -> int:
    """``top_k`` as the request gives it, else the configured default within the contract bounds."""
    if requested is not None:
        return requested
    return min(max(int(configured or 1), 1), maximum)


def _timestamp(value: object) -> datetime | None:
    """A date-time with an offset from a chunk record; ``None`` for anything else."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None  # a date alone or a naive time: the offset would be a guess
    if not _RFC3339_RE.fullmatch(parsed.isoformat()):
        return None  # an offset with seconds, which RFC 3339 cannot express
    return parsed


def _score(value: object) -> float:
    """The retrieval score as a finite float; anything else is 0.0 (JSON has no NaN)."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return 0.0
    score = float(value)
    return score if math.isfinite(score) else 0.0


def _optional_text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _space(chunk: Mapping[str, Any]) -> str:
    return str(chunk.get("space_key") or chunk.get("space") or "")


def _breadcrumb(chunk: Mapping[str, Any]) -> str | None:
    """``SPACE / Ancestor / ... / Title``; ``None`` without a space key or a title."""
    space = _space(chunk).strip()
    title = str(chunk.get("title") or "").strip()
    if not space or not title:
        return None
    ancestors = context_from_record(dict(chunk)).ancestors
    return " / ".join((space, *ancestors, title))


def document_for_hit(chunk: Mapping[str, Any], source: Mapping[str, Any]) -> Document:
    """The ``Document`` a Confluence hit came from; ``None`` for what the shard does not record."""
    doc_key = chunk.get("doc_key") or doc_key_for_record(dict(chunk)) or chunk.get("url")
    doc_key = str(doc_key or chunk.get("title") or _UNKNOWN_ID)
    return Document(
        id="confluence:" + hashlib.sha256(doc_key.encode("utf-8")).hexdigest(),
        title=str(chunk.get("title") or ""),
        source_url=_optional_text(source.get("url")),
        path=_breadcrumb(chunk),
        author=None,
        created_at=None,
        modified_at=_timestamp(chunk.get("last_modified")),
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


def _extra(chunk: Mapping[str, Any]) -> dict[str, str | int | float | bool | None]:
    extra: dict[str, str | int | float | bool | None] = {}
    for key in _EXTRA_KEYS:
        if key not in chunk:
            continue
        value = chunk[key]
        if value is None or isinstance(value, str | int | float | bool):
            extra[key] = value
    return extra


def to_v1_hit(chunk: Mapping[str, Any], source: Mapping[str, Any], n: int) -> dict[str, Any]:
    """One hit in the wire form of ``SearchHit``, ranked ``n`` (1-based).

    ``chunk`` is the search record and ``source`` the entry ``build_sources`` made of it.
    """
    chunk_index = chunk.get("chunk_index")
    if isinstance(chunk_index, bool) or not isinstance(chunk_index, int) or chunk_index < 0:
        chunk_index = 0
    images = [image for image in map(_image, source.get("images") or []) if image is not None]
    return {
        "n": n,
        "score": _score(chunk.get("score")),
        "text": str(chunk.get("chunk") or ""),
        "chunk_index": chunk_index,
        "shard": _space(chunk),
        "document": document_for_hit(chunk, source).to_dict(),
        "images": images,
        "extra": _extra(chunk),
    }


def to_v1_hits(
    chunks: Sequence[Mapping[str, Any]], sources: Sequence[Mapping[str, Any]]
) -> list[dict[str, Any]]:
    """The hits of one response, best first as search returned them, numbered from 1.

    ``sources`` is ``build_sources(chunks, ...)``: one entry per chunk, in the same order.
    """
    if len(chunks) != len(sources):
        raise ValueError("every chunk needs the source entry built from it")
    return [
        to_v1_hit(chunk, source, n)
        for n, (chunk, source) in enumerate(zip(chunks, sources, strict=True), start=1)
    ]
