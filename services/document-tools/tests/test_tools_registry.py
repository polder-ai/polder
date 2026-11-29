"""Tests for GET /tools and the tool message catalogs."""

from __future__ import annotations

import re
from pathlib import Path
from typing import get_args

import pytest
from fastapi.testclient import TestClient

import polder_document_tools.app as tools_app
from polder_document_tools import tools as tools_mod
from polder_document_tools.schema import (
    DocumentToolFieldKind,
    DocumentToolSpec,
    ResultColumnSpec,
    ResultFieldSpec,
)
from polder_sdk.locale import load_catalog, parse_catalog

PACKAGE = "polder_document_tools"
SHARED_TYPES = (
    Path(__file__).resolve().parents[3] / "packages" / "shared-types" / "src" / "index.ts"
)


def _client(token: str) -> TestClient:
    return TestClient(tools_app.app, headers={"Authorization": f"Bearer {token}"})


def test_only_pdf_info_is_offered_by_default(monkeypatch, service_token):
    monkeypatch.delenv("POLDER_DOCUMENT_TOOLS_ENABLED_TOOLS")
    with _client(service_token) as client:
        body = client.get("/tools").json()
    assert [t["id"] for t in body["tools"]] == ["pdf-info"]


def test_a_tool_that_is_not_enabled_cannot_be_run(monkeypatch, service_token, make_pdf):
    monkeypatch.delenv("POLDER_DOCUMENT_TOOLS_ENABLED_TOOLS")
    with _client(service_token) as client:
        response = client.post(
            "/extract",
            files={"file": ("d.pdf", make_pdf(["Country of origin: Germany"]), "application/pdf")},
            data={"tool_id": "pdf-origin"},
        )
        assert response.status_code == 404
        # Refused before anything touched the disk.
        upload_dir = tools_app.state.upload_dir
        assert upload_dir is not None
        assert list(upload_dir.glob("*.bin")) == []


def test_enabled_tools_are_listed_in_the_configured_order(monkeypatch, service_token):
    monkeypatch.setenv("POLDER_DOCUMENT_TOOLS_ENABLED_TOOLS", '["pdf-origin", "pdf-info"]')
    with _client(service_token) as client:
        body = client.get("/tools").json()
    assert [t["id"] for t in body["tools"]] == ["pdf-origin", "pdf-info"]


def test_an_unknown_enabled_tool_fails_at_startup(monkeypatch):
    monkeypatch.setenv("POLDER_DOCUMENT_TOOLS_ENABLED_TOOLS", '["pdf-info", "pdf-nope"]')
    with pytest.raises(ValueError, match="pdf-nope"), TestClient(tools_app.app):
        pass


def test_tools_registry_wire_shape(client):
    response = client.get("/tools")
    assert response.status_code == 200
    tools = {t["id"]: t for t in response.json()["tools"]}
    tool = tools["pdf-origin"]
    # camelCase wire shape, language-neutral field names
    assert set(tool) == {
        "id",
        "label",
        "description",
        "supportedMime",
        "kind",
        "estimatedSeconds",
        "extractionVersion",
        "result",
    }
    assert tool["label"] == "Determine countries of origin and dispatch"
    assert tool["description"]
    assert tool["supportedMime"] == ["application/pdf"]
    assert tool["kind"] == "deterministic"
    assert isinstance(tool["estimatedSeconds"], int)
    assert tool["extractionVersion"] == 1
    # The result description: no columns key on fields that are not tables.
    assert tool["result"] == {
        "fields": [
            {"key": "originCountries", "label": "Country of origin", "kind": "countries"},
            {"key": "dispatchCountries", "label": "Country of dispatch", "kind": "countries"},
        ]
    }
    assert [(f["key"], f["kind"]) for f in tools["pdf-info"]["result"]["fields"]] == [
        ("title", "text"),
        ("author", "text"),
        ("pageCount", "number"),
        ("created", "date"),
        ("modified", "date"),
        ("hasTextLayer", "boolean"),
        ("wordCount", "number"),
        ("pagesRead", "number"),
    ]


def test_a_table_field_carries_its_columns():
    spec = DocumentToolSpec(
        id="demo",
        supported_mime=("application/pdf",),
        kind="deterministic",
        estimated_seconds=1,
        extraction_version=1,
        result_fields=(
            ResultFieldSpec("summary", "text"),
            ResultFieldSpec(
                "lines",
                "table",
                columns=(ResultColumnSpec("name"), ResultColumnSpec("amount", "number")),
            ),
        ),
    )
    catalog = parse_catalog(
        "tools:\n  demo:\n    label: Demo\n    description: A demo.\n"
        "    fields: {summary: Summary, lines: Lines}\n"
        "    columns: {lines: {name: Name, amount: Amount}}\n",
        "en",
    )
    described = tools_mod.describe(spec, catalog)
    assert described.model_dump(by_alias=True, exclude_none=True)["result"] == {
        "fields": [
            {"key": "summary", "label": "Summary", "kind": "text"},
            {
                "key": "lines",
                "label": "Lines",
                "kind": "table",
                "columns": [
                    {"key": "name", "label": "Name", "kind": "text"},
                    {"key": "amount", "label": "Amount", "kind": "number"},
                ],
            },
        ]
    }


def test_columns_are_required_for_and_only_for_a_table():
    with pytest.raises(ValueError, match="columns"):
        ResultFieldSpec("lines", "table")
    with pytest.raises(ValueError, match="columns"):
        ResultFieldSpec("name", "text", columns=(ResultColumnSpec("x"),))


def test_field_kinds_match_the_typescript_contract():
    source = SHARED_TYPES.read_text(encoding="utf-8")
    match = re.search(r"DOCUMENT_TOOL_FIELD_KINDS\s*=\s*\[([^\]]*)\]", source)
    assert match is not None
    assert re.findall(r"'([a-z-]+)'", match.group(1)) == list(get_args(DocumentToolFieldKind))


def test_tool_texts_follow_the_language_setting(monkeypatch, service_token):
    monkeypatch.setenv("POLDER_DOCUMENT_TOOLS_LANGUAGE", "nl")
    expected = load_catalog(PACKAGE, "nl")
    headers = {"Authorization": f"Bearer {service_token}"}
    with TestClient(tools_app.app, headers=headers) as client:
        tools = {t["id"]: t for t in client.get("/tools").json()["tools"]}
    tool = tools["pdf-origin"]
    assert tool["label"] == expected.get("tools.pdf-origin.label")
    assert tool["description"] == expected.get("tools.pdf-origin.description")
    assert tool["label"] != load_catalog(PACKAGE, "en").get("tools.pdf-origin.label")
    field = tools["pdf-info"]["result"]["fields"][0]
    assert field["label"] == expected.get("tools.pdf-info.fields.title")
    assert field["label"] != load_catalog(PACKAGE, "en").get("tools.pdf-info.fields.title")


def test_unsupported_language_fails_at_startup(monkeypatch):
    monkeypatch.setenv("POLDER_DOCUMENT_TOOLS_LANGUAGE", "xx")
    with pytest.raises(FileNotFoundError, match="xx"), TestClient(tools_app.app):
        pass


@pytest.mark.parametrize("language", ["en", "nl"])
def test_every_registered_tool_has_texts_in_every_language(language):
    catalog = load_catalog(PACKAGE, language)
    for tool in tools_mod.REGISTRY.values():
        spec = tool.metadata
        assert catalog.get(spec.label_key)
        assert catalog.get(spec.description_key)
        assert spec.result_fields, f"{spec.id} declares no result fields"
        for field in spec.result_fields:
            assert catalog.get(spec.field_label_key(field.key))
            for column in field.columns:
                assert catalog.get(spec.column_label_key(field.key, column.key))


def test_languages_define_the_same_keys():
    english = load_catalog(PACKAGE, "en").messages
    dutch = load_catalog(PACKAGE, "nl").messages
    assert set(dutch) == set(english)


def test_healthz(client):
    response = client.get("/healthz")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["service"] == "polder-document-tools"
    assert body["version"]
