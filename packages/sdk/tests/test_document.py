"""The common Document of the agent contract v1 (ADR 0025) and its OpenAPI description."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
import yaml

from polder_sdk.document import DOCUMENT_FIELDS, Document, DocumentAccess

CONTRACT = Path(__file__).resolve().parents[3] / "docs" / "contracts" / "agent-api.openapi.yaml"


def _wire(**overrides: Any) -> dict[str, Any]:
    value: dict[str, Any] = {
        "id": "handbook/onboarding.md",
        "title": "Onboarding checklist",
        "source_url": "https://wiki.example.test/pages/42",
        "path": "Handbook / Onboarding checklist",
        "author": "alice",
        "created_at": "2026-03-01T09:30:00Z",
        "modified_at": "2026-03-02T10:00:00.250+01:00",
        "access": {"users": ["alice"], "groups": ["staff"]},
    }
    value.update(overrides)
    return value


def _unknown(**overrides: Any) -> Document:
    """A Document whose source records nothing beyond id and title; every field written out."""
    fields: dict[str, Any] = {
        "id": "a",
        "title": "b",
        "source_url": None,
        "path": None,
        "author": None,
        "created_at": None,
        "modified_at": None,
        "access": None,
    }
    fields.update(overrides)
    return Document(**fields)


def test_round_trip_keeps_every_field() -> None:
    doc = Document.from_dict(_wire())

    assert doc.created_at == datetime(2026, 3, 1, 9, 30, tzinfo=UTC)
    assert doc.access == DocumentAccess(users=("alice",), groups=("staff",))
    again = Document.from_dict(doc.to_dict())
    assert again == doc
    assert list(doc.to_dict()) == list(DOCUMENT_FIELDS)


def test_unknown_metadata_is_null_and_still_present_on_the_wire() -> None:
    doc = _unknown(id="PROJ-12", title="Login fails")

    wire = doc.to_dict()

    assert set(wire) == set(DOCUMENT_FIELDS)
    assert all(wire[key] is None for key in DOCUMENT_FIELDS if key not in ("id", "title"))
    assert Document.from_dict(wire) == doc


def test_empty_access_lists_stay_distinct_from_no_access_list() -> None:
    # Empty lists mean nobody may see the document (fail closed); null means the source
    # records no list. Collapsing one into the other would open or hide documents.
    nobody = Document.from_dict(_wire(access={"users": [], "groups": []}))
    unrecorded = Document.from_dict(_wire(access=None))

    assert nobody.access == DocumentAccess()
    assert nobody.to_dict()["access"] == {"users": [], "groups": []}
    assert unrecorded.access is None
    assert unrecorded.to_dict()["access"] is None


def test_keys_from_a_later_minor_version_are_ignored() -> None:
    assert Document.from_dict(_wire(language="nl")) == Document.from_dict(_wire())


@pytest.mark.parametrize("key", DOCUMENT_FIELDS)
def test_every_field_is_required_in_code(key: str) -> None:
    # No defaults: access=None must be written out, so an agent cannot forget it.
    fields = {name: None for name in DOCUMENT_FIELDS} | {"id": "a", "title": "b"}
    del fields[key]

    with pytest.raises(TypeError, match=key):
        Document(**fields)


@pytest.mark.parametrize("key", DOCUMENT_FIELDS)
def test_every_contract_key_is_required(key: str) -> None:
    wire = _wire()
    del wire[key]

    with pytest.raises(ValueError, match=key):
        Document.from_dict(wire)


@pytest.mark.parametrize(
    "value",
    [
        "2026-03-01",  # a date alone
        "2026-03-01T09:30:00",  # no offset
        "2026-03-01 09:30:00Z",  # space separator
        "2026-03-01t09:30:00z",  # lowercase: not every parser takes it
        "2026-02-30T09:30:00Z",  # no such day
        "yesterday",
        1767225600,
    ],
)
def test_timestamps_must_be_rfc3339_with_an_offset(value: object) -> None:
    with pytest.raises(ValueError, match="modified_at"):
        Document.from_dict(_wire(modified_at=value))


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"id": ""}, "id"),
        ({"id": 42}, "id"),
        ({"title": None}, "title"),
        ({"author": ["alice"]}, "author"),
        ({"source_url": 1}, "source_url"),
        ({"access": "staff"}, "access"),
        ({"access": {"users": ["alice"]}}, "access.groups"),
        ({"access": {"users": "alice", "groups": []}}, "access.users"),
        ({"access": {"users": [""], "groups": []}}, "access.users"),
        ({"access": {"users": [], "groups": [7]}}, "access.groups"),
    ],
)
def test_wrong_types_are_rejected(overrides: dict[str, Any], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        Document.from_dict(_wire(**overrides))


def test_naive_datetimes_are_rejected_in_code() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        _unknown(created_at=datetime(2026, 3, 1, 9, 30))


def test_offsets_with_seconds_are_rejected_in_code() -> None:
    odd = timezone(timedelta(hours=5, minutes=30, seconds=15))
    with pytest.raises(ValueError, match="created_at"):
        _unknown(created_at=datetime(2026, 3, 1, tzinfo=odd))


def _schemas() -> dict[str, Any]:
    spec = yaml.safe_load(CONTRACT.read_text(encoding="utf-8"))
    schemas: dict[str, Any] = spec["components"]["schemas"]
    return schemas


def test_openapi_document_schema_matches_the_python_mirror() -> None:
    # The OpenAPI description is the contract; this keeps the SDK type in step with it.
    schema = _schemas()["Document"]

    assert tuple(schema["properties"]) == DOCUMENT_FIELDS
    assert schema["required"] == list(DOCUMENT_FIELDS)


def test_openapi_access_schema_matches_the_python_mirror() -> None:
    schema = _schemas()["DocumentAccess"]

    assert set(schema["properties"]) == {"users", "groups"} == set(DocumentAccess().to_dict())
    assert sorted(schema["required"]) == ["groups", "users"]


def test_openapi_timestamp_pattern_is_the_one_the_sdk_enforces() -> None:
    from polder_sdk import document

    assert _schemas()["Timestamp"]["pattern"] == document._TIMESTAMP_RE.pattern
