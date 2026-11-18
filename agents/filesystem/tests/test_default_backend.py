"""The classifier runs on the llama-server that already runs, not on Ollama, by default (#51).

A fresh install copies config.example.yaml, so its backend is the default. An ingest profile has
no inference server (run-all starts it on serving machines only) and keeps Ollama through its
overlay. A serving profile never sets the backend: an overlay wins over an existing config.yaml,
so setting it there would switch the backend under a user who chose the other one.

    uv run pytest agents/filesystem/tests/test_default_backend.py -q
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from polder_agent_filesystem.config import load_config

AGENT_DIR = Path(__file__).resolve().parents[1]
EXAMPLE_CONFIG = AGENT_DIR / "config.example.yaml"
PROFILES_DIR = AGENT_DIR.parents[1] / "profiles"
PROFILE_FILES = sorted([*PROFILES_DIR.glob("*.yaml"), *PROFILES_DIR.glob("community/*.yaml")])


def _profile(path: Path) -> dict[str, Any]:
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(document, dict), path
    return document


def _role(path: Path) -> str:
    return str(_profile(path)["profile"]["role"])


def _classifier_overlay(path: Path) -> dict[str, Any]:
    components = _profile(path).get("components") or {}
    return ((components.get("filesystem") or {}).get("classifier")) or {}


def _by_role(role: str) -> list[Path]:
    return [path for path in PROFILE_FILES if _role(path) == role]


def _load_with(path: Path, monkeypatch):
    monkeypatch.setenv("POLDER_PROFILES_DIR", str(path.parent))
    monkeypatch.setenv("POLDER_PROFILE", path.stem)
    monkeypatch.delenv("POLDER_PROFILE_STRICT", raising=False)
    return load_config(EXAMPLE_CONFIG)


def _ids(path: Path) -> str:
    return path.stem


def test_both_roles_have_profiles():
    assert _by_role("ingest")
    assert _by_role("serving")


def test_the_example_config_classifies_through_the_openai_backend():
    settings = load_config(EXAMPLE_CONFIG)

    assert settings.classifier.backend == "openai"
    # The inference server run-all starts on a serving machine.
    assert settings.classifier.openai_base_url == "http://127.0.0.1:8005"
    assert settings.classifier.openai_allow_remote is False


@pytest.mark.parametrize("path", _by_role("ingest"), ids=_ids)
def test_an_ingest_profile_keeps_ollama(path, monkeypatch):
    assert _classifier_overlay(path).get("backend") == "ollama"

    assert _load_with(path, monkeypatch).classifier.backend == "ollama"


@pytest.mark.parametrize("path", _by_role("serving"), ids=_ids)
def test_a_serving_profile_leaves_the_backend_to_the_config(path, monkeypatch):
    assert "backend" not in _classifier_overlay(path)

    assert _load_with(path, monkeypatch).classifier.backend == "openai"


@pytest.mark.parametrize("path", _by_role("serving"), ids=_ids)
def test_a_serving_profile_keeps_classifier_requests_off_the_answers(path):
    # The classifier shares the inference server with /ask: more parallel requests than the
    # example's 2 slow the answers down.
    assert _classifier_overlay(path).get("max_concurrent_classify", 2) <= 2


@pytest.mark.parametrize("path", PROFILE_FILES, ids=_ids)
def test_every_profile_still_applies_to_the_example_config(path, monkeypatch):
    # Strict overlay: a key the example config lacks would raise ProfileKeyError.
    settings = _load_with(path, monkeypatch)

    assert settings.classifier.backend in ("ollama", "openai")
