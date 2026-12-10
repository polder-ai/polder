"""Tests for tools/setup.py: the Ollama pre-flight, the dry run, and the closing lines.

Offline: no command runs, no daemon is contacted; everything the script would reach is replaced.

    uv run pytest tools/tests/test_setup.py -q
"""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

TOOLS_DIR = Path(__file__).resolve().parent.parent


def _load_setup():
    if "polder_setup" in sys.modules:
        return sys.modules["polder_setup"]
    if str(TOOLS_DIR) not in sys.path:
        sys.path.insert(0, str(TOOLS_DIR))
    spec = importlib.util.spec_from_file_location("polder_setup", TOOLS_DIR / "setup.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


setup = _load_setup()


@pytest.fixture(autouse=True)
def _no_process(monkeypatch):
    """Whatever a test forgets to replace must not start a process."""

    def refuse(*_args, **_kwargs):
        raise AssertionError("setup must not run a command in a unit test")

    monkeypatch.setattr(setup.subprocess, "run", refuse)
    monkeypatch.delenv(setup.ENV_PROFILE, raising=False)
    monkeypatch.delenv("POLDER_DATA_DIR", raising=False)


def test_the_prereqs_error_names_the_pnpm_install_command(monkeypatch, capsys):
    monkeypatch.setattr(setup.shutil, "which", lambda name: "/bin/node" if name == "node" else None)
    monkeypatch.setattr(setup, "tool_version", lambda *_a, **_k: (26, 0, 0))
    monkeypatch.setattr(setup, "pnpm_command", lambda: None)
    instance = setup.Setup(_args(extra=[]), "cpu-16gb", ("node",))

    assert instance.phase_prereqs() is False

    err = capsys.readouterr().err
    assert "neither pnpm nor corepack found" in err
    assert f"`{setup.pnpm_install_command()}`" in err


def _node_root(tmp_path, monkeypatch, content="26\n"):
    """A checkout root whose .node-version says `content`, as far as setup is concerned."""
    if content is not None:
        (tmp_path / ".node-version").write_text(content, encoding="utf-8")
    monkeypatch.setattr(setup, "REPO_ROOT", tmp_path)
    return tmp_path


def test_a_missing_node_names_the_lts_from_node_version(tmp_path, monkeypatch, capsys):
    _node_root(tmp_path, monkeypatch)
    # Not only PATH: a uv in ~/.local/bin would be found and asked for its version.
    monkeypatch.setattr(setup, "find_uv", lambda: None)
    monkeypatch.setattr(setup.shutil, "which", lambda name: None)
    monkeypatch.setattr(setup, "pnpm_command", lambda: ["/bin/pnpm"])
    instance = setup.Setup(_args(extra=[]), "cpu-16gb", ("node",))

    assert instance.phase_prereqs() is False

    assert "Node.js not found. Install Node.js 26 LTS (https://nodejs.org)." in (
        capsys.readouterr().err
    )


def test_a_too_old_node_names_the_lts_and_the_supported_ranges(tmp_path, monkeypatch, capsys):
    _node_root(tmp_path, monkeypatch)
    monkeypatch.setattr(setup.shutil, "which", lambda name: "/bin/node")
    monkeypatch.setattr(setup, "tool_version", lambda *_a, **_k: (20, 11, 0))
    monkeypatch.setattr(setup, "pnpm_command", lambda: ["/bin/pnpm"])
    instance = setup.Setup(_args(extra=[]), "cpu-16gb", ("node",))

    assert instance.phase_prereqs() is False

    err = capsys.readouterr().err
    assert "install Node.js 26 LTS (22.22.3+ or 24.15+ also work)" in err


def test_the_node_messages_fall_back_without_a_node_version_file(tmp_path, monkeypatch):
    _node_root(tmp_path, monkeypatch, content=None)

    problem = setup.node_problem((20, 11, 0))

    assert problem is not None
    assert "install a Node.js LTS release (" in problem


def test_an_odd_node_major_prefers_the_lts_from_node_version(tmp_path, monkeypatch, capsys):
    _node_root(tmp_path, monkeypatch)
    monkeypatch.setattr(setup.shutil, "which", lambda name: "/bin/node")
    monkeypatch.setattr(setup, "tool_version", lambda *_a, **_k: (27, 0, 0))
    monkeypatch.setattr(setup, "pnpm_command", lambda: ["/bin/pnpm"])
    instance = setup.Setup(_args(extra=[]), "cpu-16gb", ("node",))

    assert instance.phase_prereqs() is True

    assert "prefer Node.js 26 LTS" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("version", "supported"),
    [
        ((20, 19, 0), False),
        ((22, 21, 9), False),
        ((22, 22, 2), False),
        ((22, 22), False),
        ((22, 22, 3), True),
        ((22, 23, 0), True),
        ((23, 11, 0), False),
        ((24, 0, 0), False),
        ((24, 14, 9), False),
        ((24, 15, 0), True),
        ((24, 16, 1), True),
        ((25, 0, 0), True),
        ((26, 0, 0), True),
    ],
)
def test_the_node_minimum_matches_the_engines_range(version, supported):
    assert (setup.node_problem(version) is None) is supported


def test_an_unreadable_node_version_is_a_problem():
    assert setup.node_problem(None) == "could not read the Node.js version"


# ---------------------------------------------------------------------------
# Ollama pre-flight
# ---------------------------------------------------------------------------


def test_a_daemon_that_answers_needs_no_binary_on_path():
    assert setup.ollama_problem("http://127.0.0.1:11434", binary=None, reachable=True) is None


def test_an_installed_but_stopped_ollama_is_told_to_start():
    problem = setup.ollama_problem(
        "http://127.0.0.1:11434", binary="/usr/bin/ollama", reachable=False
    )

    assert problem is not None
    assert "\n" not in problem
    assert "ollama serve" in problem
    assert "http://127.0.0.1:11434" in problem


def test_a_missing_ollama_is_told_to_install():
    problem = setup.ollama_problem("http://127.0.0.1:11434", binary=None, reachable=False)

    assert problem is not None
    assert "\n" not in problem
    assert "https://ollama.com" in problem


def _args(**overrides):
    values = {
        "with_ollama": True,
        "dry_run": False,
        "extra": [],
        "locked": False,
        "accept_license": [],
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _preflight(args, *, binary, models, phases=("models", "ollama")):
    probed: list[str] = []

    def probe(host, timeout=10.0):
        probed.append(host)
        return models

    instance = setup.Setup(args, "cpu-16gb", phases)
    ok = instance.preflight_ollama(which=lambda _name: binary, installed_models=probe)
    return ok, probed


def test_preflight_fails_when_the_daemon_is_down(capsys):
    ok, probed = _preflight(_args(), binary="/usr/bin/ollama", models=None)

    assert not ok
    assert probed == ["http://127.0.0.1:11434"]
    err = capsys.readouterr().err.strip().splitlines()
    assert len(err) == 1
    assert "ollama serve" in err[0]


def test_preflight_passes_when_the_daemon_answers():
    ok, _ = _preflight(_args(), binary=None, models=["qwen3:4b"])

    assert ok


def test_preflight_is_silent_without_with_ollama():
    ok, probed = _preflight(_args(with_ollama=False), binary=None, models=None)

    assert ok
    assert probed == []


def test_preflight_is_skipped_when_the_ollama_phase_is_not_selected():
    ok, probed = _preflight(_args(), binary=None, models=None, phases=("models",))

    assert ok
    assert probed == []


def test_a_dry_run_does_not_probe_the_daemon(capsys):
    ok, probed = _preflight(_args(dry_run=True), binary=None, models=None)

    assert ok
    assert probed == []
    assert "would check" in capsys.readouterr().out


def test_nothing_downloads_when_ollama_is_not_running(monkeypatch, capsys):
    """The check comes before every phase, the model and llama.cpp downloads included."""
    started: list[str] = []
    monkeypatch.setattr(setup, "find_uv", lambda: "/usr/bin/uv")
    monkeypatch.setattr(
        setup.Runner, "run", lambda self, cmd, env=None: started.append(cmd[0]) or 0
    )
    monkeypatch.setattr(setup.shutil, "which", lambda _name: "/usr/bin/ollama")
    monkeypatch.setattr(
        setup,
        "_load_tool",
        lambda *_a: SimpleNamespace(
            DEFAULT_HOST="http://127.0.0.1:11434", installed_models=lambda *_a, **_k: None
        ),
    )

    rc = setup.main(["--profile", "cpu-16gb", "--with-ollama", "--only", "llama,models,ollama"])

    assert rc == 1
    assert started == []
    assert "ollama serve" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# Dry run and closing lines
# ---------------------------------------------------------------------------


def test_a_dry_run_shows_the_real_profile_probe_and_the_next_command(monkeypatch, capsys):
    monkeypatch.setattr(setup, "find_uv", lambda: "/usr/bin/uv")

    rc = setup.main(["--dry-run", "--profile", "cpu-16gb", "--only", "profile"])

    assert rc == 0
    out = capsys.readouterr().out
    assert "<profile probe>" not in out
    assert "polder_sdk.profile" in out
    assert "load_profile" in out
    assert "dry run: nothing was changed" in out
    assert "tools/run-all.py --profile cpu-16gb" in out
    assert "docs/deployment.md" not in out


def test_the_closing_lines_name_the_profile_and_the_config_to_create(tmp_path):
    lines = setup.closing_lines("strix-halo-128gb", root=tmp_path)

    text = "\n".join(lines)
    assert lines[0] == "done. Next:"
    assert "cp agents/filesystem/config.example.yaml agents/filesystem/config.yaml" in text
    assert "tools/run-all.py --profile strix-halo-128gb" in text
    assert "<" not in text, "no placeholder may be left in the output"


def test_an_existing_config_is_not_asked_for_again(tmp_path):
    config = tmp_path / "agents" / "filesystem" / "config.yaml"
    config.parent.mkdir(parents=True)
    config.write_text("sources: {}\n", encoding="utf-8")

    text = "\n".join(setup.closing_lines("cpu-16gb", root=tmp_path))

    assert "cp " not in text
    assert "tools/run-all.py --profile cpu-16gb" in text


def test_without_a_profile_the_run_command_has_no_profile_flag(tmp_path):
    text = "\n".join(setup.closing_lines("", root=tmp_path))

    assert "tools/run-all.py" in text
    assert "--profile" not in text


def test_a_dry_run_says_nothing_was_changed(tmp_path):
    assert "dry run" in setup.closing_lines("cpu-16gb", dry_run=True, root=tmp_path)[0]


# ---------------------------------------------------------------------------
# The filesystem agent's configuration
# ---------------------------------------------------------------------------


def _checkout_with_example(tmp_path: Path) -> Path:
    """A stand-in checkout that holds only the example configuration."""
    example = tmp_path / setup.FILESYSTEM_CONFIG_EXAMPLE
    example.parent.mkdir(parents=True)
    example.write_text("language: en\n", encoding="utf-8")
    return tmp_path


def test_a_missing_filesystem_config_is_created_from_the_example(tmp_path, capsys):
    root = _checkout_with_example(tmp_path)

    created = setup.ensure_filesystem_config(root=root)

    assert created is True
    assert (root / setup.FILESYSTEM_CONFIG).read_text(encoding="utf-8") == "language: en\n"
    lines = [ln for ln in capsys.readouterr().out.splitlines() if "created" in ln]
    assert len(lines) == 1
    assert "config.yaml" in lines[0]
    assert "examples/corpus" in lines[0]


def test_an_existing_filesystem_config_is_never_overwritten(tmp_path, capsys):
    root = _checkout_with_example(tmp_path)
    target = root / setup.FILESYSTEM_CONFIG
    target.write_text("language: nl\n", encoding="utf-8")

    created = setup.ensure_filesystem_config(root=root)

    assert created is False
    assert target.read_text(encoding="utf-8") == "language: nl\n"
    assert "left as it is" in capsys.readouterr().out


def test_a_dry_run_creates_nothing_and_says_what_it_would_do(tmp_path, capsys):
    root = _checkout_with_example(tmp_path)

    created = setup.ensure_filesystem_config(dry_run=True, root=root)

    assert created is False
    assert not (root / setup.FILESYSTEM_CONFIG).exists()
    assert "would create" in capsys.readouterr().out


def test_no_example_means_no_config_and_a_warning(tmp_path, capsys):
    assert setup.ensure_filesystem_config(root=tmp_path) is False
    assert not (tmp_path / setup.FILESYSTEM_CONFIG).exists()
    assert "not found" in capsys.readouterr().err


def test_only_the_filesystem_agent_gets_a_config(tmp_path):
    root = _checkout_with_example(tmp_path)
    for agent in ("confluence", "jira"):
        example = root / "agents" / agent / "config.example.yaml"
        example.parent.mkdir(parents=True)
        example.write_text("x: 1\n", encoding="utf-8")

    setup.ensure_filesystem_config(root=root)

    assert not (root / "agents" / "confluence" / "config.yaml").exists()
    assert not (root / "agents" / "jira" / "config.yaml").exists()


def test_the_closing_lines_after_creating_the_config_have_no_cp_step(tmp_path):
    root = _checkout_with_example(tmp_path)
    assert setup.ensure_filesystem_config(root=root) is True

    text = "\n".join(setup.closing_lines("cpu-16gb", root=root, config_created=True))

    assert "cp " not in text
    assert "tools/run-all.py --profile cpu-16gb" in text
    assert "POLDER_FILESYSTEM_ROOT" in text


def test_a_dry_run_does_not_ask_for_a_copy_either(tmp_path):
    root = _checkout_with_example(tmp_path)

    text = "\n".join(setup.closing_lines("cpu-16gb", dry_run=True, root=root))

    assert "cp " not in text
    assert "tools/run-all.py --profile cpu-16gb" in text


def test_a_failed_creation_still_shows_the_manual_copy(tmp_path):
    text = "\n".join(setup.closing_lines("cpu-16gb", root=tmp_path))

    assert "cp agents/filesystem/config.example.yaml agents/filesystem/config.yaml" in text


def test_main_creates_the_config_and_reports_it(tmp_path, monkeypatch, capsys):
    root = _checkout_with_example(tmp_path)
    monkeypatch.setattr(setup, "REPO_ROOT", root)
    monkeypatch.setattr(setup, "find_uv", lambda: None)

    rc = setup.main(["--only", "profile"])

    assert rc == 0
    assert (root / setup.FILESYSTEM_CONFIG).is_file()
    out = capsys.readouterr().out
    assert out.count("created agents/filesystem/config.yaml") == 1
    assert "cp " not in out


def test_main_in_a_dry_run_leaves_the_checkout_alone(tmp_path, monkeypatch, capsys):
    root = _checkout_with_example(tmp_path)
    monkeypatch.setattr(setup, "REPO_ROOT", root)
    monkeypatch.setattr(setup, "find_uv", lambda: None)

    rc = setup.main(["--dry-run", "--only", "profile"])

    assert rc == 0
    assert not (root / setup.FILESYSTEM_CONFIG).exists()
    assert "would create" in capsys.readouterr().out


def test_the_closing_lines_on_windows_run_run_all_through_uv(tmp_path, monkeypatch):
    # On Windows run-all does not re-run itself with the workspace interpreter, so a bare
    # `python tools/run-all.py` stops on the missing PyYAML.
    monkeypatch.setattr(setup.os, "name", "nt")
    text = "\n".join(setup.closing_lines("cpu-16gb", root=tmp_path))
    assert "uv run python tools/run-all.py --profile cpu-16gb" in text


def test_the_closing_lines_name_the_indexing_step(tmp_path, monkeypatch):
    # A newcomer who runs only what setup prints must also index, or the first question finds
    # nothing. Pin the OS: the line is POSIX syntax here and PowerShell syntax on Windows.
    monkeypatch.setattr(setup.os, "name", "posix")
    text = "\n".join(setup.closing_lines("cpu-16gb", root=tmp_path))
    assert "POLDER_PROFILE=cpu-16gb uv run polder-filesystem-pipeline" in text


def test_the_closing_lines_on_windows_set_the_profile_the_powershell_way(tmp_path, monkeypatch):
    monkeypatch.setattr(setup.os, "name", "nt")
    text = "\n".join(setup.closing_lines("cpu-16gb", root=tmp_path))
    assert '$env:POLDER_PROFILE = "cpu-16gb"; uv run polder-filesystem-pipeline' in text


@pytest.mark.parametrize("os_name", ["posix", "nt"])
def test_the_closing_lines_start_index_and_stop_with_the_polder_command(
    tmp_path, monkeypatch, os_name
):
    # A non-developer needs no second terminal: one command starts, one indexes, one stops,
    # spelled the same in every shell.
    monkeypatch.setattr(setup.os, "name", os_name)
    config = tmp_path / "agents" / "filesystem" / "config.yaml"
    config.parent.mkdir(parents=True)
    config.write_text("sources: {}\n", encoding="utf-8")
    lines = setup.closing_lines("cpu-16gb", root=tmp_path)
    text = "\n".join(lines)

    steps = [line.strip().split("   ")[0] for line in lines[1:4]]
    assert steps == ["uv run polder start", "uv run polder index", "uv run polder stop"]
    assert "second terminal" not in text
    assert "then, in a second terminal" not in text
    # The developer path is still there, on one line of its own.
    developer = [line for line in lines if "Developers:" in line]
    assert len(developer) == 1
    assert "tools/run-all.py --profile cpu-16gb" in developer[0]


@pytest.mark.parametrize(
    ("os_name", "platform", "shown"),
    [("nt", "win32", "Polder.cmd"), ("posix", "darwin", "Polder.command"), ("posix", "linux", "")],
)
def test_the_closing_lines_name_the_double_click_file_of_this_os(
    tmp_path, monkeypatch, os_name, platform, shown
):
    monkeypatch.setattr(setup.os, "name", os_name)
    monkeypatch.setattr(setup.sys, "platform", platform)
    text = "\n".join(setup.closing_lines("cpu-16gb", root=tmp_path))

    if shown:
        assert f"double-click {shown}" in text
    else:
        assert "double-click" not in text


# ---------------------------------------------------------------------------
# The per-user data directory (POLDER_DATA_DIR)
# ---------------------------------------------------------------------------


def _data_env(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    data = tmp_path / "Zoë Müller" / "App Data" / "Polder"
    return data, {"POLDER_DATA_DIR": str(data)}


def test_checkout_mode_writes_the_config_where_it_always_did(tmp_path):
    root = _checkout_with_example(tmp_path / "repo")
    assert setup.filesystem_config_target(root, {}) == root / "agents/filesystem/config.yaml"


def test_with_a_data_dir_the_config_goes_there_and_the_checkout_stays_clean(tmp_path, capsys):
    root = _checkout_with_example(tmp_path / "repo")
    data, env = _data_env(tmp_path)

    assert setup.ensure_filesystem_config(root=root, env=env) is True

    target = data / "config" / "agents" / "filesystem" / "config.yaml"
    assert target.read_text(encoding="utf-8") == "language: en\n"
    assert not (root / setup.FILESYSTEM_CONFIG).exists()
    assert str(target) in capsys.readouterr().out
    # A second run leaves it alone.
    target.write_text("language: nl\n", encoding="utf-8")
    assert setup.ensure_filesystem_config(root=root, env=env) is False
    assert target.read_text(encoding="utf-8") == "language: nl\n"


def test_a_checkout_config_does_not_count_in_data_dir_mode(tmp_path):
    root = _checkout_with_example(tmp_path / "repo")
    (root / setup.FILESYSTEM_CONFIG).write_text("language: en\n", encoding="utf-8")
    data, env = _data_env(tmp_path)

    text = "\n".join(setup.closing_lines("cpu-16gb", root=root, env=env))

    shown = str(data / "config" / "agents" / "filesystem" / "config.yaml")
    assert (f'"{shown}"' if setup.os.name == "nt" else setup.shlex.quote(shown)) in text
    assert f"POLDER_DATA_DIR={data}" in text


def test_the_setup_loader_and_the_sdk_agree_on_the_layout(tmp_path):
    """setup.py loads polder_sdk/paths.py by path; it must be the very same resolver."""
    from polder_sdk import paths as sdk_paths

    loaded = setup.load_sdk_paths()
    assert Path(loaded.__file__).resolve() == Path(sdk_paths.__file__).resolve()
    _, env = _data_env(tmp_path)
    assert loaded.agent_config_file("filesystem", env) == sdk_paths.agent_config_file(
        "filesystem", env
    )


def test_a_relative_data_dir_stops_setup_before_any_phase(monkeypatch, capsys):
    monkeypatch.setenv("POLDER_DATA_DIR", "relative/polder")
    assert setup.main(["--only", "prereqs"]) == 1
    assert "absolute" in capsys.readouterr().err


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX modes")
def test_setup_creates_the_data_dir_owner_only(tmp_path):
    import stat

    data, env = _data_env(tmp_path)
    setup.prepare_data_dir(env)
    root = _checkout_with_example(tmp_path / "repo")
    assert setup.ensure_filesystem_config(root=root, env=env) is True

    for folder in (data, data / "config", data / "models", data / "config" / "agents"):
        assert stat.S_IMODE(folder.stat().st_mode) == 0o700, folder


def test_the_cp_hint_quotes_a_data_dir_path_for_the_shell(tmp_path, monkeypatch):
    monkeypatch.setattr(setup.os, "name", "posix")
    path = tmp_path / "Zoë Müller" / "it's here" / "config.yaml"
    assert setup._shown(path, tmp_path / "repo") == setup.shlex.quote(str(path))


# ---------------------------------------------------------------------------
# The platform configuration in the data directory (<data>/config/polder.yaml)
# ---------------------------------------------------------------------------


def _checkout_with_platform_example(tmp_path: Path) -> Path:
    root = _checkout_with_example(tmp_path)
    (root / setup.PLATFORM_CONFIG_EXAMPLE).write_text(
        "identity:\n  allowAnonymousIdentity: true\n", encoding="utf-8"
    )
    return root


def test_with_a_data_dir_setup_copies_the_whole_platform_example(tmp_path, capsys):
    """A copy, not a stub: a polder.yaml with one key leaves the gateway fail-closed."""
    root = _checkout_with_platform_example(tmp_path / "repo")
    data, env = _data_env(tmp_path)

    assert setup.ensure_platform_config(root=root, env=env) is True

    target = data / "config" / "polder.yaml"
    assert target.read_bytes() == (root / setup.PLATFORM_CONFIG_EXAMPLE).read_bytes()
    assert not (root / setup.PLATFORM_CONFIG).exists()
    out = capsys.readouterr().out
    assert str(target) in out
    assert "polder.example.yaml" in out
    # A second run leaves an edited file alone.
    target.write_text("paths:\n  modelsDir: /srv/models\n", encoding="utf-8")
    assert setup.ensure_platform_config(root=root, env=env) is False
    assert target.read_text(encoding="utf-8") == "paths:\n  modelsDir: /srv/models\n"
    assert "left as it is" in capsys.readouterr().out


def test_checkout_mode_creates_no_platform_config(tmp_path):
    root = _checkout_with_platform_example(tmp_path)
    assert setup.ensure_platform_config(root=root, env={}) is False
    assert not (root / setup.PLATFORM_CONFIG).exists()


@pytest.mark.parametrize("where", ["POLDER_CONFIG", "checkout"])
def test_an_explicit_or_checkout_platform_config_is_not_hidden(tmp_path, where, capsys):
    root = _checkout_with_platform_example(tmp_path / "repo")
    data, env = _data_env(tmp_path)
    if where == "checkout":
        (root / setup.PLATFORM_CONFIG).write_text("language: nl\n", encoding="utf-8")
    else:
        env = {**env, "POLDER_CONFIG": str(tmp_path / "mine.yaml")}

    assert setup.ensure_platform_config(root=root, env=env) is False

    assert not (data / "config" / "polder.yaml").exists()
    assert "not created" in capsys.readouterr().out


def test_a_dry_run_creates_no_platform_config(tmp_path, capsys):
    root = _checkout_with_platform_example(tmp_path / "repo")
    data, env = _data_env(tmp_path)
    assert setup.ensure_platform_config(dry_run=True, root=root, env=env) is False
    assert not (data / "config").exists()
    assert "would create" in capsys.readouterr().out


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX modes")
def test_the_platform_config_folder_is_owner_only(tmp_path):
    import stat

    root = _checkout_with_platform_example(tmp_path / "repo")
    data, env = _data_env(tmp_path)
    assert setup.ensure_platform_config(root=root, env=env) is True
    for folder in (data, data / "config"):
        assert stat.S_IMODE(folder.stat().st_mode) == 0o700, folder


def test_main_in_data_dir_mode_creates_both_configs(tmp_path, monkeypatch, capsys):
    root = _checkout_with_platform_example(tmp_path / "repo")
    data, env = _data_env(tmp_path)
    monkeypatch.setenv("POLDER_DATA_DIR", env["POLDER_DATA_DIR"])
    monkeypatch.delenv("POLDER_CONFIG", raising=False)
    monkeypatch.setattr(setup, "REPO_ROOT", root)
    monkeypatch.setattr(setup, "find_uv", lambda: None)

    assert setup.main(["--only", "profile"]) == 0

    assert (data / "config" / "polder.yaml").is_file()
    assert (data / "config" / "agents" / "filesystem" / "config.yaml").is_file()
    assert "created" in capsys.readouterr().out


# --profile auto and the state.json record
# ---------------------------------------------------------------------------


def _selection(**overrides) -> dict:
    values = {
        "profile_id": "amd-unified-64gb",
        "reason": "Recommended: amd-unified-64gb. This computer has 96 GB of memory and ...",
        "warnings": [],
        "needs_confirmation": False,
        "current_profile_id": None,
        "profile_to_use": "amd-unified-64gb",
    }
    values.update(overrides)
    return values


def test_the_selection_is_the_last_json_line_of_the_output():
    output = 'warning: something\n{"not": "this"}\n' + setup.json.dumps(_selection()) + "\nbye\n"

    assert setup.parse_selection(output)["profile_id"] == "amd-unified-64gb"
    assert setup.parse_selection("Traceback ...\nModuleNotFoundError: yaml\n") is None


def test_auto_uses_the_profile_to_use():
    chosen, lines = setup.auto_profile_choice(_selection(warnings=["memory is tight"]))

    assert chosen == "amd-unified-64gb"
    assert lines[0][0] == "info"
    assert lines[0][1].startswith("Recommended: amd-unified-64gb.")
    assert ("warn", "memory is tight") in lines  # the level is a tag, not text in the line
    assert not any("WARNING" in text for _, text in lines)
    assert not any(level == "error" for level, _ in lines)


def test_auto_shows_the_notices_as_information():
    chosen, lines = setup.auto_profile_choice(
        _selection(notices=["hardware changed; amd-unified-64gb still fits"])
    )

    assert chosen == "amd-unified-64gb"
    assert ("info", "hardware changed; amd-unified-64gb still fits") in lines


def test_auto_never_switches_after_a_hardware_change():
    chosen, lines = setup.auto_profile_choice(
        _selection(
            needs_confirmation=True,
            current_profile_id="cpu-16gb",
            profile_to_use=None,
            warnings=["hardware changed"],
        )
    )

    assert chosen is None
    assert lines[-1] == (
        "error",
        "--profile auto does not switch profiles on its own. Pass --profile amd-unified-64gb "
        "to use the recommendation, or --profile cpu-16gb to keep it.",
    )
    assert [level for level, _ in lines].count("error") == 1  # only the refusal
    assert ("warn", "hardware changed") in lines


def test_auto_without_a_match_asks_for_a_profile():
    chosen, lines = setup.auto_profile_choice(_selection(profile_id=None, profile_to_use=None))

    assert chosen is None
    assert lines[-1][0] == "error"
    assert "found no profile for this computer. Pass --profile <id>" in lines[-1][1]


def test_the_active_server_is_a_gpu_build_or_nothing(tmp_path):
    server = str(tmp_path / "llama-server")
    vulkan = setup.json.dumps({"server": server, "backend": "vulkan", "version": "b1"})
    cpu = setup.json.dumps({"server": server, "backend": "cpu", "version": "b1"})

    unpinned = setup.json.dumps(
        {"server": server, "backend": "vulkan", "version": "b1", "pinned": False}
    )

    assert setup.parse_active_server("log line\n" + vulkan + "\n") == (server, True)
    assert setup.parse_active_server(unpinned) == (server, False)
    assert setup.parse_active_server(cpu) is None  # a CPU-only build is never asked
    assert setup.parse_active_server("{}") is None  # nothing installed
    with pytest.raises(ValueError, match="no JSON object"):
        setup.parse_active_server("[setup-llama] ERROR: broken record")
    with pytest.raises(ValueError, match="no `server` path and `backend` name"):
        setup.parse_active_server('{"server": "x"}')  # no backend


def _auto_checkout(tmp_path: Path, monkeypatch) -> Path:
    root = _checkout_with_example(tmp_path)
    (root / "profiles").mkdir()
    for name in ("cpu-16gb", "amd-unified-64gb"):
        (root / "profiles" / f"{name}.yaml").write_text(
            f"profile:\n  id: {name}\n  role: serving\n", encoding="utf-8"
        )
    monkeypatch.setattr(setup, "REPO_ROOT", root)
    monkeypatch.delenv(setup.ENV_PROFILES_DIR, raising=False)
    # main() exports the chosen profile; setenv first so the test restores the variable.
    monkeypatch.setenv(setup.ENV_PROFILE, "")
    monkeypatch.delenv(setup.ENV_PROFILE)
    monkeypatch.setattr(setup, "find_uv", lambda: "/usr/bin/uv")
    return root


def _fake_commands(monkeypatch, selection_output: str, active_server: tuple[int, str] = (0, "{}")):
    """Runner.capture answers the llama.cpp query, the hardware detection, and the profile probe.

    ``active_server`` is the (rc, output) of ``setup-llama.py --active-server``: by default
    nothing is installed. ``Runner.run`` records.
    """
    captured: list[list[str]] = []
    ran: list[list[str]] = []

    def capture(self, cmd, env=None):
        captured.append(list(cmd))
        if "--active-server" in cmd:
            return active_server
        if "select" in cmd:
            return 0, selection_output
        return 0, "profile: example\n@@extras@@\n"

    monkeypatch.setattr(setup.Runner, "capture", capture)
    monkeypatch.setattr(setup.Runner, "run", lambda self, cmd, env=None: ran.append(cmd) or 0)
    return captured, ran


def _select_command(captured: list[list[str]]) -> list[str]:
    return next(cmd for cmd in captured if "select" in cmd)


def test_main_with_auto_detects_runs_the_phases_and_records_the_choice(
    tmp_path, monkeypatch, capsys
):
    _auto_checkout(tmp_path, monkeypatch)
    captured, ran = _fake_commands(monkeypatch, setup.json.dumps(_selection()))

    rc = setup.main(["--profile", "auto", "--only", "profile"])

    assert rc == 0
    assert captured[0] == [  # first the installed llama.cpp is asked: nothing installed here
        "/usr/bin/uv",
        "run",
        "--no-sync",
        "python",
        str(setup.TOOLS_DIR / "setup-llama.py"),
        "--active-server",
    ]
    assert captured[1] == [
        "/usr/bin/uv",
        "run",
        "--no-sync",
        "python",
        "-m",
        "polder_sdk.profile",
        "select",
        "--json",
    ]
    assert captured[2][-1] == "amd-unified-64gb"  # the profile phase validates the choice
    assert ran == [
        [
            "/usr/bin/uv",
            "run",
            "--no-sync",
            "python",
            "-m",
            "polder_sdk.profile",
            "record",
            "amd-unified-64gb",
            "--chosen",
            "auto",
        ]
    ]
    out = capsys.readouterr().out
    assert "profile: amd-unified-64gb (--profile auto)" in out
    assert "tools/run-all.py --profile amd-unified-64gb" in out
    assert setup.os.environ[setup.ENV_PROFILE] == "amd-unified-64gb"


def test_main_with_auto_stops_before_any_phase_on_a_hardware_change(tmp_path, monkeypatch, capsys):
    _auto_checkout(tmp_path, monkeypatch)
    selection = _selection(
        needs_confirmation=True, current_profile_id="cpu-16gb", profile_to_use=None
    )
    captured, ran = _fake_commands(monkeypatch, setup.json.dumps(selection))

    rc = setup.main(["--profile", "auto", "--only", "profile,llama,models"])

    assert rc == 1
    assert len(captured) == 2  # the llama.cpp query and the detection: no profile probe
    assert ran == []  # nothing installed or downloaded, nothing recorded
    shown = capsys.readouterr()
    assert "Pass --profile amd-unified-64gb to use the recommendation" in shown.err
    assert shown.err.count("[setup] ERROR:") == 1


def test_main_with_auto_explains_a_failed_detection(tmp_path, monkeypatch, capsys):
    _auto_checkout(tmp_path, monkeypatch)
    _fake_commands(monkeypatch, "error: No module named 'polder_sdk'\n")

    assert setup.main(["--profile", "auto", "--only", "profile"]) == 1
    assert "hardware detection failed" in capsys.readouterr().err


def test_main_with_auto_needs_uv(tmp_path, monkeypatch, capsys):
    _auto_checkout(tmp_path, monkeypatch)
    monkeypatch.setattr(setup, "find_uv", lambda: None)

    assert setup.main(["--profile", "auto", "--only", "profile"]) == 1
    assert "pass --profile <id> instead" in capsys.readouterr().err


def test_a_dry_run_with_auto_detects_but_records_nothing(tmp_path, monkeypatch, capsys):
    _auto_checkout(tmp_path, monkeypatch)
    captured, ran = _fake_commands(monkeypatch, setup.json.dumps(_selection()))

    assert setup.main(["--dry-run", "--profile", "auto", "--only", "profile"]) == 0
    assert any("select" in cmd for cmd in captured)
    assert not any("record" in cmd for cmd in ran)


def test_an_explicit_profile_is_recorded_as_explicit(tmp_path, monkeypatch):
    _auto_checkout(tmp_path, monkeypatch)
    captured, ran = _fake_commands(monkeypatch, "")

    assert setup.main(["--profile", "cpu-16gb", "--only", "profile"]) == 0
    assert not any("select" in cmd for cmd in captured)
    assert ran[-1][-4:] == ["record", "cpu-16gb", "--chosen", "explicit"]


def test_a_refusal_prints_one_error_and_the_rest_at_their_own_level(tmp_path, monkeypatch, capsys):
    _auto_checkout(tmp_path, monkeypatch)
    selection = _selection(
        needs_confirmation=True,
        current_profile_id="cpu-16gb",
        profile_to_use=None,
        warnings=["memory is tight"],
    )
    _fake_commands(monkeypatch, setup.json.dumps(selection))

    assert setup.main(["--profile", "auto", "--only", "profile"]) == 1

    shown = capsys.readouterr()
    assert shown.err.count("[setup] ERROR:") == 1
    assert "[setup] ERROR: --profile auto does not switch profiles" in shown.err
    assert "[setup] WARNING: memory is tight" in shown.err
    assert "[setup] Recommended: amd-unified-64gb." in shown.out  # information, not an error
    assert "Recommended:" not in shown.err


def test_a_hardware_change_that_keeps_the_profile_goes_on_and_records(
    tmp_path, monkeypatch, capsys
):
    _auto_checkout(tmp_path, monkeypatch)
    selection = _selection(
        current_profile_id="amd-unified-64gb",
        hardware_changed=True,
        notices=["This computer's hardware changed since amd-unified-64gb was chosen; it stays."],
    )
    _, ran = _fake_commands(monkeypatch, setup.json.dumps(selection))

    assert setup.main(["--profile", "auto", "--only", "profile"]) == 0

    shown = capsys.readouterr()
    assert "[setup] This computer's hardware changed since amd-unified-64gb" in shown.out
    assert "ERROR" not in shown.err
    assert ran[-1][-4:] == ["record", "amd-unified-64gb", "--chosen", "auto"]


def _server_record(tmp_path: Path, backend: str) -> tuple[str, str]:
    server = str(tmp_path / "llama.cpp" / "llama-server")
    return server, setup.json.dumps({"server": server, "backend": backend, "version": "b1"})


def test_a_gpu_llama_cpp_build_is_passed_to_the_detection(tmp_path, monkeypatch, capsys):
    _auto_checkout(tmp_path, monkeypatch)
    server, record = _server_record(tmp_path, "vulkan")
    captured, _ = _fake_commands(monkeypatch, setup.json.dumps(_selection()), (0, record + "\n"))

    assert setup.main(["--profile", "auto", "--only", "profile"]) == 0

    assert _select_command(captured)[-3:] == ["--json", "--with-llama", server]
    assert "WARNING" not in capsys.readouterr().err


def test_a_cpu_llama_cpp_build_is_not_asked(tmp_path, monkeypatch, capsys):
    _auto_checkout(tmp_path, monkeypatch)
    _, record = _server_record(tmp_path, "cpu")
    captured, _ = _fake_commands(monkeypatch, setup.json.dumps(_selection()), (0, record))

    assert setup.main(["--profile", "auto", "--only", "profile"]) == 0

    assert "--with-llama" not in _select_command(captured)
    assert "WARNING" not in capsys.readouterr().err


def test_no_llama_cpp_build_means_no_with_llama_and_no_warning(tmp_path, monkeypatch, capsys):
    _auto_checkout(tmp_path, monkeypatch)
    captured, _ = _fake_commands(monkeypatch, setup.json.dumps(_selection()), (0, "{}\n"))

    assert setup.main(["--profile", "auto", "--only", "profile"]) == 0

    assert "--with-llama" not in _select_command(captured)
    assert "WARNING" not in capsys.readouterr().err


@pytest.mark.parametrize(
    "answer",
    [
        (1, "[setup-llama] ERROR: active.json is not valid JSON\n"),
        (0, "not json at all\n"),
        (127, "cannot run uv"),
    ],
)
def test_a_failed_llama_cpp_query_warns_once_and_selection_carries_on(
    tmp_path, monkeypatch, capsys, answer
):
    _auto_checkout(tmp_path, monkeypatch)
    captured, ran = _fake_commands(monkeypatch, setup.json.dumps(_selection()), answer)

    assert setup.main(["--profile", "auto", "--only", "profile"]) == 0

    assert "--with-llama" not in _select_command(captured)
    err_lines = capsys.readouterr().err.splitlines()
    assert [line for line in err_lines if line.startswith("[setup] WARNING:")] == [
        line for line in err_lines if "could not read the installed llama.cpp" in line
    ]
    assert len([line for line in err_lines if line.startswith("[setup] WARNING:")]) == 1
    assert not any(line.startswith("[setup] ERROR:") for line in err_lines)
    assert ran[-1][-4:] == ["record", "amd-unified-64gb", "--chosen", "auto"]


def test_a_dry_run_asks_llama_cpp_but_does_not_run_its_server(tmp_path, monkeypatch, capsys):
    _auto_checkout(tmp_path, monkeypatch)
    server, record = _server_record(tmp_path, "vulkan")
    captured, ran = _fake_commands(monkeypatch, setup.json.dumps(_selection()), (0, record))

    assert setup.main(["--dry-run", "--profile", "auto", "--only", "profile"]) == 0

    assert any("--active-server" in cmd for cmd in captured)
    assert "--with-llama" not in _select_command(captured)  # never runs the llama-server
    assert (
        f"a real run would pass --with-llama {setup.shlex.quote(server)} to detection"
        in capsys.readouterr().out
    )
    assert not any("record" in cmd for cmd in ran)


def test_an_unpinned_llama_cpp_build_warns_once(tmp_path, monkeypatch, capsys):
    _auto_checkout(tmp_path, monkeypatch)
    server = str(tmp_path / "llama.cpp" / "llama-server")
    record = setup.json.dumps(
        {"server": server, "backend": "vulkan", "version": "b1", "pinned": False}
    )
    captured, _ = _fake_commands(monkeypatch, setup.json.dumps(_selection()), (0, record))

    assert setup.main(["--profile", "auto", "--only", "profile"]) == 0

    assert _select_command(captured)[-3:] == ["--json", "--with-llama", server]
    warnings = [
        line for line in capsys.readouterr().err.splitlines() if line.startswith("[setup] WARNING:")
    ]
    assert len(warnings) == 1
    assert "not pinned" in warnings[0]
    assert "--allow-unpinned" in warnings[0]


# --- the memory fit check before the model download (issue #230) -------------------------


def _fit(status: str = "fits", **overrides) -> str:
    """The JSON `python -m polder_sdk.profile fit --json` prints (the contract's keys)."""
    result = {
        "profile": "cpu-16gb",
        "status": status,
        "message": "The models fit in memory",
        "advice": "",
        "models": ["example-model"],
        "pools": [{"pool": "ram", "needed_gb": 4.0, "available_gb": 16.0}],
        "reason": "",
    }
    result.update(overrides)
    return setup.json.dumps(result)


def _models_phase(
    monkeypatch,
    fit_answer: tuple[int, str],
    *,
    active_server: tuple[int, str] = (0, "{}"),
    dry_run: bool = False,
    download_rc: int = 0,
):
    """A Setup whose models phase runs against fake commands.

    Returns ``(instance, events)``: ``events`` lists ``("fit", cmd)`` for the memory check,
    ``("download", cmd)`` for the download, and ``("llama-query", cmd)``, in the order they ran.
    """
    monkeypatch.setattr(setup, "find_uv", lambda: "/usr/bin/uv")
    events: list[tuple[str, list[str]]] = []
    fit_envs: list[dict[str, str] | None] = []

    def capture(self, cmd, env=None):
        if "--active-server" in cmd:
            events.append(("llama-query", list(cmd)))
            return active_server
        assert "fit" in cmd, f"unexpected captured command: {cmd}"
        events.append(("fit", list(cmd)))
        fit_envs.append(env)
        return fit_answer

    def run(self, cmd, env=None):
        kind = "fit" if "fit" in cmd else "download"
        events.append((kind, list(cmd)))
        return download_rc

    monkeypatch.setattr(setup.Runner, "capture", capture)
    monkeypatch.setattr(setup.Runner, "run", run)
    instance = setup.Setup(_args(dry_run=dry_run, allow_unpinned=False), "cpu-16gb", ("models",))
    instance.fit_envs = fit_envs  # type: ignore[attr-defined]
    return instance, events


def _kinds(events) -> list[str]:
    return [kind for kind, _ in events if kind != "llama-query"]


def test_fit_check_runs_before_the_model_download(monkeypatch):
    """Catches a check placed after (or instead of) the download: a warning that comes too late."""
    instance, events = _models_phase(monkeypatch, (0, _fit()))

    assert instance.phase_models() is True

    assert _kinds(events) == ["fit", "download"]
    fit_cmd = next(cmd for kind, cmd in events if kind == "fit")
    assert fit_cmd[-5:] == ["-m", "polder_sdk.profile", "fit", "cpu-16gb", "--json"][-5:]
    assert "--with-llama" not in fit_cmd  # nothing installed here


def test_fit_check_passes_a_gpu_llama_build_to_the_check(tmp_path, monkeypatch):
    """Catches a check that ignores the installed llama.cpp and so knows no device memory."""
    server, record = _server_record(tmp_path, "vulkan")
    instance, events = _models_phase(monkeypatch, (0, _fit()), active_server=(0, record))

    assert instance.phase_models() is True

    fit_cmd = next(cmd for kind, cmd in events if kind == "fit")
    assert fit_cmd[-3:] == ["--json", "--with-llama", server]


def test_fit_warning_does_not_block_the_download(monkeypatch, capsys):
    """Catches a check that stops setup (or skips the download) when the models do not fit."""
    answer = _fit(
        "does_not_fit",
        message="The models of cpu-16gb need 40.0 GB, 16.0 GB is available",
        advice="Choose a smaller profile.",
    )
    instance, events = _models_phase(monkeypatch, (0, answer))

    assert instance.phase_models() is True

    assert _kinds(events) == ["fit", "download"]
    warnings = [
        line for line in capsys.readouterr().err.splitlines() if line.startswith("[setup] WARNING:")
    ]
    assert warnings == [
        "[setup] WARNING: The models of cpu-16gb need 40.0 GB, 16.0 GB is available. "
        "Choose a smaller profile. The download continues; to choose another profile, "
        "run setup again with --profile <id>."
    ]


def test_a_failing_download_is_still_reported_after_a_warning(monkeypatch):
    """Catches a fit check that swallows the download's own result."""
    instance, events = _models_phase(
        monkeypatch, (0, _fit("does_not_fit", advice="x")), download_rc=1
    )

    assert instance.phase_models() is False
    assert _kinds(events) == ["fit", "download"]


@pytest.mark.parametrize("status", ["fits", "skipped"])
def test_a_fit_or_skipped_check_is_one_information_line(monkeypatch, capsys, status):
    """Catches a warning (or silence) for a check that found nothing wrong."""
    message = "The models fit in memory" if status == "fits" else "Memory is not known here"
    instance, _ = _models_phase(monkeypatch, (0, _fit(status, message=message)))

    assert instance.phase_models() is True

    shown = capsys.readouterr()
    assert f"[setup] {message}\n" in shown.out
    assert "WARNING" not in shown.err


@pytest.mark.parametrize(
    "answer",
    [
        (1, "error: unknown profile 'cpu-16gb'\n"),
        (0, "this is not json\n"),
        (0, '{"status": "fits"}\n'),  # no message
        (0, '{"status": "maybe", "message": "?"}\n'),  # a status the contract does not have
        (127, "cannot run uv"),
    ],
)
def test_failed_fit_check_only_warns(monkeypatch, capsys, answer):
    """Catches a check that fails the phase, or hides the failure, on rc 1 or malformed JSON."""
    instance, events = _models_phase(monkeypatch, answer)

    assert instance.phase_models() is True

    assert _kinds(events) == ["fit", "download"]
    err_lines = capsys.readouterr().err.splitlines()
    warnings = [line for line in err_lines if line.startswith("[setup] WARNING:")]
    assert len(warnings) == 1
    assert "could not check whether the models of profile cpu-16gb fit in memory" in warnings[0]
    assert f"(rc={answer[0]})" in warnings[0]
    assert warnings[0].endswith("the download continues")
    assert not any(line.startswith("[setup] ERROR:") for line in err_lines)


def test_a_failed_fit_check_shows_a_short_printable_last_line(monkeypatch, capsys):
    """Catches subprocess output reaching the terminal uncapped or with control characters."""
    noisy = "first line\n\x1b[31m" + "x" * 5000 + "\x07\x00 end\n"
    instance, _ = _models_phase(monkeypatch, (1, noisy))

    assert instance.phase_models() is True

    warning = capsys.readouterr().err
    for control in ("\x1b", "\x07", "\x00"):
        assert control not in warning
    assert "first line" not in warning  # only the last line
    assert len(warning) < 600


def test_dry_run_fit_check_never_passes_with_llama(tmp_path, monkeypatch, capsys):
    """Catches a dry run that runs a third-party llama-server (or the check) through the fit CLI."""
    server, record = _server_record(tmp_path, "vulkan")
    instance, events = _models_phase(
        monkeypatch, (0, _fit()), active_server=(0, record), dry_run=True
    )

    assert instance.phase_models() is True

    fit_runs = [cmd for kind, cmd in events if kind == "fit"]
    assert len(fit_runs) == 1  # only printed through Runner.run (a dry run runs nothing)
    assert "--with-llama" not in fit_runs[0]
    assert fit_runs[0][-3:] == ["fit", "cpu-16gb", "--json"]
    assert (
        f"a real run would pass --with-llama {setup.shlex.quote(server)} to the fit check"
        in capsys.readouterr().out
    )


def _unpinned_record(tmp_path: Path) -> tuple[str, str]:
    server = str(tmp_path / "llama.cpp" / "llama-server")
    record = setup.json.dumps(
        {"server": server, "backend": "vulkan", "version": "b1", "pinned": False}
    )
    return server, record


def test_fit_check_does_not_run_an_unpinned_llama_build(tmp_path, monkeypatch, capsys):
    """Catches `--with-llama` for a build installed with --allow-unpinned: its checksum was
    never verified, and `--with-llama` makes the fit CLI execute it."""
    server, record = _unpinned_record(tmp_path)
    instance, events = _models_phase(monkeypatch, (0, _fit()), active_server=(0, record))

    assert instance.phase_models() is True

    fit_cmd = next(cmd for kind, cmd in events if kind == "fit")
    assert "--with-llama" not in fit_cmd
    assert server not in fit_cmd
    assert fit_cmd[-3:] == ["fit", "cpu-16gb", "--json"]
    assert "not asking the unpinned llama.cpp build" in capsys.readouterr().out


def test_an_unpinned_build_with_auto_warns_once_and_is_not_run_by_the_fit_check(
    tmp_path, monkeypatch, capsys
):
    """Catches the warning printing a second time (once for detection, once for the fit check),
    and the build being asked twice."""
    _auto_checkout(tmp_path, monkeypatch)
    server, record = _unpinned_record(tmp_path)
    captured, _ = _fake_commands(monkeypatch, setup.json.dumps(_selection()), (0, record))
    instance = setup.Setup(_args(profile="auto", allow_unpinned=False), "", ("profile", "models"))

    assert instance.choose_auto_profile() is True
    assert instance.phase_models() is True

    err_lines = capsys.readouterr().err.splitlines()
    assert len([line for line in err_lines if "is not pinned" in line]) == 1
    assert len([cmd for cmd in captured if "--active-server" in cmd]) == 1
    assert _select_command(captured)[-3:] == ["--json", "--with-llama", server]  # as before
    fit_cmd = next(cmd for cmd in captured if "fit" in cmd)
    assert "--with-llama" not in fit_cmd


def test_a_failed_llama_query_warns_once_across_detection_and_the_fit_check(
    tmp_path, monkeypatch, capsys
):
    _auto_checkout(tmp_path, monkeypatch)
    _fake_commands(monkeypatch, setup.json.dumps(_selection()), (1, "broken"))
    instance = setup.Setup(_args(profile="auto", allow_unpinned=False), "", ("profile", "models"))

    assert instance.choose_auto_profile() is True
    instance.phase_models()

    err_lines = capsys.readouterr().err.splitlines()
    assert (
        len([line for line in err_lines if "could not read the installed llama.cpp" in line]) == 1
    )


def test_fit_check_reads_the_checkout_not_another_polder_root(monkeypatch):
    """Catches a fit subprocess that resolves POLDER_ROOT from the caller's environment and
    so reads another tools/models.yaml than the download does."""
    monkeypatch.setenv("POLDER_ROOT", "/elsewhere/not-this-checkout")
    instance, _ = _models_phase(monkeypatch, (0, _fit()))

    assert instance.phase_models() is True

    [env] = instance.fit_envs
    assert env is not None
    assert env["POLDER_ROOT"] == str(setup.REPO_ROOT)
    assert env["PATH"] == os.environ["PATH"]  # the rest of the environment is kept
