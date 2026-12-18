"""Tests for `polder diagnostics`: the installation's report tool, runnable from a bundle (#283).

A bundle has no uv, so ``uv run python tools/diagnostics.py`` cannot run there. The launcher loads
the installation's ``tools/diagnostics.py`` by path, as it loads ``tools/setup.py``, and runs it
with the launcher's environment. A stub tool records what it was given; the real tool is only
loaded (never run: its probes touch the machine), from a folder laid out like a bundle.

    uv run pytest packages/launcher/tests/test_cli_diagnostics.py -q
"""

from __future__ import annotations

import json
import shutil
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from polder_launcher import cli
from polder_launcher.cli import Context
from polder_launcher.layout import Installation

REPO_TOOLS = Path(__file__).resolve().parents[3] / "tools"

STUB = """
import json
import sys

import diagnostics_sibling  # a sibling: tools/ is on sys.path while the tool loads


def main(argv, env=None):
    sys.stdout.write(json.dumps({"argv": list(argv), "env": dict(env or {})}))
    return diagnostics_sibling.CODE
"""


@pytest.fixture(autouse=True)
def _restore_tool_modules() -> Iterator[None]:
    """The tools load siblings by name; the repository's own must be back afterwards."""
    saved = {name: sys.modules.get(name) for name in ("llama_install", "diagnostics_sibling")}
    for name in saved:
        sys.modules.pop(name, None)
    yield
    for name, module in saved.items():
        if module is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = module


@pytest.fixture
def installation(tmp_path: Path) -> Installation:
    root = tmp_path / "polder"
    (root / "tools").mkdir(parents=True)
    (root / "tools" / "run-all.py").write_text("# stub\n", encoding="utf-8")
    return Installation(root=root, env={"POLDER_DATA_DIR": str(tmp_path / "data")})


def _stub_tool(installation: Installation, code: int = 0) -> None:
    tools = installation.root / "tools"
    (tools / "diagnostics.py").write_text(STUB, encoding="utf-8")
    (tools / "diagnostics_sibling.py").write_text(f"CODE = {code}\n", encoding="utf-8")


def _run(installation: Installation, *args: str) -> int:
    return cli.main(["diagnostics", *args], Context(load=lambda: installation))


def test_the_installations_tool_runs_with_the_launchers_environment(
    installation: Installation, capsys: pytest.CaptureFixture[str]
) -> None:
    _stub_tool(installation)
    installation.log_dir.mkdir(parents=True)

    code = _run(installation, "--markdown", "--lines", "20", "--no-logs")

    assert code == 0
    seen = json.loads(capsys.readouterr().out)
    # A bundle's data directory is set by the launcher, not the shell: the tool gets it.
    assert seen["env"] == installation.env
    assert seen["argv"] == [
        "--log-dir",
        str(installation.log_dir),
        "--markdown",
        "--lines",
        "20",
        "--no-logs",
    ]
    assert cli._DIAGNOSTICS_MODULE not in sys.modules
    assert str(installation.root / "tools") not in sys.path


def test_the_installation_it_reports_on_is_named_on_stderr(
    installation: Installation, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # On stderr, never in the report; the home folder is shown as ~.
    _stub_tool(installation)
    context = Context(load=lambda: installation, home=tmp_path)

    assert cli.main(["diagnostics"], context) == 0

    captured = capsys.readouterr()
    assert json.loads(captured.out)["argv"] == []  # the report itself is untouched
    assert f"[diagnostics] installation: {Path('~') / 'polder'}" in captured.err
    assert str(tmp_path) not in captured.err


def test_without_a_log_folder_the_tool_finds_its_own(
    installation: Installation, capsys: pytest.CaptureFixture[str]
) -> None:
    _stub_tool(installation)
    assert _run(installation, "--out", "report.json", "--verify") == 0
    assert json.loads(capsys.readouterr().out)["argv"] == ["--out", "report.json", "--verify"]


def test_the_tools_exit_code_is_the_commands(
    installation: Installation, capsys: pytest.CaptureFixture[str]
) -> None:
    _stub_tool(installation, code=2)
    assert _run(installation) == 2


def test_an_installation_without_the_tool_says_so(
    installation: Installation, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run(installation) == cli.EXIT_FAILED
    assert "cannot load" in capsys.readouterr().err


def test_the_real_tool_loads_in_a_folder_laid_out_like_a_bundle(
    installation: Installation,
) -> None:
    # A bundle ships tools/diagnostics.py, its config, and its sibling, but no packages/: the
    # SDK comes from the bundled Python, and the version from its metadata.
    import polder_sdk.paths

    tools = installation.root / "tools"
    for name in ("diagnostics.py", "diagnostics.yaml", "llama_install.py"):
        shutil.copy2(REPO_TOOLS / name, tools / name)
    name = "polder_diagnostics_bundle_test"
    try:
        tool = cli._load_tool(tools / "diagnostics.py", name)
        assert installation.root.resolve() == tool.REPO_ROOT
        assert tool.load_sdk_module("paths") is polder_sdk.paths
        assert tool.load_config()["health"]["timeout_s"] > 0
        assert tool.sdk_version(installation.root / "packages" / "sdk" / "pyproject.toml")
    finally:
        sys.modules.pop(name, None)
