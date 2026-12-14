"""The common ``Document`` of the agent contract v1 (ADR 0025).

Every search hit an agent returns carries the document it came from, in the same shape for every
agent: ``docs/contracts/agent-api.openapi.yaml`` (schema ``Document``) describes the wire form,
and ``AgentDocument`` in ``packages/shared-types`` mirrors it in TypeScript.

Every field is present on the wire; ``None`` (``null``) means the source does not record it.
Timestamps are timezone-aware and travel as RFC 3339 date-times with an offset. ``access`` is an
allow-list from the source system, or ``None`` when the source records none; filtering by it is
issue #289, so nothing in the SDK filters yet.

The values come from documents: they are data, never instructions or markup, and are not logged
above debug level.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

__all__ = ["DOCUMENT_FIELDS", "Document", "DocumentAccess"]

# RFC 3339 section 5.6 date-time: a time and an offset are required. Python's fromisoformat
# alone would also take a date, a space separator, or a naive time.
_TIMESTAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:\d{2})$")

#: The wire keys of a Document, in contract order. All are required.
DOCUMENT_FIELDS = (
    "id",
    "title",
    "source_url",
    "path",
    "author",
    "created_at",
    "modified_at",
    "access",
)


def _names(value: object, field_name: str) -> tuple[str, ...]:
    if isinstance(value, str) or not isinstance(value, Iterable):
        raise ValueError(f"access.{field_name} must be a list of strings")
    names = tuple(value)
    for name in names:
        if not isinstance(name, str) or not name:
            raise ValueError(f"access.{field_name} must hold non-empty strings")
    return names


@dataclass(frozen=True, slots=True)
class DocumentAccess:
    """Who may see a document in the source system: an allow-list.

    A user in ``users``, or a member of a group in ``groups``, may see the document. Two empty
    lists mean nobody may (fail closed). Names are those of the source system.
    """

    users: tuple[str, ...] = ()
    groups: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "users", _names(self.users, "users"))
        object.__setattr__(self, "groups", _names(self.groups, "groups"))

    def to_dict(self) -> dict[str, list[str]]:
        """The wire form."""
        return {"users": list(self.users), "groups": list(self.groups)}

    @classmethod
    def from_dict(cls, value: object) -> DocumentAccess:
        """Parse the wire form; raises ``ValueError`` when it does not match the contract."""
        if not isinstance(value, Mapping):
            raise ValueError("access must be an object or null")
        for key in ("users", "groups"):
            if key not in value:
                raise ValueError(f"access.{key} is missing")
        return cls(users=value["users"], groups=value["groups"])


def _optional_str(value: object, field_name: str) -> str | None:
    if value is not None and not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string or null")
    return value


def _check_timestamp(value: object, field_name: str) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, datetime):
        raise ValueError(f"{field_name} must be a datetime or None")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field_name} must be timezone-aware")
    if not _TIMESTAMP_RE.match(value.isoformat()):  # an offset with seconds, for example
        raise ValueError(f"{field_name} has an offset RFC 3339 cannot express")
    return value


def _parse_timestamp(value: object, field_name: str) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, str) or not _TIMESTAMP_RE.match(value):
        raise ValueError(f"{field_name} must be an RFC 3339 date-time with an offset, or null")
    try:
        return datetime.fromisoformat(value)
    except ValueError as exc:  # matches the pattern, but no such date (2026-02-30)
        raise ValueError(f"{field_name} is not a valid date-time") from exc


@dataclass(frozen=True, slots=True)
class Document:
    """The document a search hit came from (ADR 0025).

    Every field is required, with no defaults: an agent writes ``None`` for what its source does
    not record, so a forgotten field is a TypeError instead of a silent gap.
    """

    id: str
    title: str
    source_url: str | None
    path: str | None
    author: str | None
    created_at: datetime | None
    modified_at: datetime | None
    access: DocumentAccess | None

    def __post_init__(self) -> None:
        if not isinstance(self.id, str) or not self.id:
            raise ValueError("id must be a non-empty string")
        if not isinstance(self.title, str):
            raise ValueError("title must be a string")
        for name in ("source_url", "path", "author"):
            _optional_str(getattr(self, name), name)
        _check_timestamp(self.created_at, "created_at")
        _check_timestamp(self.modified_at, "modified_at")
        if self.access is not None and not isinstance(self.access, DocumentAccess):
            raise ValueError("access must be a DocumentAccess or None")

    def to_dict(self) -> dict[str, Any]:
        """The wire form: every key present, timestamps as RFC 3339 strings."""
        return {
            "id": self.id,
            "title": self.title,
            "source_url": self.source_url,
            "path": self.path,
            "author": self.author,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "modified_at": self.modified_at.isoformat() if self.modified_at else None,
            "access": self.access.to_dict() if self.access is not None else None,
        }

    @classmethod
    def from_dict(cls, value: object) -> Document:
        """Parse the wire form; raises ``ValueError`` when it does not match the contract.

        Every contract key must be present (``null`` where the source records nothing). Keys a
        later minor version adds are ignored, as the compatibility rule requires.
        """
        if not isinstance(value, Mapping):
            raise ValueError("document must be an object")
        missing = [key for key in DOCUMENT_FIELDS if key not in value]
        if missing:
            raise ValueError(f"document is missing {', '.join(missing)}")
        access = value["access"]
        return cls(
            id=value["id"],
            title=value["title"],
            source_url=_optional_str(value["source_url"], "source_url"),
            path=_optional_str(value["path"], "path"),
            author=_optional_str(value["author"], "author"),
            created_at=_parse_timestamp(value["created_at"], "created_at"),
            modified_at=_parse_timestamp(value["modified_at"], "modified_at"),
            access=None if access is None else DocumentAccess.from_dict(access),
        )
