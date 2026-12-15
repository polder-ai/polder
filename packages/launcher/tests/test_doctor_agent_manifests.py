"""`polder doctor` on agent manifests the gateway would skip (#281).

The gateway skips a manifest whose id is invalid, reserved, or not the folder name. The doctor
warns about each one and points at the file. Offline; files live in tmp_path.

    uv run pytest packages/launcher/tests/test_doctor_agent_manifests.py -q
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

from polder_launcher import doctor
from polder_launcher.layout import Installation
from polder_sdk import paths

GATEWAY_MANIFESTS = (
    Path(__file__).resolve().parents[3] / "apps" / "api" / "src" / "config" / "agent-manifests.ts"
)


@pytest.fixture
def installation(tmp_path) -> Installation:
    root = tmp_path / "polder"
    (root / "tools").mkdir(parents=True)
    (root / "tools" / "run-all.py").write_text("# stub\n", encoding="utf-8")
    (root / ".venv").mkdir()
    data = tmp_path / "data"
    paths.ensure_private_dir(data)
    return Installation(root=root, env={"POLDER_DATA_DIR": str(data)})


def _manifest(installation: Installation, folder: str, text: str) -> Path:
    agent = installation.root / "agents" / folder
    agent.mkdir(parents=True, exist_ok=True)
    (agent / "agent.yaml").write_bytes(text.encode("utf-8"))  # exact bytes, also on Windows
    return agent / "agent.yaml"


def _only(installation: Installation) -> list[doctor.Check]:
    return doctor._agent_manifests(installation)


def test_no_agents_folder_and_valid_manifests_say_nothing(installation):
    assert _only(installation) == []
    _manifest(installation, "jira", "id: jira\n")
    (installation.root / "agents" / "README.md").write_text("x\n", encoding="utf-8")
    (installation.root / "agents" / "empty").mkdir()
    assert _only(installation) == []


def test_a_reserved_id_is_a_warning_that_names_the_file(installation):
    path = _manifest(installation, "fusion", "id: fusion\n")
    _manifest(installation, "jira", "id: jira\n")

    [check] = _only(installation)

    assert check.level == doctor.WARN
    assert "agents/fusion/agent.yaml is skipped" in check.text
    assert "reserved" in check.text
    assert str(path) in check.fix
    assert check.fix.startswith(f"Correct {path} (or remove the folder ")
    [line] = [x for x in doctor.render([check])[0] if "Fix:" in x]
    assert "Fix: Correct " in line
    assert "Fix: Fix" not in line


@pytest.mark.parametrize(
    ("folder", "text", "expected"),
    [
        ("Jira", "id: Jira\n", "must match"),
        ("a" * 41, f"id: {'a' * 41}\n", "at most 40"),
        ("jira", "id: other\n", "directory name"),
        ("jira", "name: jira\n", "non-empty string"),
        ("jira", "- jira\n", "mapping"),
        ("jira", "id: [unclosed\n", "cannot be read"),
    ],
)
def test_each_broken_id_rule_is_reported(installation, folder, text, expected):
    _manifest(installation, folder, text)

    [check] = _only(installation)

    assert check.level == doctor.WARN
    assert expected in check.text


def test_yaml_1_1_booleans_stay_strings_as_in_the_gateway(installation):
    _manifest(installation, "on", "id: on\n")
    _manifest(installation, "off", "id: off\n")
    assert _only(installation) == []
    _manifest(installation, "true", "id: true\n")
    [check] = _only(installation)
    assert "non-empty string" in check.text


def test_oversized_link_and_non_file_manifests_are_reported(installation):
    _manifest(installation, "big", "id: big\n# " + "x" * doctor._MAX_MANIFEST_BYTES)
    (installation.root / "agents" / "dirmanifest" / "agent.yaml").mkdir(parents=True)
    real = _manifest(installation, "real", "id: real\n").parent
    link = installation.root / "agents" / "linked"
    try:
        link.symlink_to(real, target_is_directory=True)
    except OSError:  # no symlink privilege (Windows without developer mode)
        expected = 2
    else:
        expected = 3

    checks = _only(installation)

    assert len(checks) == expected
    texts = " ".join(c.text for c in checks)
    assert "larger than" in texts
    assert "regular file" in texts


def test_deeply_nested_yaml_is_unreadable(installation):
    _manifest(installation, "jira", "id: jira\nx: " + "[" * 5000 + "]" * 5000 + "\n")
    [check] = _only(installation)
    assert "cannot be read" in check.text


def test_run_checks_includes_the_warning(installation):
    _manifest(installation, "gateway", "id: gateway\n")

    def run(cmd, **kwargs):
        report = '{"profile": "cpu-16gb", "gateway_url": "http://127.0.0.1:3000/", "services": []}'
        return subprocess.CompletedProcess(cmd, 0, stdout=report, stderr="")

    checks = doctor.run_checks(installation, [], run=run, which=lambda name: f"/usr/bin/{name}")

    assert any(c.level == doctor.WARN and "agents/gateway/agent.yaml" in c.text for c in checks)


def test_id_rules_equal_the_gateways():
    source = GATEWAY_MANIFESTS.read_text(encoding="utf-8")
    reserved = re.search(r"RESERVED_AGENT_IDS: readonly string\[\] = \[(.*?)\];", source, re.S)
    assert reserved is not None
    assert tuple(re.findall(r"'([^']+)'", reserved.group(1))) == doctor._RESERVED_AGENT_IDS
    pattern = re.search(r"MANIFEST_ID_PATTERN = /\^(.*)\$/;", source)
    assert pattern is not None
    assert pattern.group(1) == doctor._AGENT_ID_PATTERN
    length = re.search(r"MAX_AGENT_ID_LENGTH = (\d+);", source)
    assert length is not None
    assert int(length.group(1)) == doctor._MAX_AGENT_ID_LENGTH
    size = re.search(r"MAX_MANIFEST_BYTES = (\d+) \* (\d+);", source)
    assert size is not None
    assert int(size.group(1)) * int(size.group(2)) == doctor._MAX_MANIFEST_BYTES
