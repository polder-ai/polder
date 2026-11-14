"""Tests for polder_sdk.platform_config."""

from __future__ import annotations

from pathlib import Path

import pytest

from polder_sdk.env import UnresolvedEnvVarError
from polder_sdk.platform_config import (
    PlatformConfigError,
    load_section,
    load_value,
    platform_config_path,
)


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("POLDER_CONFIG", raising=False)
    # A data directory would put <data>/config/polder.yaml first in the lookup.
    monkeypatch.delenv("POLDER_DATA_DIR", raising=False)
    monkeypatch.setenv("POLDER_ROOT", str(tmp_path))


def test_env_override_wins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    custom = tmp_path / "custom.yaml"
    custom.write_text("fusion: {port: 9}\n", encoding="utf-8")
    (tmp_path / "polder.yaml").write_text("fusion: {port: 1}\n", encoding="utf-8")
    monkeypatch.setenv("POLDER_CONFIG", str(custom))

    assert platform_config_path() == custom
    assert load_section("fusion") == {"port": 9}


def test_env_override_to_missing_file_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("POLDER_CONFIG", "/nonexistent/polder.yaml")
    with pytest.raises(PlatformConfigError, match="missing file"):
        platform_config_path()


def test_local_file_before_example(tmp_path: Path) -> None:
    (tmp_path / "polder.example.yaml").write_text("rerank: {port: 2}\n", encoding="utf-8")
    assert load_section("rerank") == {"port": 2}

    (tmp_path / "polder.yaml").write_text("rerank: {port: 3}\n", encoding="utf-8")
    assert load_section("rerank") == {"port": 3}


def test_no_file_and_missing_section_yield_empty(tmp_path: Path) -> None:
    assert platform_config_path() is None
    assert load_section("fusion") == {}

    (tmp_path / "polder.yaml").write_text("other: {}\n", encoding="utf-8")
    assert load_section("fusion") == {}


def test_env_refs_resolved_per_section(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "polder.yaml").write_text(
        "fusion: {token: '${FUSION_TOKEN}'}\nmail: {password: '${UNSET_SECRET}'}\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("FUSION_TOKEN", "abc")
    monkeypatch.delenv("UNSET_SECRET", raising=False)

    assert load_section("fusion") == {"token": "abc"}
    with pytest.raises(UnresolvedEnvVarError):
        load_section("mail")


@pytest.mark.parametrize(
    ("content", "message"),
    [("fusion: [1, 2]\n", "must be a mapping"), ("- a\n- b\n", "top level"), (":\n  - [", "YAML")],
)
def test_invalid_content(tmp_path: Path, content: str, message: str) -> None:
    (tmp_path / "polder.yaml").write_text(content, encoding="utf-8")
    with pytest.raises(PlatformConfigError, match=message):
        load_section("fusion")


def test_load_value_reads_a_top_level_setting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert load_value("language") is None

    (tmp_path / "polder.yaml").write_text("fusion: {port: 1}\n", encoding="utf-8")
    assert load_value("language") is None

    (tmp_path / "polder.yaml").write_text(
        "language: '${UI_LANGUAGE:-en}'\nfusion: {port: 1}\n", encoding="utf-8"
    )
    monkeypatch.setenv("UI_LANGUAGE", "nl")
    assert load_value("language") == "nl"


@pytest.mark.parametrize("content", ["language: {code: nl}\n", "language: [nl]\n"])
def test_load_value_rejects_a_section(tmp_path: Path, content: str) -> None:
    (tmp_path / "polder.yaml").write_text(content, encoding="utf-8")
    with pytest.raises(PlatformConfigError, match="single value"):
        load_value("language")
