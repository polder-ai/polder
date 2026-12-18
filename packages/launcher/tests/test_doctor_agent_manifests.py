"""`polder doctor` on agent manifests the gateway would skip (#281).

The gateway skips a manifest whose id is invalid, reserved, or not the folder name. The doctor
warns about each one and points at the file. Offline; files live in tmp_path.

    uv run pytest packages/launcher/tests/test_doctor_agent_manifests.py -q
"""

from __future__ import annotations

import re
import subprocess
import sys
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


def _tools_discovery():
    """tools/agent_discovery.py, whose texts and tags the doctor copies."""
    import importlib.util

    path = Path(__file__).resolve().parents[3] / "tools" / "agent_discovery.py"
    spec = importlib.util.spec_from_file_location("agent_discovery_for_doctor_test", path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve annotations through it
    spec.loader.exec_module(module)
    return module


def test_the_synced_folder_texts_and_tags_equal_the_tools():
    tools = _tools_discovery()
    assert doctor._SYNCED_FOLDER_PROBLEM == tools.SYNCED_FOLDER_PROBLEM
    assert doctor._SYNCED_FOLDER_FIX == tools.SYNCED_FOLDER_FIX
    assert doctor._LINKED_FOLDER_PROBLEM == tools.LINKED_FOLDER_PROBLEM
    for name in (
        "FILE_ATTRIBUTE_REPARSE_POINT",
        "IO_REPARSE_TAG_MOUNT_POINT",
        "IO_REPARSE_TAG_SYMLINK",
        "IO_REPARSE_TAG_ONEDRIVE",
        "IO_REPARSE_TAG_CLOUD",
        "IO_REPARSE_TAG_CLOUD_MASK",
    ):
        assert getattr(doctor, f"_{name}") == getattr(tools, name), name


@pytest.mark.parametrize(
    ("tag", "expected"),
    [
        (0x9000601A, "OneDrive"),
        (0x80000021, "OneDrive"),
        (0xA0000003, "a link"),
        (0x80000013, "tag 0x80000013"),
    ],
)
def test_a_reparse_point_folder_is_reported(installation, monkeypatch, tag, expected):
    path = _manifest(installation, "jira", "id: jira\n")
    monkeypatch.setattr(doctor, "_reparse_tag", lambda folder: tag)
    [check] = _only(installation)
    assert check.level == doctor.WARN
    assert expected in check.text
    if expected == "OneDrive":
        assert check.text.startswith("agents/jira is skipped: the folder is managed by OneDrive")
        assert check.fix.startswith("Move the Polder folder out of the synced folder")
        assert "%USERPROFILE%\\Polder" in check.fix
    else:
        assert str(path) in check.fix


def test_a_manifest_skip_of_run_all_is_reported_once(installation, monkeypatch):
    """run-all skips the service of a OneDrive folder too; the doctor says it once."""
    _manifest(installation, "jira", "id: jira\n")
    monkeypatch.setattr(doctor, "_reparse_tag", lambda folder: 0x9000601A)
    reason = f"agents/jira: {doctor._SYNCED_FOLDER_PROBLEM}. {doctor._SYNCED_FOLDER_FIX}"

    def run(cmd, **kwargs):
        import json

        service = {"name": "jira-agent", "port": 9999, "skipped": reason}
        service.update(skip_kind="manifest", agent="jira", prereqs=[], busy=False)
        report = {"profile": "cpu-16gb", "gateway_url": "http://127.0.0.1:3000/"}
        report["services"] = [service]
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(report), stderr="")

    checks = doctor.run_checks(installation, [], run=run, which=lambda name: f"/usr/bin/{name}")
    about = [c for c in checks if "OneDrive" in c.text]
    assert len(about) == 1
    assert about[0].level == doctor.WARN
    assert about[0].text.startswith("jira-agent does not start: agents/jira: the folder is")
    assert "Move the Polder" not in about[0].text
    assert about[0].fix == f"{doctor._SYNCED_FOLDER_FIX}."


def test_another_manifest_skip_of_run_all_names_the_reason():
    check = doctor._skipped(
        "wiki-agent",
        "the wiki agent is off: it is not a built-in agent",
        {"skip_kind": "manifest", "agent": "wiki"},
    )
    assert check.level == doctor.WARN
    assert (
        check.text
        == "wiki-agent does not start: the wiki agent is off: it is not a built-in agent."
    )
    assert "agent.yaml" in check.fix


def test_a_folder_that_cannot_be_inspected_is_reported(installation, monkeypatch):
    """Fail closed, as tools/agent_discovery.py: an OSError of the probe is a finding."""
    _manifest(installation, "jira", "id: jira\n")

    def broken(folder):
        raise PermissionError("denied")

    monkeypatch.setattr(doctor, "_reparse_tag", broken)
    [check] = _only(installation)
    assert check.level == doctor.WARN
    assert "cannot be inspected (PermissionError)" in check.text
    tools = _tools_discovery()
    monkeypatch.setattr(tools, "reparse_tag", broken)
    assert doctor._manifest_problem(installation.root / "agents" / "jira") == (
        tools.manifest_problem(installation.root / "agents" / "jira")
    )


# --- the gateway's field rules, through run-all's preflight (agents_skipped) -----------------

DISPLAY_NAME_RULE = "display_name must be a non-empty string"
THIRD_PARTY = (
    "id: team-wiki\nport: 7310\ndisplay_name: Team wiki\nversion: 0.1.0\ncontract: '1.0'\n"
    "capabilities: [search]\n"
)


def _checks_with_report(installation: Installation, extra: dict, services=()) -> list:
    """run_checks with a preflight report that carries ``extra`` at the top level."""
    import json

    def run(cmd, **kwargs):
        report = {"profile": "cpu-16gb", "gateway_url": "http://127.0.0.1:3000/"}
        report["services"] = list(services)
        report.update(extra)
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(report), stderr="")

    return doctor.run_checks(installation, [], run=run, which=lambda name: f"/usr/bin/{name}")


def test_a_field_rule_run_all_reports_is_one_warning_with_a_correct_hint(installation):
    path = _manifest(installation, "demo", "id: demo\n")

    checks = _checks_with_report(installation, {"agents_skipped": {"demo": DISPLAY_NAME_RULE}})

    about = [c for c in checks if "agents/demo" in c.text]
    assert len(about) == 1
    [check] = about
    assert check.level == doctor.WARN
    assert check.text == f"agents/demo/agent.yaml is skipped: {DISPLAY_NAME_RULE}."
    assert check.fix.startswith(f"Correct {path} (or remove the folder ")
    rendered = "\n".join(doctor.render(checks)[0])
    assert "Fix: Correct " in rendered
    assert "Fix: Fix" not in rendered


@pytest.mark.parametrize(
    "extra",
    [
        {},  # an older run-all
        {"agents_skipped": None},
        {"agents_skipped": ["demo"]},
        {"agents_skipped": {"demo": ""}},
        {"agents_skipped": {"demo": "   "}},
        {"agents_skipped": {"demo": 3}},
    ],
)
def test_without_a_usable_agents_skipped_the_id_only_manifest_is_silent(installation, extra):
    _manifest(installation, "demo", "id: demo\n")

    checks = _checks_with_report(installation, extra)

    assert not [c for c in checks if "demo" in c.text]


def test_preflight_keeps_only_text_reasons():
    from polder_launcher.runall import Preflight

    report = {"agents_skipped": {"demo": "why", "blank": " ", "number": 1, "none": None}}
    assert Preflight(report).agents_skipped == {"demo": "why"}
    assert Preflight(None).agents_skipped == {}
    assert Preflight({"agents_skipped": "demo"}).agents_skipped == {}


def test_an_agent_a_service_check_names_is_not_reported_again(installation):
    _manifest(installation, "demo", "id: demo\n")
    service = {"name": "demo-agent", "port": 7310, "skipped": f"agents/demo: {DISPLAY_NAME_RULE}"}
    service.update(skip_kind="manifest", agent="demo", prereqs=[], busy=False)

    checks = _checks_with_report(
        installation, {"agents_skipped": {"demo": DISPLAY_NAME_RULE}}, [service]
    )

    about = [c for c in checks if DISPLAY_NAME_RULE in c.text]
    assert len(about) == 1
    assert about[0].text.startswith("demo-agent does not start: agents/demo: ")


def test_the_tools_admission_names_only_the_refused_agent_that_is_not_built_in(installation):
    """End to end with tools/agent_discovery.py, as run-all fills agents_skipped."""
    _manifest(installation, "demo", "id: demo\n")
    _manifest(installation, "jira", "id: jira\n")  # built in: its id is all that is checked
    _manifest(installation, "team-wiki", THIRD_PARTY)

    refused = _tools_discovery().admit_agents(installation.root)[1]
    checks = doctor._agent_manifests(installation, refused=refused)

    assert [c.text for c in checks] == [f"agents/demo/agent.yaml is skipped: {DISPLAY_NAME_RULE}."]
