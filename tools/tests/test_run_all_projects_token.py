"""run-all's projects token.

Without a token, any local process can create and change projects through the filesystem agent's
/projects routes. run-all, as for the document-tools token:

- creates one random token per run and keeps it for restarts and reloads;
- passes it as POLDER_FILESYSTEM_PROJECTS_TOKEN, through the environment and never argv, to
  exactly the children whose spec has `projects_token: true`, whatever their type (the shipped
  inventory flags the filesystem agent and the API gateway);
- drops an inherited value, ignores one in the .env file, and does not let a service's `env:`
  replace it;
- never logs it, and does not write it to run.json or show it in --list.

    uv run pytest tools/tests/test_run_all_projects_token.py -q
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
import yaml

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

TOKEN_VAR = "POLDER_FILESYSTEM_PROJECTS_TOKEN"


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
    """Every test starts without tokens of the run, and without an inherited variable."""
    monkeypatch.setattr(run_all, "_projects_token", "", raising=False)
    monkeypatch.setattr(run_all, "_document_tools_token", "", raising=False)
    monkeypatch.setattr(run_all, "_llama_key", "", raising=False)
    monkeypatch.setattr(run_all, "ACTIVE_PROFILE", None)
    monkeypatch.delenv(TOKEN_VAR, raising=False)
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


@pytest.mark.parametrize("name", ["files", "gateway"])
def test_a_flagged_child_gets_the_token(binaries, started, name: str) -> None:
    env = _start(name, SPECS[name], started)

    assert env[TOKEN_VAR] == run_all.projects_token()


@pytest.mark.parametrize("name", ["tools", "fusion", "web", "inference", "ollama", "custom"])
def test_no_unflagged_child_gets_the_token(binaries, started, name: str) -> None:
    env = _start(name, SPECS[name], started)

    assert TOKEN_VAR not in env
    assert run_all.projects_token() not in env.values()


def test_the_document_tools_flag_does_not_give_the_projects_token(binaries, started) -> None:
    env = _start("tools", SPECS["tools"], started)

    assert env["POLDER_DOCUMENT_TOOLS_TOKEN"] == run_all.document_tools_token()
    assert TOKEN_VAR not in env
    assert run_all.projects_token() not in env.values()


def test_the_projects_flag_does_not_give_the_document_tools_token(binaries, started) -> None:
    env = _start("files", SPECS["files"], started)

    assert env[TOKEN_VAR] == run_all.projects_token()
    assert "POLDER_DOCUMENT_TOOLS_TOKEN" not in env


def test_the_gateway_gets_both_tokens_and_they_differ(binaries, started) -> None:
    env = _start("gateway", SPECS["gateway"], started)

    assert env[TOKEN_VAR] == run_all.projects_token()
    assert env["POLDER_DOCUMENT_TOOLS_TOKEN"] == run_all.document_tools_token()
    assert env[TOKEN_VAR] != env["POLDER_DOCUMENT_TOOLS_TOKEN"]


def test_the_flag_works_for_any_type(binaries, started) -> None:
    env = _start("custom", {**SPECS["custom"], "projects_token": True}, started)

    assert env[TOKEN_VAR] == run_all.projects_token()


def test_the_flag_false_is_no_token(binaries, started) -> None:
    spec = {**SPECS["files"], "projects_token": False}
    env = _start("files", spec, started)

    assert run_all.resolve_command("files", spec).projects_token_env == ""
    assert TOKEN_VAR not in env


@pytest.mark.parametrize("value", ["yes", 1, "true"])
def test_a_flag_that_is_not_a_bool_is_refused(binaries, value: object) -> None:
    with pytest.raises(ValueError, match=r"files: projects_token must be true or false"):
        run_all.resolve_command("files", {**SPECS["files"], "projects_token": value})


def test_the_shipped_inventory_flags_the_filesystem_agent_and_the_gateway_only() -> None:
    raw = yaml.safe_load((TOOLS_DIR / "run-all.yaml").read_text(encoding="utf-8"))

    flagged = {
        name
        for name, spec in raw["services"].items()
        for block in (spec, spec.get("dev") or {}, spec.get("prod") or {})
        if block.get("projects_token")
    }
    assert flagged == {"filesystem-agent", "api"}
    assert raw["services"]["filesystem-agent"]["projects_token"] is True
    assert raw["services"]["api"]["projects_token"] is True


def test_an_index_pipeline_run_does_not_get_the_token(binaries, started, tmp_path) -> None:
    spec = {**SPECS["files"], "index": {"pipeline": "polder-filesystem-pipeline"}}
    options = run_all.ControlOptions(step_s=0.1, run_file=tmp_path / "run.json")
    control = run_all.SupervisorControl(
        [], [("files", spec)], {}, options, grace_s=1.0, request_stop=lambda reason: None
    )

    result = control._trigger("files", spec)

    assert result["status"] == "started", result
    assert TOKEN_VAR not in started[-1].kwargs["env"]
    assert run_all.projects_token() not in started[-1].kwargs["env"].values()


# --- never on argv or in the resolved env; cannot be replaced -----------------------------------


@pytest.mark.parametrize("name", ["files", "gateway"])
def test_the_token_is_added_only_when_the_child_starts(binaries, name: str) -> None:
    resolved = run_all.resolve_command(name, SPECS[name])

    assert resolved.projects_token_env == TOKEN_VAR
    assert TOKEN_VAR not in resolved.env
    assert run_all.projects_token() not in " ".join(resolved.cmd)
    assert run_all.projects_token() not in resolved.env.values()


def test_a_service_env_block_cannot_replace_the_token(binaries, started) -> None:
    spec = {**SPECS["files"], "env": {TOKEN_VAR: "from-the-inventory-file"}}
    env = _start("files", spec, started)

    assert env[TOKEN_VAR] == run_all.projects_token()


def test_the_token_is_random_url_safe_and_the_same_for_the_whole_run() -> None:
    token = run_all.projects_token()

    # secrets.token_urlsafe(32): 43 characters, inside the agent's 16-512 rule
    assert 16 <= len(token) <= 512
    assert len(token) >= 43
    assert token.replace("-", "").replace("_", "").isalnum()
    assert token.isascii()
    assert run_all.projects_token() == token
    assert token != run_all.llama_api_key()
    assert token != run_all.document_tools_token()


def test_the_token_is_remembered_as_a_run_secret() -> None:
    token = run_all.projects_token()

    assert run_all.mask_run_secrets(f"error: {token}") == "error: <redacted>"


def test_a_restart_and_a_reload_keep_the_token(binaries, started) -> None:
    service = run_all.Service("files", run_all.resolve_command("files", SPECS["files"]))
    assert service.start()
    assert service.start()  # a restart starts the same Service again
    # A reload resolves the inventory again and starts new Services.
    reloaded = run_all.plan_services(
        [("files", SPECS["files"]), ("gateway", SPECS["gateway"])], False
    )
    for runner in reloaded.runners:
        assert runner.start()

    tokens = [c.kwargs["env"][TOKEN_VAR] for c in started]
    assert len(tokens) == 4
    assert set(tokens) == {run_all.projects_token()}


def test_the_gateway_keeps_the_token_when_it_gets_the_control_channel(
    binaries, tmp_path, started
) -> None:
    runner = run_all.Service("gateway", run_all.resolve_command("gateway", SPECS["gateway"]))
    options = run_all.ControlOptions(step_s=0.1, run_file=tmp_path / "run.json")
    control = run_all.SupervisorControl(
        [runner],
        [("gateway", SPECS["gateway"])],
        {},
        options,
        grace_s=1.0,
        request_stop=lambda reason: None,
    )
    assert control.open() is True
    try:
        assert runner.start()
    finally:
        control.finish(run_all.StopReport())

    env = started[-1].kwargs["env"]
    assert env[TOKEN_VAR] == run_all.projects_token()
    assert "POLDER_CONTROL_TOKEN" in env
    assert TOKEN_VAR not in runner.resolved.env


# --- never logged; not on disk ------------------------------------------------------------


def test_the_token_is_not_in_run_json_the_log_or_the_status(
    binaries, started, tmp_path, capsys
) -> None:
    files = run_all.Service("files", run_all.resolve_command("files", SPECS["files"]))
    gateway = run_all.Service("gateway", run_all.resolve_command("gateway", SPECS["gateway"]))
    run_file = tmp_path / "run.json"
    options = run_all.ControlOptions(step_s=0.1, run_file=run_file)
    selected = [("files", SPECS["files"]), ("gateway", SPECS["gateway"])]
    control = run_all.SupervisorControl(
        [files, gateway], selected, {}, options, grace_s=1.0, request_stop=lambda reason: None
    )
    assert control.open() is True
    try:
        assert files.start()
        assert gateway.start()
        on_disk = run_file.read_text(encoding="utf-8")
        written = run_all.read_run_file(run_file)
        _code, status = control.status()
        control._rewrite_run_file()  # a reload rewrites the file
        rewritten = run_file.read_text(encoding="utf-8")
    finally:
        control.finish(run_all.StopReport())

    token = run_all.projects_token()
    assert started[0].kwargs["env"][TOKEN_VAR] == token, (
        "the control: the token did reach the child"
    )
    assert token not in on_disk
    assert token not in rewritten
    assert TOKEN_VAR not in on_disk
    assert "projects" not in json.dumps(json.loads(on_disk)).lower()
    assert written is not None
    assert token not in repr(written)
    assert token not in repr(status)
    output = capsys.readouterr()
    assert "starting files" in output.out + output.err
    assert token not in output.out + output.err


def _inventory(tmp_path: Path) -> Path:
    config = tmp_path / "inventory.yaml"
    config.write_text(
        "services:\n"
        "  files:\n"
        "    type: command\n"
        "    argv: [x]\n"
        "    port: 3996\n"
        "    projects_token: true\n",
        encoding="utf-8",
    )
    return config


def test_list_does_not_show_the_token(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(
        sys,
        "argv",
        ["run-all.py", "--config", str(_inventory(tmp_path)), "--no-env-file", "--list"],
    )

    assert run_all.main() == 0

    output = capsys.readouterr()
    assert "files" in output.out
    assert run_all._projects_token
    assert run_all._projects_token not in output.out + output.err


def test_main_drops_an_inherited_token_and_makes_its_own(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv(TOKEN_VAR, "inherited-from-somewhere")
    monkeypatch.setattr(run_all, "run", lambda *a, **k: pytest.fail("must not start"))
    monkeypatch.setattr(run_all, "is_listening", lambda address, timeout_s=1.0: False)
    monkeypatch.setattr(
        sys,
        "argv",
        ["run-all.py", "--config", str(_inventory(tmp_path)), "--no-env-file", "--preflight"],
    )

    assert run_all.main() == 0

    assert TOKEN_VAR not in os.environ
    assert run_all._projects_token
    assert run_all._projects_token != "inherited-from-somewhere"


def test_the_env_file_cannot_set_the_token(tmp_path, monkeypatch, capsys) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        f"{TOKEN_VAR}=stale-token-from-the-file\nPOLDER_TEST_FROM_FILE=1\n", encoding="utf-8"
    )
    for name in (TOKEN_VAR, "POLDER_TEST_FROM_FILE"):
        # set, then delete: monkeypatch then removes whatever the test leaves behind
        monkeypatch.setenv(name, "x")
        monkeypatch.delenv(name)

    added = run_all.load_env_file(env_file)

    assert added == 1
    assert os.environ["POLDER_TEST_FROM_FILE"] == "1"
    assert TOKEN_VAR not in os.environ
    output = capsys.readouterr()
    assert TOKEN_VAR in output.err + output.out, "the operator is told the file entry is ignored"
    assert "stale-token-from-the-file" not in output.err + output.out
