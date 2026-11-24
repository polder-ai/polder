"""Tests for GET /tools and the tool message catalogs."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

import polder_document_tools.app as tools_app
from polder_document_tools import tools as tools_mod
from polder_sdk.locale import load_catalog

PACKAGE = "polder_document_tools"


def test_tools_registry_lists_pdf_origin(client):
    response = client.get("/tools")
    assert response.status_code == 200
    body = response.json()
    assert [t["id"] for t in body["tools"]] == ["pdf-origin"]
    tool = body["tools"][0]
    # camelCase wire shape, language-neutral field names
    assert set(tool) == {
        "id",
        "label",
        "description",
        "supportedMime",
        "kind",
        "estimatedSeconds",
        "extractionVersion",
    }
    assert tool["label"] == "Determine countries of origin and dispatch"
    assert tool["description"]
    assert tool["supportedMime"] == ["application/pdf"]
    assert tool["kind"] == "deterministic"
    assert isinstance(tool["estimatedSeconds"], int)
    assert tool["extractionVersion"] == 1


def test_tool_texts_follow_the_language_setting(monkeypatch, service_token):
    monkeypatch.setenv("POLDER_DOCUMENT_TOOLS_LANGUAGE", "nl")
    expected = load_catalog(PACKAGE, "nl")
    headers = {"Authorization": f"Bearer {service_token}"}
    with TestClient(tools_app.app, headers=headers) as client:
        tool = client.get("/tools").json()["tools"][0]
    assert tool["label"] == expected.get("tools.pdf-origin.label")
    assert tool["description"] == expected.get("tools.pdf-origin.description")
    assert tool["label"] != load_catalog(PACKAGE, "en").get("tools.pdf-origin.label")


def test_unsupported_language_fails_at_startup(monkeypatch):
    monkeypatch.setenv("POLDER_DOCUMENT_TOOLS_LANGUAGE", "xx")
    with pytest.raises(FileNotFoundError, match="xx"), TestClient(tools_app.app):
        pass


@pytest.mark.parametrize("language", ["en", "nl"])
def test_every_registered_tool_has_texts_in_every_language(language):
    catalog = load_catalog(PACKAGE, language)
    for tool in tools_mod.REGISTRY.values():
        assert catalog.get(tool.metadata.label_key)
        assert catalog.get(tool.metadata.description_key)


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
