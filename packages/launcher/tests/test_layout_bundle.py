"""Tests for a packaged installation (bundle.json): its data directory, its first start, and the
double-click entries that ship in the bundle.

uv run pytest packages/launcher/tests/test_layout_bundle.py -q
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from polder_launcher import cli
from polder_launcher.cli import EXIT_FAILED, Context
from polder_launcher.layout import Installation, load_installation
from polder_launcher.runall import preflight, spawn_detached
from polder_sdk import paths

REPO = Path(__file__).resolve().parents[3]
BUNDLE_ENTRIES = REPO / "deploy" / "bundle"
SHIPPED_EXAMPLE = REPO / "agents" / "filesystem" / "config.example.yaml"
EXAMPLE_OF_0_1_1 = REPO / "tools/tests/fixtures/filesystem-config.example.0.1.1.yaml"
EXAMPLE_PLATFORM = "# synthetic polder.example.yaml for a test\napi:\n  port: 3000\n"
EXAMPLE_FILESYSTEM = "# synthetic filesystem config.example.yaml for a test\nsources: {}\n"


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _root(path: Path, marker: dict[str, object] | str | None) -> Path:
    _write(path / "tools" / "run-all.py", "# stub\n")
    if marker is not None:
        text = marker if isinstance(marker, str) else json.dumps(marker)
        _write(path / "bundle.json", text)
    return path


def _marker(**overrides: object) -> dict[str, object]:
    return {
        "version": 1,
        "os": sys.platform,
        "arch": "x86_64",
        "runtime": {"python": "runtime/python"},
        **overrides,
    }


@pytest.fixture
def user(tmp_path, monkeypatch) -> dict[str, str]:
    """A user whose home and data folders have spaces and accents in their names."""
    home = tmp_path / "Users" / "José Ünal"
    home.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    return {
        "LOCALAPPDATA": str(home / "AppData" / "Local"),
        "XDG_DATA_HOME": str(home / "Dätä Ördner"),
    }


def _expected_default(env: dict[str, str]) -> Path:
    if sys.platform == "win32":
        return Path(env["LOCALAPPDATA"]) / "Polder"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Polder"
    return Path(env["XDG_DATA_HOME"]) / "polder"


def test_a_bundle_gets_the_per_user_data_directory(tmp_path, user):
    root = _root(tmp_path / "Program Files" / "Pölder", _marker())

    installation = load_installation(env=user, cwd=root, module_file=root / "x.py")

    expected = _expected_default(user)
    assert installation.data_dir == expected
    assert installation.env[paths.ENV_DATA_DIR] == str(expected)
    assert "José Ünal" in str(expected)
    assert installation.bundle.is_bundle
    # The run file and the logs follow the data directory, never the read-only bundle.
    assert installation.run_file.is_relative_to(expected)
    assert installation.log_dir.is_relative_to(expected)


def test_the_shell_wins_over_the_bundle_default(tmp_path, user):
    root = _root(tmp_path / "bundle", _marker())
    chosen = tmp_path / "Mijn gegevens"

    installation = load_installation(
        env={**user, paths.ENV_DATA_DIR: str(chosen)}, cwd=root, module_file=root / "x.py"
    )

    assert installation.data_dir == chosen


def test_dot_env_wins_over_the_bundle_default(tmp_path, user):
    root = _root(tmp_path / "bundle", _marker())
    chosen = tmp_path / "from env file"
    _write(root / ".env", f'POLDER_DATA_DIR="{chosen}"\n')

    installation = load_installation(env=user, cwd=root, module_file=root / "x.py")

    assert installation.data_dir == chosen


def test_a_checkout_keeps_its_files_in_the_checkout(tmp_path, user):
    root = _root(tmp_path / "checkout", None)

    installation = load_installation(env=user, cwd=root, module_file=root / "x.py")

    assert installation.data_dir is None
    assert paths.ENV_DATA_DIR not in installation.env
    assert not installation.bundle.is_bundle
    assert installation.bundle.problem == ""


def test_an_unusable_marker_gets_no_default_and_says_why(tmp_path, user):
    root = _root(tmp_path / "bundle", _marker(os="plan9"))

    installation = load_installation(env=user, cwd=root, module_file=root / "x.py")

    assert installation.data_dir is None
    assert "built for plan9" in installation.bundle.problem


# ---------------------------------------------------------------------------
# polder start in a bundle
# ---------------------------------------------------------------------------


def _start_args() -> argparse.Namespace:
    return argparse.Namespace(
        profile=None,
        no_browser=True,
        timeout=1.0,
        only="",
        skip="",
        config="",
        skip_build=False,
    )


def _failing_preflight(cmd, **kwargs):
    return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="ERROR: stop here for the test")


def _bundle_with_setup(root: Path) -> Path:
    """A bundle with setup's helpers and the example configs, but no SDK sources."""
    _root(root, _marker())
    for name in ("setup.py", "bootstrap_helpers.py", "setup_jobs.py", "control_channel.py"):
        shutil.copyfile(REPO / "tools" / name, root / "tools" / name)
    _write(root / "polder.example.yaml", EXAMPLE_PLATFORM)
    _write(root / "agents" / "filesystem" / "config.example.yaml", EXAMPLE_FILESYSTEM)
    return root


def test_the_first_start_of_a_bundle_creates_the_data_directory_and_configs(tmp_path, user):
    root = _bundle_with_setup(tmp_path / "Pölder app")
    installation = load_installation(env=user, cwd=root, module_file=root / "x.py")
    data = installation.data_dir
    assert data is not None
    assert not (root / "packages").exists()  # setup gets the installed SDK, not sources
    lines: list[str] = []
    ctx = Context(load=lambda: installation, run=_failing_preflight, out=lines.append)

    assert cli.cmd_start(_start_args(), ctx) == EXIT_FAILED  # the preflight stops it

    for name in paths.TOP_LEVEL_DIRS:
        assert (data / name).is_dir()
    assert (data / "config" / "polder.yaml").read_text(encoding="utf-8") == EXAMPLE_PLATFORM
    filesystem = data / "config" / "agents" / "filesystem" / "config.yaml"
    assert filesystem.read_text(encoding="utf-8") == EXAMPLE_FILESYSTEM
    assert f"Your Polder data: {data}" in lines
    assert any("[setup] created" in line for line in lines)
    # Nothing lands in the bundle, and nothing of setup stays loaded in this process.
    assert not (root / "polder.yaml").exists()
    assert not (root / "agents" / "filesystem" / "config.yaml").exists()
    assert "polder_setup_for_launcher" not in sys.modules
    assert sys.modules.get("polder_sdk_paths_for_setup") is not paths


def test_a_second_start_keeps_the_configs_a_user_edited(tmp_path, user):
    root = _bundle_with_setup(tmp_path / "bundle")
    installation = load_installation(env=user, cwd=root, module_file=root / "x.py")
    data = installation.data_dir
    assert data is not None
    edited = _write(data / "config" / "polder.yaml", "# mine\n")
    ctx = Context(load=lambda: installation, run=_failing_preflight, out=lambda _t: None)

    cli.cmd_start(_start_args(), ctx)

    assert edited.read_text(encoding="utf-8") == "# mine\n"


def _filesystem_config_after_a_start(tmp_path, user, text: str) -> tuple[str, list[str]]:
    """Start a bundle with the real example over a data folder whose config is ``text``."""
    root = _bundle_with_setup(tmp_path / "bundle")
    shutil.copyfile(SHIPPED_EXAMPLE, root / "agents" / "filesystem" / "config.example.yaml")
    installation = load_installation(env=user, cwd=root, module_file=root / "x.py")
    data = installation.data_dir
    assert data is not None
    config = _write(data / "config" / "agents" / "filesystem" / "config.yaml", text)
    lines: list[str] = []
    ctx = Context(load=lambda: installation, run=_failing_preflight, out=lines.append)
    cli.cmd_start(_start_args(), ctx)
    return config.read_text(encoding="utf-8"), lines


@pytest.mark.parametrize("folder", ["/srv/documents", None], ids=["own folder", "sample"])
def test_an_update_refreshes_the_untouched_config_of_an_earlier_release(tmp_path, user, folder):
    """0.1.1 named English only for OCR; nobody chose that, so the update brings Dutch too."""
    old, new = (path.read_text(encoding="utf-8") for path in (EXAMPLE_OF_0_1_1, SHIPPED_EXAMPLE))
    sample = 'path: "${POLDER_FILESYSTEM_ROOT:-../../examples/corpus}"'
    assert sample in old
    assert sample in new
    if folder is not None:
        old, new = (text.replace(sample, f'path: "{folder}"') for text in (old, new))
    assert 'languages: ["eng"] ' in old

    text, lines = _filesystem_config_after_a_start(tmp_path, user, old)

    assert text == new
    assert 'languages: ["eng", "nld"]' in text
    assert any("your documents folder is kept" in line for line in lines)
    assert "polder_setup_jobs_for_launcher" not in sys.modules


def test_an_update_leaves_a_config_changed_by_hand(tmp_path, user):
    old = EXAMPLE_OF_0_1_1.read_text(encoding="utf-8")
    edited = old.replace("max_pages: 10 ", "max_pages: 25 ")
    assert edited != old

    text, lines = _filesystem_config_after_a_start(tmp_path, user, edited)

    assert text == edited
    assert not any("documents folder is kept" in line for line in lines)


def test_a_refresh_that_fails_does_not_stop_the_start(tmp_path, user, monkeypatch):
    def fail(*_args):
        raise PermissionError("read-only")

    monkeypatch.setattr(os, "replace", fail)
    old = EXAMPLE_OF_0_1_1.read_text(encoding="utf-8")

    text, lines = _filesystem_config_after_a_start(tmp_path, user, old)

    assert text == old
    assert any("stay as they are" in line and "read-only" in line for line in lines)
    assert any("Polder cannot start" in line for line in lines)  # the preflight, reached


def test_an_unusable_bundle_does_not_start_or_write_anything(tmp_path, user):
    root = _root(tmp_path / "bundle", "{broken")
    installation = load_installation(env=user, cwd=root, module_file=root / "x.py")
    lines: list[str] = []

    def no_run(*_args, **_kwargs):
        raise AssertionError("nothing may run")

    ctx = Context(load=lambda: installation, run=no_run, out=lines.append)

    assert cli.cmd_start(_start_args(), ctx) == EXIT_FAILED

    assert any("not valid UTF-8 JSON" in line and "Install Polder again" in line for line in lines)
    assert sorted(p.name for p in root.iterdir()) == ["bundle.json", "tools"]


def test_a_checkout_start_prepares_nothing(tmp_path, user):
    root = _root(tmp_path / "checkout", None)
    installation = Installation(root=root, env=dict(user))
    lines: list[str] = []
    ctx = Context(load=lambda: installation, run=_failing_preflight, out=lines.append)

    assert cli.cmd_start(_start_args(), ctx) == EXIT_FAILED

    assert not any(line.startswith("Your Polder data") for line in lines)
    assert not _expected_default(user).exists()


# ---------------------------------------------------------------------------
# The double-click entries of a bundle
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "python"),
    [
        ("Polder.cmd", r"runtime\python\python.exe"),
        ("Polder.command", "runtime/python/bin/python3"),
    ],
)
def test_each_bundle_entry_starts_the_bundled_launcher(name, python):
    text = (BUNDLE_ENTRIES / name).read_text(encoding="utf-8")

    assert python in text
    assert "-I -m polder_launcher.cli" in text
    assert "POLDER_ROOT" in text
    for word in ("uv ", "uv.exe", "pnpm", "corepack", "pip ", "curl", "http"):
        assert word not in text, f"{name} must not use {word.strip()}"
    for command in ("start", "stop", "status", "index", "logs", "doctor"):
        assert command in text


def test_the_windows_bundle_entry_uses_crlf():
    raw = (BUNDLE_ENTRIES / "Polder.cmd").read_bytes()

    assert b"\r\n" in raw
    assert raw.count(b"\n") == raw.count(b"\r\n")


def test_the_macos_bundle_entry_is_a_shell_script():
    path = BUNDLE_ENTRIES / "Polder.command"

    assert path.read_text(encoding="utf-8").startswith("#!/bin/sh\n")
    if os.name != "nt":
        assert path.stat().st_mode & 0o100, "Finder runs only an executable .command"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell")
def test_the_macos_bundle_entry_parses():
    path = BUNDLE_ENTRIES / "Polder.command"

    assert subprocess.run(["sh", "-n", str(path)], check=False).returncode == 0


# ---------------------------------------------------------------------------
# How the launcher runs Python, and how its messages name the command
# ---------------------------------------------------------------------------


def _recording_run(calls: list[list[str]]):
    def run(cmd, **kwargs):
        calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")

    return run


@pytest.mark.parametrize(("marker", "flags"), [(_marker(), ["-E", "-s"]), (None, [])])
def test_run_all_is_isolated_only_in_a_bundle(tmp_path, marker, flags):
    root = _root(tmp_path / "install", marker)
    installation = Installation(root=root, env={paths.ENV_DATA_DIR: str(tmp_path / "data")})
    calls: list[list[str]] = []
    started: list[list[str]] = []

    def popen(cmd, **kwargs):
        started.append(list(cmd))
        return object()

    preflight(installation, ["--profile", "auto"], _recording_run(calls))
    spawn_detached(installation, [], popen)

    assert installation.python_cmd == [sys.executable, *flags]
    assert calls == [
        [
            sys.executable,
            *flags,
            str(root / "tools" / "run-all.py"),
            "--preflight",
            "--profile",
            "auto",
        ]
    ]
    assert started[0][: len(flags) + 3] == [
        sys.executable,
        *flags,
        str(root / "tools" / "run-all.py"),
        "--detached",
    ]


def test_run_all_started_isolated_still_finds_its_siblings_and_ignores_pythonpath(tmp_path):
    # The real run-all under the bundle's flags: tools/ stays importable (-I would drop it),
    # and a PYTHONPATH that shadows the SDK is ignored.
    installation = Installation(root=_root(tmp_path / "bundle", _marker()), env={})
    foreign = tmp_path / "foreign"
    _write(foreign / "polder_sdk" / "__init__.py", "raise SystemExit('shadowed')\n")
    _write(foreign / "control_channel.py", "raise SystemExit('shadowed')\n")
    env = {**os.environ, "PYTHONPATH": str(foreign)}

    done = subprocess.run(
        [*installation.python_cmd, str(REPO / "tools" / "run-all.py"), "--help"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        check=False,
    )

    assert done.returncode == 0, done.stderr
    assert "shadowed" not in done.stdout + done.stderr


@pytest.mark.parametrize(
    ("marker", "windows", "expected"),
    [
        (None, True, "uv run polder stop"),
        (None, False, "uv run polder stop"),
        (_marker(), True, r".\Polder.cmd stop"),
        (_marker(), False, "./Polder.command stop"),
    ],
)
def test_messages_name_the_command_of_this_installation(tmp_path, marker, windows, expected):
    installation = Installation(root=_root(tmp_path / "install", marker), env={})

    assert installation.polder_command("stop", windows=windows) == expected


def test_a_bundle_start_never_tells_the_user_to_run_uv(tmp_path, user):
    root = _bundle_with_setup(tmp_path / "bundle")
    installation = load_installation(env=user, cwd=root, module_file=root / "x.py")
    lines: list[str] = []
    ctx = Context(load=lambda: installation, run=_failing_preflight, out=lines.append)

    cli.cmd_start(_start_args(), ctx)

    text = "\n".join(lines)
    assert f"`{installation.polder_command('doctor')}` checks everything" in text
    assert r".\Polder.cmd doctor" in text if os.name == "nt" else "./Polder.command doctor" in text
    assert "uv run" not in text
