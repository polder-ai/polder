"""Tests for the settings: defaults, platform config section, env precedence, loopback."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError
from pydantic.alias_generators import to_snake

from polder_document_tools.config import DocumentToolsSettings, get_settings
from polder_sdk.platform_config import load_section

EXAMPLE = Path(__file__).resolve().parents[3] / "polder.example.yaml"


def _write_platform_config(root: Path, text: str) -> None:
    (root / "polder.yaml").write_text(text, encoding="utf-8")


def test_defaults_without_config_file(monkeypatch):
    monkeypatch.delenv("POLDER_DOCUMENT_TOOLS_UPLOAD_DIR")
    monkeypatch.delenv("POLDER_DOCUMENT_TOOLS_ENABLED_TOOLS")
    settings = get_settings()
    assert settings.host == "127.0.0.1"
    assert settings.port == 8007
    assert settings.max_file_size_mb == 25
    assert settings.max_file_size_bytes == 25 * 1024 * 1024
    assert settings.allowed_mime_types == ["application/pdf"]
    assert settings.job_retention_minutes == 30
    assert settings.janitor_interval_seconds == 30
    assert settings.upload_dir == ""
    assert settings.language == "en"
    # pdf-origin is an optional example: only pdf-info is offered by default.
    assert settings.enabled_tools == ["pdf-info"]


def test_platform_section_uses_camel_case_keys(tmp_path, monkeypatch):
    monkeypatch.delenv("POLDER_DOCUMENT_TOOLS_ENABLED_TOOLS")
    _write_platform_config(
        tmp_path,
        "documentTools:\n  port: 9007\n  maxFileSizeMb: 5\n  jobRetentionMinutes: 10\n"
        "  janitorIntervalSeconds: 5\n  language: nl\n  allowedMimeTypes: [application/pdf]\n"
        "  enabledTools: [pdf-origin, pdf-info]\n",
    )
    settings = get_settings()
    assert settings.port == 9007
    assert settings.max_file_size_mb == 5
    assert settings.job_retention_minutes == 10
    assert settings.janitor_interval_seconds == 5
    assert settings.language == "nl"
    assert settings.enabled_tools == ["pdf-origin", "pdf-info"]


def test_other_sections_are_ignored(tmp_path):
    _write_platform_config(tmp_path, "rerank:\n  port: 1\n")
    assert get_settings().port == 8007


def test_env_wins_over_platform_config(tmp_path, monkeypatch):
    _write_platform_config(tmp_path, "documentTools:\n  port: 9007\n  maxFileSizeMb: 5\n")
    monkeypatch.setenv("POLDER_DOCUMENT_TOOLS_PORT", "9999")
    settings = get_settings()
    assert settings.port == 9999
    assert settings.max_file_size_mb == 5


def test_mime_types_from_environment_are_json(monkeypatch):
    monkeypatch.setenv(
        "POLDER_DOCUMENT_TOOLS_ALLOWED_MIME_TYPES", '["application/pdf", "text/x-test"]'
    )
    assert get_settings().allowed_mime_types == ["application/pdf", "text/x-test"]
    monkeypatch.setenv("POLDER_DOCUMENT_TOOLS_ENABLED_TOOLS", '["pdf-origin"]')
    assert get_settings().enabled_tools == ["pdf-origin"]


@pytest.mark.parametrize("host", ["127.0.0.1", "127.0.0.2", "::1", "localhost"])
def test_loopback_hosts_are_accepted(host, monkeypatch):
    monkeypatch.setenv("POLDER_DOCUMENT_TOOLS_HOST", host)
    assert get_settings().host == host


@pytest.mark.parametrize("host", ["0.0.0.0", "203.0.113.7", "tools.example.test", ""])
def test_non_loopback_host_is_rejected(host, monkeypatch):
    monkeypatch.setenv("POLDER_DOCUMENT_TOOLS_HOST", host)
    with pytest.raises(ValidationError, match="loopback"):
        get_settings()


def test_non_loopback_host_in_platform_config_is_rejected(tmp_path):
    _write_platform_config(tmp_path, "documentTools:\n  host: 0.0.0.0\n")
    with pytest.raises(ValidationError, match="loopback"):
        get_settings()


@pytest.mark.parametrize("language", ["../etc", "english", "e", ""])
def test_invalid_language_is_rejected(language, monkeypatch):
    monkeypatch.setenv("POLDER_DOCUMENT_TOOLS_LANGUAGE", language)
    with pytest.raises(ValidationError):
        get_settings()


def test_example_section_covers_every_setting():
    section = load_section("documentTools", EXAMPLE)
    values = {to_snake(key): value for key, value in section.items()}
    assert set(values) == set(DocumentToolsSettings.model_fields)
    # The shipped example must itself be a valid configuration.
    assert DocumentToolsSettings(**values).language == "en"
    # The example ships the default tool set: pdf-origin stays opt-in.
    assert values["enabled_tools"] == ["pdf-info"]
