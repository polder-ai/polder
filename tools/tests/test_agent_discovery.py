"""Tests for tools/agent_discovery.py: config lookup and state paths in both layouts.

The maintenance tools (checkpoint-dbs, prune-media, media-stats) must see the same database and
media directory the running agent uses. Offline; files live in tmp_path.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

import agent_discovery
from agent_discovery import (
    configured_path,
    discover_agents,
    load_agent_config,
    manifest_problem,
    resolve_config_path,
    skipped_agents,
)

GATEWAY_MANIFESTS = (
    Path(__file__).resolve().parents[2] / "apps" / "api" / "src" / "config" / "agent-manifests.ts"
)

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


def _manifest(root: Path, folder: str, text: str) -> Path:
    agent = root / "agents" / folder
    agent.mkdir(parents=True, exist_ok=True)
    (agent / "agent.yaml").write_bytes(text.encode("utf-8"))  # exact bytes, also on Windows
    return agent


def test_id_rules_equal_the_gateways() -> None:
    """The reserved ids, the id pattern, and the length limit are the TypeScript constants."""
    source = GATEWAY_MANIFESTS.read_text(encoding="utf-8")
    reserved = re.search(r"RESERVED_AGENT_IDS: readonly string\[\] = \[(.*?)\];", source, re.S)
    assert reserved is not None
    assert tuple(re.findall(r"'([^']+)'", reserved.group(1))) == agent_discovery.RESERVED_AGENT_IDS
    pattern = re.search(r"MANIFEST_ID_PATTERN = /\^(.*)\$/;", source)
    assert pattern is not None
    assert pattern.group(1) == agent_discovery.AGENT_ID_PATTERN
    length = re.search(r"MAX_AGENT_ID_LENGTH = (\d+);", source)
    assert length is not None
    assert int(length.group(1)) == agent_discovery.MAX_AGENT_ID_LENGTH
    size = re.search(r"MAX_MANIFEST_BYTES = (\d+) \* (\d+);", source)
    assert size is not None
    assert int(size.group(1)) * int(size.group(2)) == agent_discovery.MAX_MANIFEST_BYTES


@pytest.mark.parametrize(
    ("folder", "text", "expected"),
    [
        ("jira", "id: jira\n", ""),
        ("jira", "id: jira\ncontract: nonsense\nport: 0\n", ""),  # other fields: not our rules
        ("fusion", "id: fusion\n", "reserved"),
        ("project", "id: project\n", "reserved"),
        ("Jira", "id: Jira\n", "must match"),
        ("1st", "id: 1st\n", "must match"),
        ("a" * 41, f"id: {'a' * 41}\n", "at most 40"),
        ("jira", "id: other\n", "directory name"),
        ("jira", "name: jira\n", "non-empty string"),
        ("jira", "id: 7\n", "non-empty string"),
        ("jira", "- jira\n", "mapping"),
        ("jira", "id: [unclosed\n", "cannot be read"),
    ],
)
def test_manifest_problem(tmp_path, folder, text, expected) -> None:
    problem = manifest_problem(_manifest(tmp_path, folder, text))
    if expected:
        assert expected in problem
    else:
        assert problem == ""


def test_yaml_1_1_booleans_stay_strings_as_in_the_gateway(tmp_path) -> None:
    """PyYAML would read an unquoted ``on`` as True; js-yaml's core schema keeps the string."""
    assert manifest_problem(_manifest(tmp_path, "on", "id: on\n")) == ""
    assert manifest_problem(_manifest(tmp_path, "yes", "id: yes\n")) == ""
    assert "non-empty string" in manifest_problem(_manifest(tmp_path, "true", "id: true\n"))
    assert "non-empty string" in manifest_problem(_manifest(tmp_path, "x", "id: False\n"))


def test_an_oversized_manifest_a_link_and_a_non_file_are_skipped(tmp_path) -> None:
    big = _manifest(tmp_path, "big", "id: big\n# " + "x" * agent_discovery.MAX_MANIFEST_BYTES)
    assert "larger than" in manifest_problem(big)
    exact = "id: exact\n#"
    pad = agent_discovery.MAX_MANIFEST_BYTES - len(exact) - 1
    assert manifest_problem(_manifest(tmp_path, "exact", exact + "x" * pad + "\n")) == ""

    real = _manifest(tmp_path, "real", "id: real\n")
    link = tmp_path / "agents" / "linked"
    try:
        link.symlink_to(real, target_is_directory=True)
    except OSError:  # no symlink privilege (Windows without developer mode)
        pass
    else:
        assert "link" in manifest_problem(link)
        assert "linked" in skipped_agents(tmp_path)
        assert "linked" not in discover_agents(tmp_path)

    folder = tmp_path / "agents" / "dirmanifest"
    (folder / "agent.yaml").mkdir(parents=True)
    assert "regular file" in manifest_problem(folder)
    assert "dirmanifest" in skipped_agents(tmp_path)


@pytest.mark.parametrize("exc", [RecursionError, ValueError])
def test_a_parser_failure_is_unreadable_not_a_crash(tmp_path, monkeypatch, exc) -> None:
    folder = _manifest(tmp_path, "jira", "id: jira\n")

    def boom(*args, **kwargs):
        raise exc("x")

    monkeypatch.setattr(agent_discovery.yaml, "load", boom)
    assert "cannot be read" in manifest_problem(folder)


def test_deeply_nested_yaml_is_unreadable(tmp_path) -> None:
    text = "id: jira\nx: " + "[" * 5000 + "]" * 5000 + "\n"
    assert "cannot be read" in manifest_problem(_manifest(tmp_path, "jira", text))


def test_the_longest_allowed_id_passes(tmp_path) -> None:
    name = "a" * 40
    assert manifest_problem(_manifest(tmp_path, name, f"id: {name}\n")) == ""


def test_discovery_skips_and_warns_about_a_manifest_the_gateway_would_skip(
    tmp_path, capsys
) -> None:
    _manifest(tmp_path, "jira", "id: jira\n")
    _manifest(tmp_path, "fusion", "id: fusion\n")
    _manifest(tmp_path, "mismatch", "id: other\n")
    (tmp_path / "agents" / "no-manifest").mkdir()

    assert discover_agents(tmp_path) == ["jira"]
    assert set(skipped_agents(tmp_path)) == {"fusion", "mismatch"}
    err = capsys.readouterr().err
    assert "agents/fusion/agent.yaml" in err
    assert "reserved" in err
    assert "agents/mismatch/agent.yaml" in err
    assert "directory name" in err
    assert "jira" not in err


def test_discovery_without_an_agents_folder(tmp_path) -> None:
    assert discover_agents(tmp_path) == []
    assert skipped_agents(tmp_path) == {}
