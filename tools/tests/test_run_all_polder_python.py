"""run-all gives the API gateway its own Python as POLDER_PYTHON (#453).

On Windows the gateway reads the owner and access list of an existing admin token file with
`<POLDER_PYTHON> -I -m polder_sdk.winacl <file>` instead of starting PowerShell. run-all sets the
variable to its own interpreter (absolute, not resolved: a virtual environment's python is a
link whose target lacks polder_sdk), for the gateway only, and a service's `env:` cannot
replace it.

    uv run pytest tools/tests/test_run_all_polder_python.py -q
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import types
from pathlib import Path
from typing import Any

import pytest

TOOLS_DIR = Path(__file__).resolve().parent.parent


def _load_run_all():
    # The file name has a hyphen, so a plain import cannot reach it. Reuse the module another
    # test file loaded: run-all keeps module state (the active profile) on it.
    if "run_all" in sys.modules:
        return sys.modules["run_all"]
    if str(TOOLS_DIR) not in sys.path:
        sys.path.insert(0, str(TOOLS_DIR))
    spec = importlib.util.spec_from_file_location("run_all", TOOLS_DIR / "run-all.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve annotations through it
    spec.loader.exec_module(module)
    return module


run_all = _load_run_all()

PYTHON_VAR = "POLDER_PYTHON"


class _FakePopen:
    def __init__(self, cmd: list[str], **kwargs: Any) -> None:
        self.cmd = cmd
        self.kwargs = kwargs
        self.stdout: list[str] = []
        self.pid = 4242

    def poll(self) -> int | None:
        return None


@pytest.fixture(autouse=True)
def _fresh_token(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every test starts without tokens of the run, and without inherited variables."""
    monkeypatch.setattr(run_all, "_projects_token", "", raising=False)
    monkeypatch.setattr(run_all, "_document_tools_token", "", raising=False)
    monkeypatch.setattr(run_all, "_llama_key", "", raising=False)
    monkeypatch.setattr(run_all, "ACTIVE_PROFILE", None)
    monkeypatch.delenv(PYTHON_VAR, raising=False)
    # A profile another test left in the environment would make main() load it.
    monkeypatch.delenv("POLDER_PROFILE", raising=False)


@pytest.fixture
def started(monkeypatch: pytest.MonkeyPatch) -> list[_FakePopen]:
    children: list[_FakePopen] = []

    def fake_popen(cmd: list[str], **kwargs: Any) -> _FakePopen:
        children.append(_FakePopen(cmd, **kwargs))
        return children[-1]

    # Only run-all's own Popen: the run file's access list (icacls on Windows) runs for real.
    proxy = types.ModuleType("subprocess")
    proxy.__dict__.update(vars(subprocess))
    proxy.Popen = fake_popen  # type: ignore[attr-defined]
    monkeypatch.setattr(run_all, "subprocess", proxy)
    return children


@pytest.fixture
def binaries(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Fake binaries for every service type, and a llama model in a temporary checkout."""
    monkeypatch.setattr(run_all, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(run_all, "find_llama_server", lambda: Path("/llama/llama-server"))
    monkeypatch.setattr(run_all, "resolve_uv", lambda: ["/usr/bin/uv"])
    monkeypatch.setattr(run_all, "resolve_pnpm", lambda: ["/usr/bin/pnpm"])
    monkeypatch.setattr(run_all, "resolve_ollama", lambda: "/usr/bin/ollama")
    (tmp_path / "models").mkdir()
    (tmp_path / "models" / "m.gguf").write_bytes(b"")
    return tmp_path


SPECS: dict[str, dict[str, Any]] = {
    "files": {
        "type": "uv",
        "command": "polder-filesystem-server",
        "env": {"HF_HUB_OFFLINE": "1"},
        "projects_token": True,
    },
    "gateway": {
        "type": "pnpm",
        "filter": "@polder-ai/api",
        "script": "dev",
        "gateway": True,
        "document_tools_token": True,
        "projects_token": True,
    },
    "tools": {
        "type": "uv",
        "command": "polder-document-tools",
        "env": {"HF_HUB_OFFLINE": "1"},
        "document_tools_token": True,
    },
    "fusion": {"type": "uv", "command": "polder-fusion", "env": {"HF_HUB_OFFLINE": "1"}},
    "web": {"type": "pnpm", "filter": "@polder-ai/web", "script": "dev"},
    "inference": {"type": "llama-server", "port": 8005, "model": "models/m.gguf"},
    "ollama": {"type": "ollama", "env": {"OLLAMA_HOST": "127.0.0.1:11434"}},
    "custom": {"type": "command", "argv": [sys.executable, "-c", "pass"]},
}


def _start(name: str, spec: dict[str, Any], started: list[_FakePopen]) -> dict[str, str]:
    service = run_all.Service(name, run_all.resolve_command(name, spec))
    assert service.start()
    env: dict[str, str] = started[-1].kwargs["env"]
    return env


# --- who gets it ----------------------------------------------------------------------------


def test_the_gateway_gets_this_runs_python(binaries, started) -> None:
    env = _start("gateway", SPECS["gateway"], started)

    assert env[PYTHON_VAR] == os.path.abspath(sys.executable)
    assert os.path.isabs(env[PYTHON_VAR])


@pytest.mark.parametrize("name", ["files", "tools", "fusion", "web", "custom"])
def test_no_other_service_gets_it(binaries, started, name: str) -> None:
    assert PYTHON_VAR not in _start(name, SPECS[name], started)


def test_the_path_is_not_resolved_through_a_link(binaries, started, monkeypatch) -> None:
    """A virtual environment's python is a link; its target has no polder_sdk."""
    link = binaries / "venv" / "python"
    monkeypatch.setattr(run_all.sys, "executable", str(link))

    env = _start("gateway", SPECS["gateway"], started)

    assert env[PYTHON_VAR] == str(link)


def test_it_is_added_only_when_the_gateway_starts(binaries) -> None:
    resolved = run_all.resolve_command("gateway", SPECS["gateway"])

    assert resolved.python_env == PYTHON_VAR
    assert PYTHON_VAR not in resolved.env


def test_a_service_env_block_cannot_replace_it(binaries, started) -> None:
    spec = {**SPECS["gateway"], "env": {PYTHON_VAR: "python"}}

    env = _start("gateway", spec, started)

    assert env[PYTHON_VAR] == os.path.abspath(sys.executable)


def test_an_inherited_value_does_not_win(binaries, started, monkeypatch) -> None:
    monkeypatch.setenv(PYTHON_VAR, "/elsewhere/python")

    env = _start("gateway", SPECS["gateway"], started)

    assert env[PYTHON_VAR] == os.path.abspath(sys.executable)
