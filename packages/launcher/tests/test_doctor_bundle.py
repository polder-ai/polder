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
