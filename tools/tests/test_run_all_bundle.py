"""Tests for run-all in a bundle (bundle.json): no uv, no pnpm, no web build.

Offline: the bundle is a temporary folder the test builds; nothing is started except one
console script of the test environment, to prove the Python command line works.

    uv run pytest tools/tests/test_run_all_bundle.py -q
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

TOOLS_DIR = Path(__file__).resolve().parent.parent


def _load_run_all():
    # The same module object test_run_all.py uses, so all tests share one module state.
    if "run_all" in sys.modules:
        return sys.modules["run_all"]
    if str(TOOLS_DIR) not in sys.path:
        sys.path.insert(0, str(TOOLS_DIR))
    spec = importlib.util.spec_from_file_location("run_all", TOOLS_DIR / "run-all.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


run_all = _load_run_all()

NODE = ("node.exe",) if sys.platform == "win32" else ("bin", "node")


def _shipped() -> dict[str, dict[str, Any]]:
    return run_all.load_services(TOOLS_DIR / "run-all.yaml")


def _write(path: Path, text: str = "") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _make_bundle(root: Path, **runtime: str) -> Path:
    _write(
        root / "bundle.json",
        json.dumps(
            {
                "version": 1,
                "os": sys.platform,
                "arch": "x86_64",
                "runtime": runtime or {"python": "runtime/python", "node": "runtime/node"},
            }
        ),
    )
    return root


def _fail(what: str):
    def called(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError(f"{what} must not be used in a bundle")

    return called


@pytest.fixture
def no_tools(tmp_path, monkeypatch):
    """No uv and no pnpm anywhere: an empty PATH, and the resolvers must not be asked."""
    empty = tmp_path / "empty-path"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    monkeypatch.delenv("POLDER_UV_BIN", raising=False)
    monkeypatch.setattr(run_all, "resolve_uv", _fail("uv"))
    monkeypatch.setattr(run_all, "resolve_pnpm", _fail("pnpm"))
    monkeypatch.setattr(run_all, "stream_run", _fail("a build"))


@pytest.fixture
def bundle_root(tmp_path, monkeypatch, no_tools):
    root = _make_bundle(tmp_path / "Pölder bundle")
    _write(root.joinpath("runtime", "node", *NODE), "#!node\n")
    _write(root / "apps" / "api" / "dist" / "main.js", "// built gateway\n")
    _write(root / "apps" / "web" / "dist" / "web" / "browser" / "index.html", "<html></html>\n")
    monkeypatch.setattr(run_all, "REPO_ROOT", root)
    return root


def test_a_uv_service_runs_its_entry_point_with_this_python(bundle_root):
    spec = {**_shipped()["filesystem-agent"], "args": ["--port", 7778]}

    resolved = run_all.resolve_command("filesystem-agent", spec)

    assert resolved.cmd == [
        sys.executable,
        "-I",
        "-m",
        "polder_sdk.bundle",
        "run",
        "polder-filesystem-server",
        "--port",
        "7778",
    ]
    assert resolved.cwd == bundle_root
    assert resolved.env == {"HF_HUB_OFFLINE": "1"}


def test_the_resolved_python_command_line_really_runs(bundle_root):
    # pytest's console script is installed wherever these tests run.
    resolved = run_all.resolve_command(
        "probe", {"type": "uv", "command": "pytest", "args": ["--version"]}
    )

    done = subprocess.run(
        resolved.cmd,
        cwd=resolved.cwd,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )

    assert done.returncode == 0, done.stderr


def test_another_python_installation_cannot_shadow_the_bundle_packages(bundle_root, tmp_path):
    # A PYTHONPATH from another installer, and a module in the working directory, that would
    # replace the SDK the runner lives in.
    for folder in (tmp_path / "foreign", bundle_root):
        _write(folder / "polder_sdk" / "__init__.py", "raise SystemExit('shadowed')\n")
    resolved = run_all.resolve_command(
        "probe", {"type": "uv", "command": "pytest", "args": ["--version"]}
    )
    env = {**os.environ, "PYTHONPATH": str(tmp_path / "foreign")}

    done = subprocess.run(
        resolved.cmd,
        cwd=resolved.cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )

    assert done.returncode == 0, done.stderr
    assert "shadowed" not in done.stderr


def test_the_index_pipeline_runs_through_the_bundled_python_too(bundle_root):
    resolved = run_all._resolve_uv("filesystem-agent-index", {"command": "polder-x-pipeline"})

    assert resolved.cmd[:2] == [sys.executable, "-I"]
    assert resolved.cmd[-1] == "polder-x-pipeline"


def test_a_uv_service_needs_its_entry_point_installed(bundle_root):
    assert run_all._uv_prereqs("probe", {"type": "uv", "command": "pytest"}) == []

    hints = run_all._uv_prereqs("x", {"type": "uv", "command": "polder-not-installed"})

    assert len(hints) == 1
    assert "polder-not-installed is not installed in the bundled Python" in hints[0]
    with pytest.raises(ValueError, match="command"):
        run_all.resolve_command("x", {"type": "uv"})


@pytest.mark.parametrize("mode", ["", "prod"])
def test_the_gateway_runs_its_build_with_the_bundled_node(bundle_root, mode):
    services = _shipped()
    if mode:
        services = run_all.apply_mode_overrides(services, mode)

    resolved = run_all.resolve_command("api", services["api"])

    assert resolved.cmd == [
        str(bundle_root.joinpath("runtime", "node", *NODE)),
        str(bundle_root / "apps" / "api" / "dist" / "main.js"),
    ]
    assert resolved.cwd == bundle_root / "apps" / "api"
    assert resolved.env == (services["api"].get("env") or {})
    assert run_all._pnpm_prereqs("api", services["api"]) == []


def test_a_pnpm_service_the_bundle_does_not_ship_cannot_start(bundle_root):
    dev = run_all.apply_mode_overrides(_shipped(), "dev")

    with pytest.raises(FileNotFoundError, match="no built @polder-ai/web"):
        run_all.resolve_command("web", dev["web"])
    with pytest.raises(FileNotFoundError, match="no built root script"):
        run_all.resolve_command("x", {"type": "pnpm", "script": "build"})
    assert run_all._pnpm_prereqs("web", dev["web"]) == [
        "web: the bundle has no built @polder-ai/web to run"
    ]


def test_a_missing_node_or_gateway_build_is_a_prerequisite_hint(bundle_root):
    bundle_root.joinpath("runtime", "node", *NODE).unlink()
    (bundle_root / "apps" / "api" / "dist" / "main.js").unlink()

    hints = run_all._pnpm_prereqs("api", _shipped()["api"])

    assert len(hints) == 2
    assert "no Node.js runtime" in hints[0]
    assert "main.js is missing" in hints[1]


def test_a_missing_model_points_a_bundle_at_the_setup_wizard(bundle_root, monkeypatch):
    monkeypatch.setattr(run_all, "find_llama_server", lambda: Path("/llama/llama-server"))
    spec = {"type": "llama-server", "port": 8005, "model": "models/absent.gguf"}

    hints = run_all._llama_server_prereqs("inference", spec)

    assert hints == [
        "model missing (models/absent.gguf): finish the setup in the browser; it installs the "
        "models"
    ]
    with pytest.raises(FileNotFoundError, match="finish the setup in the browser"):
        run_all.resolve_command("inference", spec)


def test_a_missing_model_in_a_checkout_names_the_download_tool(checkout, monkeypatch):
    monkeypatch.setattr(run_all, "find_llama_server", lambda: Path("/llama/llama-server"))
    spec = {"type": "llama-server", "port": 8005, "model": "models/absent.gguf"}

    assert run_all._llama_server_prereqs("inference", spec) == [
        "model missing (models/absent.gguf): run `python tools/download-models.py download`"
    ]


def test_a_bundle_without_node_cannot_start_the_gateway(tmp_path, monkeypatch, no_tools):
    root = _make_bundle(tmp_path / "b", python="runtime/python")
    monkeypatch.setattr(run_all, "REPO_ROOT", root)

    with pytest.raises(FileNotFoundError, match=r"no Node.js runtime"):
        run_all.resolve_command("api", _shipped()["api"])
    assert "no Node.js runtime" in run_all._pnpm_prereqs("api", _shipped()["api"])[0]


def test_the_web_build_is_never_built_in_a_bundle(bundle_root, capsys):
    selected = [("api", _shipped()["api"])]

    assert run_all.prepare_web_build(selected, skip_build=False) == 0

    assert "the bundle's build" in capsys.readouterr().out


def test_a_bundle_without_the_web_build_warns_and_starts(bundle_root, capsys):
    (bundle_root / "apps" / "web" / "dist" / "web" / "browser" / "index.html").unlink()

    assert run_all.prepare_web_build([("api", _shipped()["api"])], skip_build=False) == 0

    assert "the gateway serves the API only" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# Not a bundle: unchanged
# ---------------------------------------------------------------------------


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    root = tmp_path / "checkout"
    root.mkdir()
    monkeypatch.setattr(run_all, "REPO_ROOT", root)
    return root


def test_a_checkout_still_runs_uv_and_pnpm(checkout, monkeypatch):
    monkeypatch.setattr(run_all, "resolve_uv", lambda: ["/usr/bin/uv"])
    monkeypatch.setattr(run_all, "resolve_pnpm", lambda: ["pnpm"])
    services = _shipped()

    agent = run_all.resolve_command("filesystem-agent", services["filesystem-agent"])
    api = run_all.resolve_command("api", services["api"])

    assert agent.cmd == ["/usr/bin/uv", "run", "--no-sync", "polder-filesystem-server"]
    assert api.cmd == ["pnpm", "--silent", "--filter", "@polder-ai/api", "run", "serve"]
    assert api.cwd == checkout


def test_a_checkout_still_builds_the_web_app(checkout, monkeypatch):
    _write(checkout / "apps" / "web" / "src" / "main.ts")
    monkeypatch.setattr(run_all, "resolve_pnpm", lambda: ["pnpm"])
    built: list[list[str]] = []
    monkeypatch.setattr(run_all, "stream_run", lambda cmd, cwd: built.append(cmd) or 0)

    assert run_all.prepare_web_build([("api", _shipped()["api"])], skip_build=False) == 0

    assert built == [["pnpm", "--filter", "@polder-ai/web", "run", "build"]]


def test_an_unusable_marker_is_named_when_uv_and_pnpm_are_missing(checkout, monkeypatch):
    _write(checkout / "bundle.json", json.dumps({"version": 1, "os": "plan9"}))
    monkeypatch.setattr(run_all, "resolve_uv", lambda: None)
    monkeypatch.setattr(run_all, "resolve_pnpm", lambda: None)
    monkeypatch.delenv("POLDER_UV_BIN", raising=False)
    services = _shipped()

    with pytest.raises(FileNotFoundError, match="built for plan9"):
        run_all.resolve_command("fusion", services["fusion"])
    with pytest.raises(FileNotFoundError, match="built for plan9"):
        run_all.resolve_command("api", services["api"])
    assert any("built for plan9" in hint for hint in run_all._uv_prereqs("fusion", {}))
    assert any("built for plan9" in hint for hint in run_all._pnpm_prereqs("api", {}))
