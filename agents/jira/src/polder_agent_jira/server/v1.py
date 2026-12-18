"""The agent contract v1 (ADR 0025) for the Jira agent: request models and hit mapping.

The ``/v1`` routes in :mod:`polder_agent_jira.server.app` run the same search, synthesis, and
media logic as the unversioned routes; this module only translates. The contract is
``docs/contracts/agent-api.openapi.yaml``.

How a hit from :func:`polder_agent_jira.rag.search.search` becomes a ``SearchHit``:

- ``text`` is the chunk, ``shard`` the hit's project key (the manifest's ``shard_unit``), and
  ``n`` the 1-based rank in the response, the ``[n]`` of ``/v1/ask``.
- ``document`` is a :class:`polder_sdk.document.Document`: ``id`` is opaque and stable: ``jira:``
  and the sha256 of the shard record's ``doc_key`` (``issue:<issue key>``). ``title`` is the
  issue key and the summary, ``source_url`` the browse link under ``deeplink.base_url``, and
  ``path`` the issue key, the human-readable location the contract names for an issue.
  ``author``, ``created_at``, and ``modified_at`` come from the record's ``reporter``,
  ``created``, and ``updated`` when they are there and usable. A Jira backup writes its times
  without an offset, in the Jira server's own time zone, which the backup does not record:
  such a value becomes ``None``, never a guess. Jira records no access list this agent reads,
  so ``access`` is ``None``.
- ``images`` keeps the descriptors whose ``media_id`` is a sha256, with their attachment deep
  link as ``source_url`` when the route resolved one, and ``extra`` the flat Jira values
  ``issue_key``, ``project_key``, ``status``, ``issue_type``, and ``updated`` (as the backup
  wrote it).

The values come from issues: data, never instructions, and never logged.
"""

from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Mapping
from datetime import datetime
from importlib.metadata import PackageNotFoundError, version
from typing import Annotated, Any
from urllib.parse import quote

from pydantic import BaseModel, Field, StringConstraints

from polder_agent_jira.rag.index_manager import doc_key_for_record
from polder_sdk.document import Document

#: The manifest id; ``GET /healthz`` reports it so the gateway can match agent and manifest.
AGENT_ID = "jira"
#: The contract version this agent serves; equal to ``contract`` in ``agent.yaml``.
CONTRACT = "1.0"

#: Inclusive ``top_k`` maxima of ``SearchRequest`` and ``AskRequest``.
SEARCH_TOP_K_MAX = 50
ASK_TOP_K_MAX = 20

_PACKAGE = "polder-agent-jira"
_MEDIA_ID_RE = re.compile(r"[a-f0-9]{64}")
#: Shard record keys passed on in ``extra``: flat values only.
_EXTRA_KEYS = ("issue_key", "project_key", "status", "issue_type", "updated")
_IMAGE_STRINGS = ("file_name", "mime", "caption", "source_url")
_IMAGE_SIZES = ("width", "height")
#: The last resort for ``Document.id`` when a shard record has neither ``doc_key`` nor
#: ``issue_key`` (hand-written fixtures; shards built by this agent always have both).
_UNKNOWN_ID = "unknown"

#: Bounds on the shard filter of a request, in the contract's spirit of bounded input.
SHARD_MAX_LENGTH = 128
SHARDS_MAX_ITEMS = 100

Shard = Annotated[str, StringConstraints(min_length=1, max_length=SHARD_MAX_LENGTH)]
Shards = Annotated[list[Shard], Field(max_length=SHARDS_MAX_ITEMS)]
Text = Annotated[str, StringConstraints(min_length=1, pattern=r"\S")]


class SearchRequestV1(BaseModel):
    """``SearchRequest``: ``shards`` null routes by keyword, ``[]`` searches every project.

    Without ``top_k`` the route uses ``research.top_k``, as ``/search`` does.
    """

    query: Text
    top_k: int | None = Field(default=None, ge=1, le=SEARCH_TOP_K_MAX)
    shards: Shards | None = None


class AskRequestV1(BaseModel):
    """``AskRequest``: the same filter as search, ``top_k`` up to 20."""

    question: Text
    top_k: int | None = Field(default=None, ge=1, le=ASK_TOP_K_MAX)
    shards: Shards | None = None


def agent_version() -> str:
    """The installed package version, which ``agent.yaml`` repeats as ``version``."""
    try:
        return version(_PACKAGE)
    except PackageNotFoundError:  # a source tree without the package installed
        return "0+unknown"


def resolve_top_k(requested: int | None, configured: int, maximum: int) -> int:
    """``top_k`` of a v1 request, else ``research.top_k`` kept within the contract's bounds."""
    if requested is not None:
        return requested
    return max(1, min(configured, maximum))


def _optional_text(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value or None


def _from_iso(value: object) -> datetime | None:
    """An ISO 8601 date-time with an offset; ``None`` for anything else.

    The Jira backup form (``2026-01-02 11:00:00.0``) has no offset and so gives ``None``; the
    REST form (``2026-01-02T11:00:00.000+0100``) parses. An offset RFC 3339 cannot write (one
    with seconds) also gives ``None``, so one odd value never fails a whole search.
    """
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    offset = parsed.utcoffset()
    if offset is None or offset.total_seconds() % 60 != 0:
        return None
    return parsed


def _issue_key(hit: Mapping[str, Any]) -> str | None:
    return _optional_text(hit.get("issue_key"))


def _title(hit: Mapping[str, Any]) -> str:
    key = _issue_key(hit)
    summary = _optional_text(hit.get("summary"))
    if key and summary:
        return f"{key}: {summary}"
    return key or summary or ""


def shard_for_hit(hit: Mapping[str, Any]) -> str:
    """The project a hit belongs to: its ``project_key``, else the prefix of its issue key."""
    project = _optional_text(hit.get("project_key"))
    if project:
        return project
    key = _issue_key(hit)
    if key and "-" in key:
        return key.rsplit("-", 1)[0]
    return ""


def document_for_hit(hit: Mapping[str, Any], deeplink_base: str = "") -> Document:
    """The ``Document`` an issue hit came from; ``None`` for what the record does not hold."""
    key = _issue_key(hit)
    doc_key = hit.get("doc_key") or doc_key_for_record(dict(hit))
    doc_key = str(doc_key or hit.get("summary") or _UNKNOWN_ID)
    base = deeplink_base.strip().rstrip("/")
    return Document(
        id="jira:" + hashlib.sha256(doc_key.encode("utf-8")).hexdigest(),
        title=_title(hit),
        source_url=f"{base}/{quote(key, safe='')}" if base and key else None,
        path=key,
        author=_optional_text(hit.get("reporter")),
        created_at=_from_iso(hit.get("created")),
        modified_at=_from_iso(hit.get("updated")),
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


def _score(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return 0.0
    score = float(value)
    return score if math.isfinite(score) else 0.0


def to_v1_hit(hit: Mapping[str, Any], n: int, deeplink_base: str = "") -> dict[str, Any]:
    """One search hit in the wire form of ``SearchHit``, ranked ``n`` (1-based)."""
    chunk_index = hit.get("chunk_index")
    if isinstance(chunk_index, bool) or not isinstance(chunk_index, int) or chunk_index < 0:
        chunk_index = 0
    images = [image for image in map(_image, hit.get("images") or []) if image is not None]
    return {
        "n": n,
        "score": _score(hit.get("score")),
        "text": str(hit.get("chunk") or ""),
        "chunk_index": chunk_index,
        "shard": shard_for_hit(hit),
        "document": document_for_hit(hit, deeplink_base).to_dict(),
        "images": images,
        "extra": _extra(hit),
    }


def to_v1_hits(hits: list[dict[str, Any]], deeplink_base: str = "") -> list[dict[str, Any]]:
    """The hits of one response, best first as search returned them, numbered from 1."""
    return [to_v1_hit(hit, n, deeplink_base) for n, hit in enumerate(hits, start=1)]
