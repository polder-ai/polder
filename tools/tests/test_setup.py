"""Tests for tools/setup.py: the Ollama pre-flight, the dry run, and the closing lines.

Offline: no command runs, no daemon is contacted; everything the script would reach is replaced.

    uv run pytest tools/tests/test_setup.py -q
"""

from __future__ import annotations

import importlib.util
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
