"""Tests for tools/agent_discovery.py: config lookup and state paths in both layouts.

The maintenance tools (checkpoint-dbs, prune-media, media-stats) must see the same database and
media directory the running agent uses. Offline; files live in tmp_path.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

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


def test_builtin_ids_and_synced_folder_advice_equal_the_gateways() -> None:
    """The built-in ids and the advice for a OneDrive folder are the TypeScript ones."""
    source = GATEWAY_MANIFESTS.read_text(encoding="utf-8")
    builtin = re.search(r"BUILTIN_AGENT_IDS = \[(.*?)\] as const", source, re.S)
    assert builtin is not None
    assert tuple(re.findall(r"'([^']+)'", builtin.group(1))) == agent_discovery.BUILTIN_AGENT_IDS
    reason = re.search(r"SYNCED_FOLDER_REASON =\n(.*?);\n", source, re.S)
    assert reason is not None
    text = "".join(re.findall(r"'((?:[^'\\]|\\.)*)'", reason.group(1))).replace("\\\\", "\\")
    assert agent_discovery.SYNCED_FOLDER_FIX in text


@pytest.mark.parametrize(
    ("tag", "expected"),
    [
        (0xA000000C, "a link, not a plain directory"),  # symbolic link
        (0xA0000003, "a link, not a plain directory"),  # junction
        (0x9000001A, "OneDrive"),  # IO_REPARSE_TAG_CLOUD
        (0x9000601A, "OneDrive"),  # IO_REPARSE_TAG_CLOUD_6, what OneDrive folders carry
        (0x80000021, "OneDrive"),  # IO_REPARSE_TAG_ONEDRIVE
        (0x80000013, "reparse point (tag 0x80000013)"),  # dedup: another kind
    ],
)
def test_reparse_problem(tag, expected) -> None:
    assert expected in agent_discovery.reparse_problem(tag)


def test_a_onedrive_folder_is_skipped_with_what_to_do(tmp_path, monkeypatch) -> None:
    """Node reports every reparse point as a link, so the gateway skips a OneDrive folder."""
    folder = _manifest(tmp_path, "jira", "id: jira\n")
    monkeypatch.setattr(
        agent_discovery, "reparse_tag", lambda path: 0x9000601A if path == folder else None
    )
    problem = manifest_problem(folder)
    assert problem.startswith(agent_discovery.SYNCED_FOLDER_PROBLEM)
    assert "Move the Polder folder out of the synced folder" in problem
    assert "%USERPROFILE%\\Polder" in problem
    assert "jira" not in discover_agents(tmp_path)
    assert agent_discovery.read_manifest(folder) is None


def test_reparse_tag_is_windows_only(tmp_path) -> None:
    if agent_discovery.os.name != "nt":
        assert agent_discovery.reparse_tag(tmp_path) is None


def test_read_manifest_returns_an_admitted_manifest(tmp_path) -> None:
    folder = _manifest(tmp_path, "jira", "id: jira\nport: 9999\n")
    assert agent_discovery.read_manifest(folder) == {"id": "jira", "port": 9999}
    assert agent_discovery.read_manifest(_manifest(tmp_path, "x", "id: y\n")) is None


@pytest.mark.parametrize(
    ("agents", "environ", "on", "why"),
    [
        ({}, {}, False, "not a built-in agent"),
        ({"wiki": {"topK": 3}}, {}, False, "not a built-in agent"),
        ({"wiki": {"enabled": True}}, {}, True, ""),
        ({"wiki": {"enabled": False}}, {}, False, "enabled: false"),
        ({"wiki": {"enabled": "true"}}, {}, False, "must be true or false"),
        ({"wiki": {"enabled": "${ON}"}}, {"ON": "true"}, True, ""),
        ({"wiki": {"enabled": "${ON}"}}, {}, False, "unset environment variable"),
        ({}, {"POLDER_AGENTS_WIKI_ENABLED": "on"}, True, ""),
        ({"wiki": {"enabled": True}}, {"POLDER_AGENTS_WIKI_ENABLED": "off"}, False, "turns it"),
        ({}, {"POLDER_AGENTS_WIKI_ENABLED": "sure"}, False, "must be true or false"),
    ],
)
def test_agent_enabled_is_the_gateways_rule(agents, environ, on, why) -> None:
    enabled, reason = agent_discovery.agent_enabled("wiki", agents, environ)
    assert enabled is on
    assert why in reason


def test_read_agents_section(tmp_path) -> None:
    path = tmp_path / "polder.yaml"
    path.write_text("agents:\n  wiki:\n    enabled: on\n", encoding="utf-8")
    # YAML 1.2 booleans, as the gateway reads the file: `on` stays a string.
    assert agent_discovery.read_agents_section(path) == ({"wiki": {"enabled": "on"}}, "")
    assert agent_discovery.read_agents_section(None) == ({}, "")
    path.write_text("agents: [wiki]\n", encoding="utf-8")
    assert "must be a mapping" in agent_discovery.read_agents_section(path)[1]
    assert "cannot read" in agent_discovery.read_agents_section(tmp_path / "missing.yaml")[1]


# --- the gateway's admission rules, shared with agent-manifests.spec.ts ----------------------

CASES_FILE = Path(__file__).resolve().parent / "fixtures" / "agent-manifests" / "cases.yaml"
CASES = yaml.safe_load(CASES_FILE.read_text(encoding="utf-8"))["cases"]


@pytest.mark.parametrize("case", CASES, ids=[case["name"] for case in CASES])
def test_admission_equals_the_gateways(tmp_path, case) -> None:
    """Every case of the corpus the gateway's spec runs too: the same agents are admitted."""
    for folder, text in case["agents"].items():
        _manifest(tmp_path, folder, text)
    admitted, skipped = agent_discovery.admit_agents(tmp_path)
    assert admitted == case["admitted"]
    assert set(skipped) == set(case["agents"]) - set(case["admitted"])
    for agent_id, port in (case.get("ports") or {}).items():
        manifest = agent_discovery.read_manifest(tmp_path / "agents" / agent_id)
        assert manifest is not None
        assert agent_discovery.manifest_port(manifest) == port


def test_admission_rules_equal_the_gateways() -> None:
    """The constants of the admission rules are the TypeScript ones."""
    source = GATEWAY_MANIFESTS.read_text(encoding="utf-8")
    names = re.search(r"RESERVED_DISPLAY_NAMES: readonly string\[\] = \[(.*?)\];", source, re.S)
    assert names is not None
    assert tuple(re.findall(r"'([^']+)'", names.group(1))) == (
        agent_discovery.RESERVED_DISPLAY_NAMES
    )
    tokens = re.search(r"PLATFORM_TOKEN_ENVS: readonly string\[\] = \[(.*?)\];", source, re.S)
    assert tokens is not None
    assert tuple(re.findall(r"'([^']+)'", tokens.group(1))) == agent_discovery.PLATFORM_TOKEN_ENVS
    for name, value in (
        ("MAX_DISPLAY_NAME_LENGTH", agent_discovery.MAX_DISPLAY_NAME_LENGTH),
        ("SUPPORTED_CONTRACT_MAJOR", agent_discovery.SUPPORTED_CONTRACT_MAJOR),
        ("MAX_ALIASES", agent_discovery.MAX_ALIASES),
    ):
        found = re.search(rf"\b{name} = (\d+);", source)
        assert found is not None, name
        assert int(found.group(1)) == value, name


def test_a_built_in_agent_is_held_to_its_id_rules_only(tmp_path) -> None:
    _manifest(tmp_path, "jira", "id: jira\nport: 9999\n")
    assert agent_discovery.admit_agents(tmp_path) == (["jira"], {})


def test_admission_reasons_name_the_rule(tmp_path) -> None:
    _manifest(tmp_path, "wiki", "id: wiki\ndisplay_name: Wiki\nversion: '1'\ncontract: '2.0'\n")
    _, skipped = agent_discovery.admit_agents(tmp_path)
    assert skipped == {"wiki": "contract major 2 is not supported (this gateway speaks 1)"}


def test_a_folder_that_cannot_be_inspected_is_skipped(tmp_path, monkeypatch) -> None:
    """Fail closed: an OSError from the reparse-point probe skips the folder."""
    folder = _manifest(tmp_path, "jira", "id: jira\n")

    def broken(path):
        raise PermissionError("denied")

    monkeypatch.setattr(agent_discovery, "reparse_tag", broken)
    assert "cannot be inspected (PermissionError)" in manifest_problem(folder)
    assert discover_agents(tmp_path) == []


@pytest.mark.parametrize(
    ("environ", "on", "why"),
    [
        ({"POLDER_AGENTS_WIKI_ENABLED": "  "}, False, "must be true or false"),
        ({"POLDER_AGENTS_WIKI_ENABLED": ""}, True, ""),  # empty: unset, polder.yaml decides
    ],
)
def test_a_whitespace_override_is_off(environ, on, why) -> None:
    enabled, reason = agent_discovery.agent_enabled("wiki", {"wiki": {"enabled": True}}, environ)
    assert enabled is on
    assert why in reason


def test_an_unreadable_polder_yaml_keeps_every_other_agent_off() -> None:
    enabled, reason = agent_discovery.agent_enabled(
        "wiki",
        {"wiki": {"enabled": True}},
        {"POLDER_AGENTS_WIKI_ENABLED": "true"},
        config_problem="cannot read polder.yaml (ScannerError)",
    )
    assert enabled is False
    assert reason.startswith("cannot read polder.yaml")


def test_a_polder_yaml_that_is_no_mapping_is_a_problem(tmp_path) -> None:
    path = tmp_path / "polder.yaml"
    path.write_text("- agents\n", encoding="utf-8")
    assert "mapping at the top level" in agent_discovery.read_agents_section(path)[1]
