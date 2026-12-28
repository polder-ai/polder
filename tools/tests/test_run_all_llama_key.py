"""run-all's llama-server API key (#53).

llama-server reflects any Origin with credentials and does not check the Host header, so
without a key every web page in the browser can use the local models. run-all:

- creates one random key per run, or takes the key of the installed inference tiers when there is
  one (ADR 0026), and keeps it for restarts and reloads;
- passes it to every llama-server as LLAMA_API_KEY, through the environment and never argv;
- passes it to the `uv` services (agents, Python services, index runs) as POLDER_LLAMA_API_KEY,
  and to no other child;
- never logs it, and writes it only to the owner-only run.json, next to the control
  token, for the programs it does not start (a pipeline in a second terminal);
- adds --no-slots, --no-ui and --no-cors-credentials to the llama-server argv,
  before `extra_args`.

    uv run pytest tools/tests/test_run_all_llama_key.py -q
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import types
from pathlib import Path
from typing import Any

import pytest

from polder_sdk import runfile
from polder_sdk.llama_key import ENV_KEY_FILE, write_key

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

SERVER_VAR = "LLAMA_API_KEY"
CLIENT_VAR = "POLDER_LLAMA_API_KEY"


class _FakePopen:
    def __init__(self, cmd: list[str], **kwargs: Any) -> None:
        self.cmd = cmd
        self.kwargs = kwargs
        self.stdout: list[str] = []
        self.pid = 4242

    def poll(self) -> int | None:
        return None


@pytest.fixture(autouse=True)
def _fresh_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every test starts without a key of the run, and without inherited key variables."""
    monkeypatch.setattr(run_all, "_llama_key", "", raising=False)
    monkeypatch.setattr(run_all, "ACTIVE_PROFILE", None)
    monkeypatch.delenv(SERVER_VAR, raising=False)
    monkeypatch.delenv(CLIENT_VAR, raising=False)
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


def _llama(extra_args: list[str] | None = None, env: dict[str, str] | None = None) -> dict:
    spec: dict[str, Any] = {"type": "llama-server", "port": 8005, "model": "models/m.gguf"}
    if extra_args is not None:
        spec["extra_args"] = extra_args
    if env is not None:
        spec["env"] = env
    return spec


SPECS: dict[str, dict[str, Any]] = {
    "fusion": {"type": "uv", "command": "polder-fusion", "env": {"HF_HUB_OFFLINE": "1"}},
    "api": {"type": "pnpm", "filter": "@polder-ai/api", "script": "dev", "gateway": True},
    "ollama": {"type": "ollama", "env": {"OLLAMA_HOST": "127.0.0.1:11434"}},
    "custom": {"type": "command", "argv": [sys.executable, "-c", "pass"]},
}


def _start(name: str, spec: dict[str, Any], started: list[_FakePopen]) -> dict[str, str]:
    service = run_all.Service(name, run_all.resolve_command(name, spec))
    assert service.start()
    env: dict[str, str] = started[-1].kwargs["env"]
    return env


# --- argv ------------------------------------------------------------------------------------


def test_llama_server_gets_the_hardening_flags_and_no_key_on_argv(binaries) -> None:
    resolved = run_all.resolve_command("inference", _llama(["--embedding"]))

    port = resolved.cmd.index("--port")
    assert resolved.cmd[port + 2 : port + 5] == [
        "--no-slots",
        "--no-ui",
        "--no-cors-credentials",
    ]
    assert resolved.cmd[-1] == "--embedding", "extra_args come after the hardening flags"
    assert not any("api-key" in part for part in resolved.cmd)
    assert run_all.llama_api_key() not in " ".join(resolved.cmd)
    assert resolved.llama_key_env == SERVER_VAR
    assert SERVER_VAR not in resolved.env, "the key is added only when the child starts"


def test_extra_args_can_turn_the_slots_and_the_web_ui_back_on(binaries) -> None:
    own = ["--slots", "--ui", "--cors-credentials"]
    cmd = run_all.resolve_command("inference", _llama(own)).cmd

    # llama-server applies the last of two opposite flags.
    assert cmd.index("--slots") > cmd.index("--no-slots")
    assert cmd.index("--ui") > cmd.index("--no-ui")
    assert cmd.index("--cors-credentials") > cmd.index("--no-cors-credentials")


# --- environment ----------------------------------------------------------------------------


def test_the_llama_server_child_gets_the_key_as_llama_api_key(binaries, started) -> None:
    env = _start("inference", _llama(), started)

    assert env[SERVER_VAR] == run_all.llama_api_key()
    assert CLIENT_VAR not in env


def test_a_uv_service_gets_the_key_as_polder_llama_api_key(binaries, started) -> None:
    env = _start("fusion", SPECS["fusion"], started)

    assert env[CLIENT_VAR] == run_all.llama_api_key()
    assert env["HF_HUB_OFFLINE"] == "1"
    assert SERVER_VAR not in env


@pytest.mark.parametrize("name", ["api", "ollama", "custom"])
def test_no_other_child_gets_the_key(binaries, started, name: str) -> None:
    env = _start(name, SPECS[name], started)

    assert CLIENT_VAR not in env
    assert SERVER_VAR not in env
    assert run_all.llama_api_key() not in env.values()


def test_an_index_run_gets_the_key(binaries) -> None:
    resolved = run_all._resolve_uv("filesystem-agent-index", {"command": "polder-x-pipeline"})

    assert run_all.child_env(resolved)[CLIENT_VAR] == run_all.llama_api_key()


def test_a_service_env_block_cannot_replace_the_key(binaries, started) -> None:
    env = _start("inference", _llama(env={SERVER_VAR: "from-the-inventory"}), started)

    assert env[SERVER_VAR] == run_all.llama_api_key()


def test_the_key_is_random_url_safe_and_the_same_for_the_whole_run() -> None:
    key = run_all.llama_api_key()

    assert len(key) >= 43  # secrets.token_urlsafe(32)
    assert key.replace("-", "").replace("_", "").isalnum()
    assert run_all.llama_api_key() == key


def test_a_restart_and_a_reload_keep_the_key(binaries, started) -> None:
    service = run_all.Service("inference", run_all.resolve_command("inference", _llama()))
    assert service.start()
    assert service.start()  # a restart starts the same Service again
    # A reload resolves the inventory again and starts new Services.
    reloaded = run_all.plan_services([("inference", _llama()), ("fusion", SPECS["fusion"])], False)
    for runner in reloaded.runners:
        assert runner.start()

    keys = [c.kwargs["env"].get(SERVER_VAR) or c.kwargs["env"][CLIENT_VAR] for c in started]
    assert len(keys) == 4
    assert set(keys) == {run_all.llama_api_key()}


def test_the_gateway_keeps_its_key_variable_when_it_gets_the_control_channel(
    tmp_path, started
) -> None:
    resolved = run_all.ResolvedCommand(
        cmd=["gateway"], cwd=TOOLS_DIR, env={"KEEP": "1"}, llama_key_env=CLIENT_VAR
    )
    runner = run_all.Service("api", resolved)
    options = run_all.ControlOptions(step_s=0.1, run_file=tmp_path / "run.json")
    control = run_all.SupervisorControl(
        [runner],
        [("api", {"type": "command", "argv": ["gateway"], "gateway": True})],
        {},
        options,
        grace_s=1.0,
        request_stop=lambda reason: None,
    )
    assert control.open() is True
    try:
        assert runner.resolved.llama_key_env == CLIENT_VAR
        assert runner.resolved.env["KEEP"] == "1"
    finally:
        control.finish(run_all.StopReport())


def test_a_llama_server_child_ignores_inherited_llama_arg_variables(
    binaries, started, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LLAMA_ARG_CACHE_DISK", "1")
    monkeypatch.setenv("llama_arg_tools", "all")
    monkeypatch.setenv("LLAMA_ARGUMENT_OTHER", "kept")

    env = _start("inference", _llama(), started)

    assert not [name for name in env if name.upper().startswith("LLAMA_ARG_")]
    assert env["LLAMA_ARGUMENT_OTHER"] == "kept"
    assert env[SERVER_VAR] == run_all.llama_api_key()


def test_a_llama_arg_variable_in_the_service_env_reaches_the_llama_server(
    binaries, started, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LLAMA_ARG_CACHE_DISK", "1")

    env = _start("inference", _llama(env={"LLAMA_ARG_THREADS": "4"}), started)

    assert env["LLAMA_ARG_THREADS"] == "4"
    assert "LLAMA_ARG_CACHE_DISK" not in env


@pytest.mark.parametrize("name", ["fusion", "api", "ollama", "custom"])
def test_other_services_still_inherit_llama_arg_variables(
    binaries, started, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    monkeypatch.setenv("LLAMA_ARG_CACHE_DISK", "1")

    env = _start(name, SPECS[name], started)

    assert env["LLAMA_ARG_CACHE_DISK"] == "1"


# --- never logged; on disk only in the owner-only run file -------------------------------


def test_the_key_is_in_run_json_but_not_in_the_log_or_the_status(
    binaries, started, tmp_path, capsys
) -> None:
    llama = run_all.Service("inference", run_all.resolve_command("inference", _llama()))
    fusion = run_all.Service("fusion", run_all.resolve_command("fusion", SPECS["fusion"]))
    run_file = tmp_path / "run.json"
    options = run_all.ControlOptions(step_s=0.1, run_file=run_file)
    selected = [("inference", _llama()), ("fusion", SPECS["fusion"])]
    control = run_all.SupervisorControl(
        [llama, fusion], selected, {}, options, grace_s=1.0, request_stop=lambda reason: None
    )
    assert control.open() is True
    try:
        assert llama.start()
        assert fusion.start()
        on_disk = json.loads(run_file.read_text(encoding="utf-8"))
        written = run_all.read_run_file(run_file)  # the owner-only check passes
        _code, status = control.status()
        control._rewrite_run_file()  # a reload rewrites the file with the same key
        rewritten = json.loads(run_file.read_text(encoding="utf-8"))
    finally:
        control.finish(run_all.StopReport())

    key = run_all.llama_api_key()
    assert started[0].kwargs["env"][SERVER_VAR] == key, "the control: the key did reach the child"
    assert on_disk["llama_api_key"] == key
    assert rewritten["llama_api_key"] == key
    assert written is not None
    assert written.llama_api_key == key
    assert key not in repr(written)
    assert key not in repr(status)
    output = capsys.readouterr()
    assert "starting inference" in output.out + output.err
    assert key not in output.out + output.err


@pytest.mark.parametrize(
    ("extra_args", "shown"),
    [
        (["--api-key", "own-key-value"], "--api-key <redacted>"),
        (["--api-key=own-key-value"], "--api-key=<redacted>"),
    ],
)
def test_an_own_api_key_on_argv_is_hidden_in_the_start_line(
    binaries, started, capsys, extra_args: list[str], shown: str
) -> None:
    _start("inference", _llama(extra_args), started)

    assert started[-1].cmd[-len(extra_args) :] == extra_args, "llama-server still gets it"
    output = capsys.readouterr()
    assert shown in output.out + output.err
    assert "own-key-value" not in output.out + output.err


def test_an_api_key_file_is_not_hidden() -> None:
    line = run_all.loggable_cmd(["llama-server", "--api-key-file", "keys.txt"])

    assert line == "llama-server --api-key-file keys.txt"


def _preflight(tmp_path, monkeypatch, *args: str) -> int:
    """``main()`` up to where services would start, with an inventory of one command."""
    config = tmp_path / "inventory.yaml"
    config.write_text(
        "services:\n  inference:\n    type: command\n    argv: [x]\n    port: 3998\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(run_all, "run", lambda *a, **k: pytest.fail("must not start"))
    monkeypatch.setattr(run_all, "is_listening", lambda address, timeout_s=1.0: False)
    monkeypatch.setattr(sys, "argv", ["run-all.py", "--config", str(config), "--preflight", *args])
    code: int = run_all.main()
    return code


def test_main_drops_an_inherited_key_and_makes_its_own(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv(CLIENT_VAR, "inherited-from-somewhere")

    assert _preflight(tmp_path, monkeypatch, "--no-env-file") == 0

    assert CLIENT_VAR not in os.environ
    assert run_all._llama_key
    assert run_all._llama_key != "inherited-from-somewhere"


def test_the_env_file_cannot_set_the_key_or_the_control_channel(
    tmp_path, monkeypatch, capsys
) -> None:
    owned = (CLIENT_VAR, "POLDER_CONTROL_TOKEN", "POLDER_CONTROL_URL")
    env_file = tmp_path / ".env"
    env_file.write_text(
        f"{CLIENT_VAR}=stale-key-from-the-file\n"
        "POLDER_CONTROL_TOKEN=stale-token-from-the-file\n"
        "POLDER_CONTROL_URL=http://127.0.0.1:1\n"
        "POLDER_TEST_FROM_FILE=1\n",
        encoding="utf-8",
    )
    for name in (*owned, "POLDER_TEST_FROM_FILE"):
        # set, then delete: monkeypatch then removes whatever the test leaves behind
        monkeypatch.setenv(name, "x")
        monkeypatch.delenv(name)

    added = run_all.load_env_file(env_file)

    assert added == 1
    assert os.environ["POLDER_TEST_FROM_FILE"] == "1"
    for name in owned:
        assert name not in os.environ, name
    output = capsys.readouterr()
    assert CLIENT_VAR in output.err + output.out, "the operator is told the file entry is ignored"
    assert "stale-key-from-the-file" not in output.err + output.out
    assert "stale-token-from-the-file" not in output.err + output.out


# --- the key of the installed inference tiers -------------------------------------------------

INSTALLED = "installed-key-not-a-secret"


def _overwrite(path: Path, content: bytes) -> None:
    """Replace what is in the key file and keep who may read it. On Windows its readers may not
    write to it, so the account that owns it takes that right first."""
    if sys.platform == "win32":
        grant = f"*{runfile.current_user_sid()}:F"
        command = [runfile.system_icacls(), str(path), "/grant", grant]
        subprocess.run(command, capture_output=True, timeout=60, check=True)
    with path.open("wb") as out:
        out.write(content)


@pytest.fixture
def installed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "tiers" / "llama-api-key"
    readers = [runfile.current_user_sid()] if sys.platform == "win32" else []
    write_key(path, INSTALLED, readers=readers)
    monkeypatch.setenv(ENV_KEY_FILE, str(path))
    return path


def test_the_installed_key_is_the_key_of_the_run(binaries, started, installed) -> None:
    server = _start("inference", _llama(), started)
    service = _start("fusion", SPECS["fusion"], started)

    assert server[SERVER_VAR] == INSTALLED
    assert service[CLIENT_VAR] == INSTALLED
    assert run_all.mask_run_secrets(f"x {INSTALLED}") == "x <redacted>"


def test_an_unusable_installed_key_gives_a_random_one_and_one_warning(installed, capsys) -> None:
    _overwrite(installed, b"CONTENT-that-is no key\n")

    key = run_all.llama_api_key()

    assert len(key) == 43
    assert run_all.llama_api_key() == key
    output = "".join(capsys.readouterr())
    assert output.count("API key Polder cannot use") == 1
    assert str(installed) in output
    assert "CONTENT" not in output


def test_without_an_installed_key_the_key_is_random_and_nothing_is_said(capsys) -> None:
    assert len(run_all.llama_api_key()) == 43
    assert "".join(capsys.readouterr()) == ""


def test_the_env_file_may_name_the_key_file(tmp_path, monkeypatch, installed) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(f"{ENV_KEY_FILE}={installed}\n", encoding="utf-8")
    monkeypatch.delenv(ENV_KEY_FILE)

    assert _preflight(tmp_path, monkeypatch, "--env-file", str(env_file)) == 0

    assert run_all._llama_key == INSTALLED


def test_an_agent_that_is_not_built_in_gets_neither_the_key_nor_its_file() -> None:
    for agent in ("team-wiki", "llama", "llama-api"):
        assert not run_all.agent_env_allowed(CLIENT_VAR, agent)
        assert not run_all.agent_env_allowed(ENV_KEY_FILE, agent)
