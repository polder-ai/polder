"""Tests for `polder doctor` in a packaged installation: the bundled runtimes, not uv or pnpm.

uv run pytest packages/launcher/tests/test_doctor_bundle.py -q
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from polder_launcher import doctor
from polder_launcher.layout import Installation
from polder_sdk.runfile import RunInfo

PYTHON = ("python.exe",) if sys.platform == "win32" else ("bin", "python3")
NODE = ("node.exe",) if sys.platform == "win32" else ("bin", "node")


def _write(path: Path, text: str = "") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _bundle(root: Path, runtime: dict[str, str] | None = None, **extra: Any) -> Installation:
    _write(root / "tools" / "run-all.py", "# stub\n")
    marker = {
        "version": 1,
        "release": "0.1.0b1",
        "os": sys.platform,
        "arch": "arm64",
        "runtime": runtime
        or {"python": "runtime/python", "node": "runtime/node", "llama_cpp": "runtime/llama.cpp"},
        **extra,
    }
    _write(root / "bundle.json", json.dumps(marker))
    return Installation(root=root, env={})


def _never(name: str) -> str | None:
    raise AssertionError(f"a bundle must not look for {name} on PATH")


def _texts(checks: list[doctor.Check]) -> str:
    return "\n".join(f"{c.level} {c.text} {c.fix}" for c in checks)


@pytest.fixture
def complete(tmp_path) -> Installation:
    installation = _bundle(tmp_path / "Pölder bundle")
    root = installation.root
    _write(root.joinpath("runtime", "python", *PYTHON))
    _write(root.joinpath("runtime", "node", *NODE))
    (root / "runtime" / "llama.cpp").mkdir(parents=True)
    return installation


def test_a_complete_bundle_reports_its_runtimes_and_no_developer_tools(complete):
    checks = doctor._tools(complete, _never)

    assert all(c.level == doctor.OK for c in checks), _texts(checks)
    text = _texts(checks)
    assert f"Polder bundle 0.1.0b1 for {sys.platform} (arm64)" in text
    assert f"bundled Python: {complete.root.joinpath('runtime', 'python', *PYTHON)}" in text
    assert f"bundled Node.js: {complete.root.joinpath('runtime', 'node', *NODE)}" in text
    assert f"bundled llama.cpp: {complete.root / 'runtime' / 'llama.cpp'}" in text
    for word in ("uv", "pnpm", "corepack", ".venv", "setup.py"):
        assert word not in text


def test_a_missing_runtime_is_a_problem_with_a_reinstall_fix(complete):
    complete.root.joinpath("runtime", "node", *NODE).unlink()

    checks = doctor._tools(complete, _never)

    problems = [c for c in checks if c.level == doctor.PROBLEM]
    assert len(problems) == 1
    assert "the bundled Node.js is missing" in problems[0].text
    assert problems[0].fix == doctor.REINSTALL


def test_a_bundle_without_node_or_llama_cpp_warns(tmp_path):
    installation = _bundle(tmp_path / "b", runtime={"python": "runtime/python"})
    _write(installation.root.joinpath("runtime", "python", *PYTHON))

    checks = doctor._tools(installation, _never)

    levels = {c.text: c.level for c in checks}
    assert levels["the bundle has no Node.js; the gateway cannot start."] == doctor.WARN
    assert levels["the bundle has no llama.cpp; the local models cannot start."] == doctor.WARN


def test_an_unusable_marker_is_one_problem_without_uv_advice(tmp_path):
    root = tmp_path / "b"
    _write(root / "tools" / "run-all.py", "# stub\n")
    _write(root / "bundle.json", json.dumps({"version": 9}))

    checks = doctor._tools(Installation(root=root, env={}), _never)

    assert len(checks) == 1
    assert checks[0].level == doctor.PROBLEM
    assert "schema version 9" in checks[0].text
    assert checks[0].fix == doctor.REINSTALL


def test_the_whole_doctor_in_a_bundle_never_asks_for_uv(complete):
    report = {"profile": None, "gateway_url": "http://127.0.0.1:3000/", "services": []}

    def run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(report), stderr="")

    checks = doctor.run_checks(complete, [], run=run, which=_never, detect=None)

    assert "uv is not installed" not in _texts(checks)
    assert "pnpm is not available" not in _texts(checks)


def test_a_checkout_still_checks_uv_node_pnpm_and_the_venv(tmp_path, monkeypatch):
    root = tmp_path / "checkout"
    _write(root / "tools" / "run-all.py", "# stub\n")
    (root / ".venv").mkdir()
    monkeypatch.delenv("POLDER_UV_BIN", raising=False)
    found = {"uv": "/opt/uv", "node": "/bin/node", "pnpm": "/opt/pnpm"}

    checks = doctor._tools(Installation(root=root, env={}), found.get)

    assert [c.text for c in checks] == [
        "uv found: /opt/uv",
        "Node.js found: /bin/node",
        "pnpm found: /opt/pnpm",
        f"Python environment found: {root / '.venv'}",
    ]


@pytest.mark.parametrize("bundled", [True, False])
def test_a_taken_port_names_the_stop_command_of_this_installation(complete, tmp_path, bundled):
    installation = complete
    if not bundled:
        root = tmp_path / "checkout"
        _write(root / "tools" / "run-all.py", "# stub\n")
        installation = Installation(root=root, env={})
    busy = {"name": "api", "port": 3000, "skipped": "", "prereqs": [], "busy": True, "owner": None}
    report = {"profile": None, "gateway_url": "", "services": [busy]}

    def run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(report), stderr="")

    checks = doctor.run_checks(installation, [], run=run, which=lambda _n: None, detect=None)

    fix = next(c.fix for c in checks if "port 3000 (api) is already taken" in c.text)
    assert f"run `{installation.polder_command('stop')}`" in fix
    assert ("uv run" in fix) is not bundled


def _quarantined(seen: list[Path]):
    def marked(path: Path) -> bool:
        seen.append(path)
        return True

    return marked


def test_a_marked_bundle_json_on_macos_is_a_problem_that_points_to_the_install_guide(complete):
    seen: list[Path] = []

    checks = doctor._tools(complete, _never, platform="darwin", marked=_quarantined(seen))

    assert seen == [complete.root / "bundle.json"]
    [check] = [c for c in checks if "quarantine" in c.text]
    assert check.level == doctor.PROBLEM
    assert check.text == (
        "The install folder still carries the quarantine mark macOS puts on downloads "
        "(found on bundle.json); macOS will block its Python and each native library, and "
        '"Open Anyway" does not get past that.'
    )
    assert "macOS: Gatekeeper and quarantine" in check.fix
    assert (
        "`./Polder.command` explains the mark and prints the command, when this folder holds "
        "nothing but Polder's own files"
    ) in check.fix
    # No command of its own: only Polder.command checks the folder before it prints one.
    assert "xattr" not in check.fix


def test_a_linked_bundle_json_is_not_looked_at(complete, tmp_path):
    target = tmp_path / "elsewhere.json"
    (complete.root / "bundle.json").replace(target)
    try:
        (complete.root / "bundle.json").symlink_to(target)
    except OSError:
        if sys.platform != "win32":
            raise
        # Windows without the right to create symlinks.
        pytest.skip("this machine cannot create symlinks")

    def never(path: Path) -> bool:
        raise AssertionError("the mark of a link's target says nothing about this folder")

    checks = doctor._tools(complete, _never, platform="darwin", marked=never)

    assert "quarantine" not in _texts(checks)


REFUSED = (
    "ImportError: dlopen(/x/_pydantic_core.so, 0x0002): code signature in </x/_pydantic_core.so> "
    "not valid for use in process: library load disallowed by system policy"
)


def _health(installation: Installation, error: str, platform: str) -> doctor.Check:
    info = RunInfo(pid=1, port=1, token="x", gateway_url="http://127.0.0.1:3000/")
    services = [{"name": "fusion", "state": "stays down", "health": "down", "last_error": error}]
    [check] = doctor._service_health(
        installation, info, lambda seen: {"services": services}, platform
    )
    return check


@pytest.mark.parametrize(
    "error", [REFUSED, "dlopen failed: Library Load Disallowed By System Policy"]
)
def test_a_library_refused_by_macos_points_to_the_quarantine_mark(complete, error):
    check = _health(complete, error, "darwin")

    assert check.level == doctor.PROBLEM
    assert error in check.text
    assert "still carries the quarantine mark macOS puts on downloads" in check.fix
    assert '"Open Anyway" does not get past that' in check.fix
    assert '"macOS: Gatekeeper and quarantine"' in check.fix
    assert "`./Polder.command stop`" in check.fix
    assert "`./Polder.command start` then explains the mark and prints the command" in check.fix
    assert "xattr" not in check.fix
    assert "Correct what the error names" not in check.fix


@pytest.mark.parametrize(
    ("error", "platform"),
    [
        # dyld says this for any failed signature check, not only for the quarantine mark.
        ("ImportError: code signature in <y.so> not valid for use in process", "darwin"),
        (REFUSED, "linux"),
        ("ModuleNotFoundError: No module named 'x'", "darwin"),
    ],
)
def test_other_errors_and_systems_keep_the_generic_fix(complete, error, platform):
    check = _health(complete, error, platform)

    assert check.fix.startswith("Correct what the error names")
    assert "quarantine" not in check.fix


@pytest.mark.parametrize(
    ("platform", "entry", "other"),
    [("win32", r".\Polder.cmd", "Polder.command"), ("darwin", "./Polder.command", "Polder.cmd")],
)
def test_the_advice_names_the_entry_of_the_system_it_is_about(complete, platform, entry, other):
    # Whatever system the doctor itself runs on.
    check = _health(complete, "boom", platform)

    assert f"`{entry} stop`" in check.fix
    assert f"`{entry} logs`" in check.fix
    assert other not in check.fix


def test_the_whole_doctor_reports_a_marked_bundle(complete):
    report = {"profile": None, "gateway_url": "http://127.0.0.1:3000/", "services": []}

    def run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(report), stderr="")

    checks = doctor.run_checks(
        complete, [], run=run, which=_never, platform="darwin", marked=lambda path: True
    )

    assert [c.level for c in checks if "quarantine mark" in c.text] == [doctor.PROBLEM]


def test_an_unmarked_bundle_json_on_macos_has_no_quarantine_check(complete):
    checks = doctor._tools(complete, _never, platform="darwin", marked=lambda path: False)

    assert "quarantine" not in _texts(checks)
    assert all(c.level == doctor.OK for c in checks), _texts(checks)


@pytest.mark.parametrize("platform", ["linux", "win32"])
def test_other_systems_do_not_look_for_the_quarantine_mark(complete, platform):
    def never(path: Path) -> bool:
        raise AssertionError("only macOS has the quarantine mark")

    checks = doctor._tools(complete, _never, platform=platform, marked=never)

    assert "quarantine" not in _texts(checks)


def test_a_reader_that_fails_adds_no_quarantine_check(complete):
    def broken(path: Path) -> bool:
        raise OSError("cannot read")

    checks = doctor._tools(complete, _never, platform="darwin", marked=broken)

    assert "quarantine" not in _texts(checks)


@pytest.mark.parametrize(
    "failure", [FileNotFoundError("xattr"), subprocess.TimeoutExpired("xattr", 5)]
)
def test_the_xattr_reader_treats_a_failed_run_as_no_mark(monkeypatch, tmp_path, failure):
    def run(cmd, **kwargs):
        raise failure

    monkeypatch.setattr(doctor.subprocess, "run", run)

    assert doctor.has_quarantine_mark(tmp_path / "bundle.json") is False


@pytest.mark.parametrize(("code", "expected"), [(0, True), (1, False)])
def test_the_xattr_reader_asks_for_the_mark_by_name(monkeypatch, tmp_path, code, expected):
    asked: list[list[str]] = []

    def run(cmd, **kwargs):
        asked.append(cmd)
        assert kwargs["timeout"] > 0
        return subprocess.CompletedProcess(cmd, code, stdout=b"", stderr=b"")

    monkeypatch.setattr(doctor.subprocess, "run", run)
    path = tmp_path / "bundle.json"

    assert doctor.has_quarantine_mark(path) is expected
    assert asked == [["/usr/bin/xattr", "-p", "com.apple.quarantine", str(path)]]
