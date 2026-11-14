"""Tests for tools/agent_discovery.py: config lookup and state paths in both layouts.

The maintenance tools (checkpoint-dbs, prune-media, media-stats) must see the same database and
media directory the running agent uses. Offline; files live in tmp_path.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from agent_discovery import configured_path, load_agent_config, resolve_config_path

_AWKWARD = Path("Zoë Müller") / "App Data" / "Polder"
_CONFIG = 'storage:\n  database_path: "data/jira.db"\nmedia:\n  dir: "data/media"\n'


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    for name in ("POLDER_DATA_DIR", "POLDER_PROFILE", "POLDER_JIRA_CONFIG"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def root(tmp_path) -> Path:
    agent = tmp_path / "repo" / "agents" / "jira"
    agent.mkdir(parents=True)
    (agent / "agent.yaml").write_text("id: jira\n", encoding="utf-8")
    (agent / "config.yaml").write_text(_CONFIG, encoding="utf-8")
    return tmp_path / "repo"


def test_checkout_mode_resolves_against_the_config_directory(root):
    config = load_agent_config(root, "jira")
    agent = root / "agents" / "jira"
    assert config.path == agent / "config.yaml"
    assert configured_path(config, "storage", "database_path") == agent / "data" / "jira.db"
    assert configured_path(config, "media", "dir") == agent / "data" / "media"


def test_a_data_dir_moves_the_state_and_its_config_comes_first(root, tmp_path, monkeypatch):
    data = tmp_path / _AWKWARD
    monkeypatch.setenv("POLDER_DATA_DIR", str(data))

    # The checkout's config still counts until setup wrote one into the data directory ...
    assert resolve_config_path(root, "jira") == root / "agents" / "jira" / "config.yaml"
    target = data / "config" / "agents" / "jira" / "config.yaml"
    target.parent.mkdir(parents=True)
    target.write_text(_CONFIG, encoding="utf-8")
    # ... which then wins, like it does for the agent itself.
    assert resolve_config_path(root, "jira") == target

    config = load_agent_config(root, "jira")
    index = data / "index" / "jira"
    assert configured_path(config, "storage", "database_path") == index / "jira.db"
    assert configured_path(config, "media", "dir") == index / "media"
