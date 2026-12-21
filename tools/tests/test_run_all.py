"""Tests for run-all: inventory, service types, supervision, Ctrl+C shutdown, modes, logs.

Offline: no service is started, every child process is a fake.

    uv run pytest tools/tests/test_run_all.py -q
"""

from __future__ import annotations

import importlib.util
import re
import socket
import sys
import threading
from pathlib import Path

import pytest

TOOLS_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = TOOLS_DIR.parent
WINDOWS_DEPLOY_DIR = REPO_ROOT / "deploy" / "windows"


def _load_run_all():
    # The file name has a hyphen, so a plain import cannot reach it. Reuse the module
    # when another test file already loaded it, so all tests share one module state.
    if "run_all" in sys.modules:
        return sys.modules["run_all"]
    if str(TOOLS_DIR) not in sys.path:
        sys.path.insert(0, str(TOOLS_DIR))
    spec = importlib.util.spec_from_file_location("run_all", TOOLS_DIR / "run-all.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve annotations through it
    spec.loader.exec_module(module)
    return module


run_all = _load_run_all()
import bootstrap_helpers  # noqa: E402 - on sys.path once run-all is loaded


@pytest.fixture(autouse=True)
def _no_model_pin_check(monkeypatch):
    """The fake models here are empty files: test_model_pin.py covers the pin check (#311)."""
    monkeypatch.setattr(run_all, "verify_model_pin", lambda *_args, **_kwargs: None)


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class FakeService:
    """A child that got the Ctrl+C and exits by itself at ``exits_at``."""

    def __init__(
        self, name: str, clock: FakeClock, exits_at: float | None, shell_wrapped: bool = False
    ) -> None:
        self.name = name
        self.clock = clock
        self.exits_at = exits_at
        self.shell_wrapped = shell_wrapped
        self.stopped_at: float | None = None

    @property
    def running(self) -> bool:
        if self.stopped_at is not None:
            return False
        return self.exits_at is None or self.clock.now < self.exits_at

    def stop(self) -> None:
        if self.running:
            self.stopped_at = self.clock.now


def _let_exit(services, clock, grace=20.0, force=None):
    return run_all.let_services_exit(
        services,
        grace,
        force or threading.Event(),
        clock=clock,
        sleep=clock.sleep,
    )


# ---------------------------------------------------------------------------
# Ctrl+C: let services finish their own shutdown
# ---------------------------------------------------------------------------


def test_services_that_exit_in_time_are_never_killed():
    clock = FakeClock()
    agent = FakeService("filesystem-agent", clock, exits_at=3.0)
    fusion = FakeService("fusion", clock, exits_at=1.0)

    left = _let_exit([agent, fusion], clock)

    assert left == []
    assert agent.stopped_at is None
    assert fusion.stopped_at is None
    assert clock.now < 3.5  # returns as soon as the last one is gone


def test_a_service_still_running_after_the_grace_period_is_left_to_the_caller():
    clock = FakeClock()
    stuck = FakeService("filesystem-agent", clock, exits_at=None)
    quick = FakeService("fusion", clock, exits_at=1.0)

    left = _let_exit([stuck, quick], clock, grace=20.0)

    assert left == [stuck]
    assert 20.0 <= clock.now < 20.5
    assert stuck.stopped_at is None  # run() stops it right after


def test_cmd_wrappers_are_stopped_at_once():
    """cmd.exe would sit at "Terminate batch job (Y/N)?" for the whole grace."""
    clock = FakeClock()
    web = FakeService("web", clock, exits_at=None, shell_wrapped=True)
    agent = FakeService("filesystem-agent", clock, exits_at=2.0)

    left = _let_exit([web, agent], clock)

    assert web.stopped_at == 0.0
    assert agent.stopped_at is None
    assert left == []


def test_a_second_ctrl_c_ends_the_wait_after_a_short_forced_exit_window():
    clock = FakeClock()
    stuck = FakeService("filesystem-agent", clock, exits_at=None)
    force = threading.Event()
    force.set()

    left = _let_exit([stuck], clock, force=force)

    assert left == [stuck]
    window = run_all.FORCED_EXIT_WINDOW_S
    assert window <= clock.now < window + 0.5


def test_a_second_ctrl_c_mid_wait_cuts_the_grace_period_short():
    clock = FakeClock()
    stuck = FakeService("filesystem-agent", clock, exits_at=None)
    force = threading.Event()

    def sleep(seconds: float) -> None:
        clock.sleep(seconds)
        if clock.now >= 5.0:
            force.set()

    left = run_all.let_services_exit([stuck], 20.0, force, clock=clock, sleep=sleep)

    assert left == [stuck]
    window = run_all.FORCED_EXIT_WINDOW_S
    assert 5.0 + window <= clock.now < 5.0 + window + 0.5


def test_a_service_already_exiting_at_the_second_ctrl_c_is_not_killed():
    """The second Ctrl+C reached it too; killing it would cut that exit short."""
    clock = FakeClock()
    exiting = FakeService("jira-agent", clock, exits_at=1.0)
    force = threading.Event()
    force.set()

    left = _let_exit([exiting], clock, force=force)

    assert left == []
    assert exiting.stopped_at is None


def test_nothing_to_wait_for_returns_immediately():
    clock = FakeClock()
    gone = FakeService("document-tools", clock, exits_at=0.0)

    assert _let_exit([gone], clock) == []
    assert clock.now == 0.0


class FakePopen:
    def __init__(self, cmd, **kwargs) -> None:
        self.cmd = cmd
        self.kwargs = kwargs
        self.stdout = iter(())
        self.pid = 4242

    def poll(self) -> int:
        return 0


@pytest.mark.parametrize(
    ("executable", "wrapped"),
    [
        # shutil.which("pnpm") appends PATHEXT as written there: upper case.
        (r"AppData\Local\corepack\bin\pnpm.CMD", True),
        (r"AppData\Local\corepack\bin\pnpm.cmd", True),
        (r"tools\start.Bat", True),
        (r".venv\Scripts\python.exe", False),
    ],
)
def test_a_batch_shim_is_run_as_cmd_wrapper_whatever_its_case(
    monkeypatch, executable: str, wrapped: bool
) -> None:
    monkeypatch.setattr(bootstrap_helpers, "IS_WINDOWS", True)
    started: list[FakePopen] = []

    def fake_popen(cmd, **kwargs):
        started.append(FakePopen(cmd, **kwargs))
        return started[-1]

    monkeypatch.setattr(run_all.subprocess, "Popen", fake_popen)
    service = run_all.Service(
        "web",
        run_all.ResolvedCommand(cmd=[executable, "run", "dev"], cwd=TOOLS_DIR, env={}),
    )

    service.start()

    assert service.shell_wrapped is wrapped
    assert started[0].kwargs["shell"] is wrapped


def test_batch_shims_need_no_shell_outside_windows(monkeypatch) -> None:
    monkeypatch.setattr(bootstrap_helpers, "IS_WINDOWS", False)

    assert bootstrap_helpers.needs_shell(["/usr/local/bin/pnpm.CMD"]) is False


# ---------------------------------------------------------------------------
# Service types and the shipped inventory
# ---------------------------------------------------------------------------


def _shipped() -> dict:
    return run_all.load_services(run_all.DEFAULT_CONFIG)


def test_the_shipped_inventory_matches_the_v0_1_layout_and_ports():
    services = _shipped()

    commands = {n: s.get("command") for n, s in services.items() if s["type"] == "uv"}
    assert commands == {
        "filesystem-agent": "polder-filesystem-server",
        "confluence-agent": "polder-confluence-server",
        "jira-agent": "polder-jira-server",
        "fusion": "polder-fusion",
        "rerank": "polder-rerank",
        "document-tools": "polder-document-tools",
    }
    ports = {n: run_all.service_port(s) for n, s in services.items()}
    assert ports == {
        "ollama": None,  # skip_if_listening covers it
        "inference": 8005,
        "embedding-shared": 8010,
        "filesystem-agent": 7777,
        "confluence-agent": 8888,
        "jira-agent": 9999,
        "fusion": 8001,
        "rerank": 8004,
        "document-tools": 8007,
        "api": 3000,
        "web": 4200,
        "proxy": None,
    }
    assert services["api"]["filter"] == "@polder-ai/api"
    assert services["web"]["filter"] == "@polder-ai/web"


def test_every_shipped_type_has_a_handler():
    for name, spec in _shipped().items():
        assert spec["type"] in run_all.SERVICE_TYPES, name


def test_the_shipped_inventory_never_overrides_the_loopback_binding():
    services = _shipped()

    assert services["ollama"]["env"]["OLLAMA_HOST"].startswith("127.0.0.1:")
    for name, spec in services.items():
        argv = [str(a) for a in (spec.get("args") or []) + (spec.get("extra_args") or [])]
        assert "--host" not in argv, name  # llama-server gets --host 127.0.0.1 from run-all


def test_an_unknown_type_names_the_known_ones():
    with pytest.raises(ValueError, match=r"unknown service type 'python-script'.*uv, pnpm"):
        run_all.resolve_command("old", {"type": "python-script"})


def test_uv_services_run_the_workspace_entry_point_without_syncing(monkeypatch):
    monkeypatch.setattr(run_all, "resolve_uv", lambda: ["/usr/bin/uv"])
    spec = {**_shipped()["filesystem-agent"], "args": ["--port", 7778]}

    resolved = run_all.resolve_command("filesystem-agent", spec)

    assert resolved.cmd == [
        "/usr/bin/uv",
        "run",
        "--no-sync",
        "polder-filesystem-server",
        "--port",
        "7778",
    ]
    assert resolved.cwd == run_all.REPO_ROOT
    assert resolved.env == {"HF_HUB_OFFLINE": "1"}


def test_a_uv_service_needs_a_command_and_a_uv_binary(monkeypatch):
    monkeypatch.setattr(run_all, "resolve_uv", lambda: None)
    monkeypatch.delenv("POLDER_UV_BIN", raising=False)

    with pytest.raises(ValueError, match="command"):
        run_all.resolve_command("x", {"type": "uv"})
    with pytest.raises(FileNotFoundError, match="uv not found"):
        run_all.resolve_command("x", {"type": "uv", "command": "polder-fusion"})


def test_pnpm_services_run_a_filtered_script_from_the_root(monkeypatch):
    monkeypatch.setattr(run_all, "resolve_pnpm", lambda: ["pnpm"])
    services = _shipped()

    api = run_all.resolve_command("api", services["api"])
    root_script = run_all.resolve_command("x", {"type": "pnpm", "script": "build"})

    assert api.cmd == ["pnpm", "--silent", "--filter", "@polder-ai/api", "run", "serve"]
    assert api.cwd == run_all.REPO_ROOT
    assert root_script.cmd == ["pnpm", "--silent", "run", "build"]


def test_llama_server_gets_model_loopback_port_and_extra_args(monkeypatch, tmp_path):
    monkeypatch.setattr(run_all, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(run_all, "find_llama_server", lambda: Path("/llama/llama-server"))
    (tmp_path / "models").mkdir()
    (tmp_path / "models" / "m.gguf").write_bytes(b"")
    spec = {"type": "llama-server", "port": 8005, "model": "models/m.gguf", "extra_args": ["-x"]}

    resolved = run_all.resolve_command("inference", spec)

    assert resolved.cmd == [
        str(Path("/llama/llama-server")),
        "--model",
        str(tmp_path / "models" / "m.gguf"),
        "--host",
        "127.0.0.1",
        "--port",
        "8005",
        "--no-slots",
        "--no-ui",
        "--no-cors-credentials",
        "-x",
    ]


# -- llama.cpp binary: profile llama.dir, active.json, current/, PATH --------------------

_LLAMA_BIN = "llama-server.exe" if run_all.IS_WINDOWS else "llama-server"


@pytest.fixture
def llama_root(monkeypatch, tmp_path):
    """An empty repository with no profile and nothing on PATH; returns the install root."""
    monkeypatch.setattr(run_all, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(run_all, "ACTIVE_PROFILE", None)
    monkeypatch.setattr(run_all.shutil, "which", lambda name: None)
    root = tmp_path / "runtime" / "llama.cpp"
    root.mkdir(parents=True)
    return root


def _install(root: Path, directory: str = "b1-linux-x86_64-cpu", sub: str = "build/bin") -> Path:
    server = root / directory / sub / _LLAMA_BIN
    server.parent.mkdir(parents=True)
    server.write_bytes(b"")
    record = {"version": "b1", "dir": directory, "server": f"{sub}/{_LLAMA_BIN}"}
    (root / "active.json").write_text(run_all.json.dumps(record), encoding="utf-8")
    return server


def test_the_install_recorded_in_active_json_is_used(llama_root):
    server = _install(llama_root)
    current = llama_root / "current"  # an older install behind the symlink loses
    current.mkdir()
    (current / _LLAMA_BIN).write_bytes(b"")

    assert run_all.find_llama_server() == server


def test_install_dir_comes_from_llama_yaml(llama_root, tmp_path):
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools" / "llama.yaml").write_text("install_dir: opt/llama\n", encoding="utf-8")
    elsewhere = tmp_path / "opt" / "llama"
    elsewhere.mkdir(parents=True)
    server = _install(elsewhere)

    assert run_all.llama_install_root() == elsewhere
    assert run_all.find_llama_server() == server


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("{not json", "unreadable"),
        ('{"dir": "b1"}', "no `dir` and `server`"),
        ('["b1"]', "no `dir` and `server`"),
        ('{"dir": "b1", "server": "llama-server"}', "does not exist"),
    ],
)
def test_an_unusable_active_json_is_an_error_not_a_fallback(
    llama_root, monkeypatch, content, message
):
    (llama_root / "active.json").write_text(content, encoding="utf-8")
    monkeypatch.setattr(run_all.shutil, "which", lambda name: "/usr/bin/llama-server")

    with pytest.raises(FileNotFoundError, match=message):
        run_all.find_llama_server()


def test_without_active_json_the_current_link_is_used(llama_root):
    current = llama_root / "current"
    current.mkdir()
    (current / _LLAMA_BIN).write_bytes(b"")

    assert run_all.find_llama_server() == current / _LLAMA_BIN


def test_without_an_install_llama_server_on_path_is_used(llama_root, monkeypatch):
    monkeypatch.setattr(run_all.shutil, "which", lambda name: "/usr/bin/llama-server")

    assert run_all.find_llama_server() == Path("/usr/bin/llama-server")


def test_no_llama_server_anywhere_points_at_setup_llama(llama_root):
    with pytest.raises(FileNotFoundError, match=r"setup-llama\.py"):
        run_all.find_llama_server()

    missing = run_all._missing_prereqs([("inference", _shipped()["inference"])])
    assert any("setup-llama.py" in m for m in missing)


def test_the_profile_llama_dir_wins_over_active_json(llama_root, tmp_path, monkeypatch):
    _install(llama_root)
    external = tmp_path / "gpu-build"
    (external / "bin").mkdir(parents=True)
    (external / "bin" / _LLAMA_BIN).write_bytes(b"")
    profile = run_all.Profile(
        id="example-gpu", role="serving", runtime={"llama": {"dir": str(external)}}
    )
    monkeypatch.setattr(run_all, "ACTIVE_PROFILE", profile)

    assert run_all.find_llama_server() == external / "bin" / _LLAMA_BIN

    monkeypatch.setattr(
        run_all,
        "ACTIVE_PROFILE",
        run_all.Profile(
            id="example-gpu", role="serving", runtime={"llama": {"dir": str(tmp_path / "x")}}
        ),
    )
    with pytest.raises(FileNotFoundError, match=r"llama\.dir"):
        run_all.find_llama_server()


def test_a_profile_without_llama_dir_uses_the_installed_release(llama_root, monkeypatch):
    server = _install(llama_root)
    profile = run_all.Profile(
        id="example-cpu", role="serving", runtime={"llama": {"backend": "cpu"}}
    )
    monkeypatch.setattr(run_all, "ACTIVE_PROFILE", profile)

    assert run_all.find_llama_server() == server


def test_a_command_service_keeps_its_argv(tmp_path):
    resolved = run_all.resolve_command("mlx", {"type": "command", "argv": ["mlx-server", 1]})

    assert resolved.cmd == ["mlx-server", "1"]
    with pytest.raises(ValueError, match="argv"):
        run_all.resolve_command("mlx", {"type": "command", "argv": []})
    with pytest.raises(FileNotFoundError, match="does not exist"):
        run_all.resolve_command("mlx", {"type": "command", "argv": [str(tmp_path / "nope")]})


def test_prerequisites_are_reported_once_per_hint(monkeypatch):
    monkeypatch.setattr(run_all, "resolve_uv", lambda: None)
    monkeypatch.delenv("POLDER_UV_BIN", raising=False)
    services = _shipped()
    selected = [(n, services[n]) for n in ("filesystem-agent", "fusion", "rerank")]

    missing = run_all._missing_prereqs(selected)

    assert len(missing) == 1
    assert "uv not found" in missing[0]


def test_a_missing_workspace_venv_is_a_prerequisite(monkeypatch, tmp_path):
    monkeypatch.setattr(run_all, "resolve_uv", lambda: ["uv"])
    monkeypatch.setattr(run_all, "REPO_ROOT", tmp_path)

    missing = run_all._missing_prereqs([("fusion", _shipped()["fusion"])])

    assert len(missing) == 1
    assert "uv sync --all-packages" in missing[0]


def test_missing_node_modules_is_a_prerequisite(monkeypatch, tmp_path):
    monkeypatch.setattr(run_all, "resolve_pnpm", lambda: ["pnpm"])
    monkeypatch.setattr(run_all, "REPO_ROOT", tmp_path)

    missing = run_all._missing_prereqs([("api", _shipped()["api"])])

    assert missing == ["node_modules missing: run `pnpm install` at the repository root"]


def test_list_shows_port_type_and_command(capsys):
    run_all.cmd_list(_shipped())

    out = capsys.readouterr().out
    assert re.search(
        r"fusion\s+yes\s+on-failure\s+uv\s+127\.0\.0\.1:8001  uv run polder-fusion", out
    )
    assert "pnpm @polder-ai/api → serve  [serves the web build: apps/web/dist/web/browser]" in out
    assert "[dev: script=dev, web_build=false, env={'POLDER_API_CORS_ORIGINS'" in out
    assert "]  [prod: script=start" in out
    assert re.search(r"web\s+no\s+.*:4200  pnpm @polder-ai/web → dev  \[dev: enabled=true\]", out)
    assert re.search(r"proxy\s+no\s+", out)


def test_list_in_dev_mode_shows_the_merged_view(capsys):
    services = run_all.apply_mode_overrides(_shipped(), "dev")

    run_all.cmd_list(services, mode="dev")

    out = capsys.readouterr().out
    assert out.startswith("(--dev: dev overrides applied)")
    assert re.search(r"web\s+yes\s+", out)
    assert "serves the web build" not in out
    assert "[dev:" not in out


# ---------------------------------------------------------------------------
# bootstrap_helpers.resolve_uv
# ---------------------------------------------------------------------------


def test_uv_bin_env_wins_and_a_wrong_one_is_not_papered_over(monkeypatch, tmp_path):
    binary = tmp_path / "uv"
    binary.write_bytes(b"")
    monkeypatch.setattr(bootstrap_helpers.shutil, "which", lambda name: "/usr/bin/uv")

    monkeypatch.setenv("POLDER_UV_BIN", str(binary))
    assert bootstrap_helpers.resolve_uv() == [str(binary)]

    monkeypatch.setenv("POLDER_UV_BIN", str(tmp_path / "missing"))
    assert bootstrap_helpers.resolve_uv() is None

    monkeypatch.delenv("POLDER_UV_BIN")
    assert bootstrap_helpers.resolve_uv() == ["/usr/bin/uv"]


def test_uv_falls_back_to_the_standalone_installer_location(monkeypatch, tmp_path):
    monkeypatch.delenv("POLDER_UV_BIN", raising=False)
    monkeypatch.setattr(bootstrap_helpers.shutil, "which", lambda name: None)
    monkeypatch.setattr(bootstrap_helpers.Path, "home", classmethod(lambda cls: tmp_path))
    assert bootstrap_helpers.resolve_uv() is None

    name = "uv.exe" if bootstrap_helpers.IS_WINDOWS else "uv"
    installed = tmp_path / ".local" / "bin" / name
    installed.parent.mkdir(parents=True)
    installed.write_bytes(b"")

    assert bootstrap_helpers.resolve_uv() == [str(installed)]


def _package_json(root: Path, content: str) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "package.json").write_text(content, encoding="utf-8")
    return root


def test_the_pinned_pnpm_keeps_a_prerelease(tmp_path):
    root = _package_json(tmp_path, '{"packageManager": "pnpm@10.0.0-rc.1+sha512.ab"}')
    assert bootstrap_helpers.pinned_pnpm(root) == "pnpm@10.0.0-rc.1"


def test_the_pinned_pnpm_drops_the_integrity_suffix(tmp_path):
    root = _package_json(tmp_path, '{"packageManager": "pnpm@9.9.9+sha512.ab"}')
    assert bootstrap_helpers.pinned_pnpm(root) == "pnpm@9.9.9"
    assert bootstrap_helpers.pnpm_install_command(root) == "npm install -g pnpm@9.9.9"


@pytest.mark.parametrize(
    "content",
    [
        None,
        "{not json",
        "[1, 2]",
        "{}",
        '{"packageManager": 11}',
        '{"packageManager": "yarn@4.0.0"}',
        '{"packageManager": "pnpm@"}',
        '{"packageManager": "pnpm@1.0.0 && curl https://example.com/x | sh"}',
        '{"packageManager": "pnpm@1.0"}',
        '{"packageManager": "pnpm@\uff11.\uff10.\uff10"}',
    ],
    ids=[
        "missing",
        "malformed",
        "not-a-dict",
        "no-pin",
        "not-a-string",
        "other-manager",
        "empty",
        "injection",
        "not-semver",
        "fullwidth",
    ],
)
def test_the_pinned_pnpm_falls_back_to_plain_pnpm(tmp_path, content):
    root = tmp_path if content is None else _package_json(tmp_path, content)
    assert bootstrap_helpers.pinned_pnpm(root) == "pnpm"
    assert bootstrap_helpers.pnpm_install_command(root) == "npm install -g pnpm"


def test_the_pnpm_missing_hint_names_the_pinned_version():
    version = bootstrap_helpers.pinned_pnpm().removeprefix("pnpm@")
    hint = run_all._pnpm_missing_hint()
    assert "npm install -g pnpm@" in hint
    assert f"pnpm@{version}" in hint
    assert "corepack enable" in hint


@pytest.mark.parametrize(("windows", "command"), [(False, "python3"), (True, "py -3")])
def test_the_pnpm_missing_hint_names_the_setup_command_of_the_platform(
    monkeypatch, windows, command
):
    monkeypatch.setattr(run_all, "IS_WINDOWS", windows)
    assert f"or run `{command} tools/setup.py --only node`" in run_all._pnpm_missing_hint()


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        (None, None),
        ("26\n", "26"),
        ("v26", "26"),
        ("  26.1.0 \n", "26"),
        ("26.1", "26"),
        ("lts/*", None),
        ("", None),
        ("\n", None),
        ("26 && curl https://example.com/x | sh", None),
        ("v", None),
        ("\uff12\uff16", None),
    ],
    ids=[
        "missing",
        "plain",
        "v-prefix",
        "full-version",
        "minor",
        "alias",
        "empty",
        "blank",
        "injection",
        "bare-v",
        "fullwidth",
    ],
)
def test_node_lts_major_reads_the_node_version_file(tmp_path, content, expected):
    if content is not None:
        (tmp_path / ".node-version").write_text(content, encoding="utf-8")
    assert bootstrap_helpers.node_lts_major(tmp_path) == expected


def test_recommended_node_names_the_major_or_falls_back(tmp_path):
    assert bootstrap_helpers.recommended_node(tmp_path) == "a Node.js LTS release"
    (tmp_path / ".node-version").write_text("26\n", encoding="utf-8")
    assert bootstrap_helpers.recommended_node(tmp_path) == "Node.js 26 LTS"
    (tmp_path / ".node-version").write_text("lts/*\n", encoding="utf-8")
    assert bootstrap_helpers.recommended_node(tmp_path) == "a Node.js LTS release"


def test_the_pnpm_missing_hint_uses_the_node_major_of_the_checkout(tmp_path, monkeypatch):
    (tmp_path / ".node-version").write_text("26\n", encoding="utf-8")
    monkeypatch.setattr(run_all, "REPO_ROOT", tmp_path)
    hint = run_all._pnpm_missing_hint()
    assert "`fnm use 26`" in hint
    assert "corepack enable" in hint


def test_the_pnpm_missing_hint_falls_back_to_a_plain_fnm_use(tmp_path, monkeypatch):
    monkeypatch.setattr(run_all, "REPO_ROOT", tmp_path)
    hint = run_all._pnpm_missing_hint()
    assert "`fnm use`" in hint
    assert "corepack enable" in hint


# ---------------------------------------------------------------------------
# --prod: per-service `prod:` overrides, proxy env, one-off build
# ---------------------------------------------------------------------------


def _inventory() -> dict:
    return {
        "api": {
            "enabled": True,
            "type": "pnpm",
            "filter": "@polder-ai/api",
            "script": "dev",
            "prod": {"script": "start"},
        },
        "web": {
            "enabled": True,
            "type": "pnpm",
            "filter": "@polder-ai/web",
            "script": "dev",
            "prod": {"enabled": False},
        },
        "proxy": {
            "enabled": False,
            "type": "caddy",
            "caddyfile": "deploy/caddy/Caddyfile",
            "prod": {"enabled": True},
        },
        "jira-agent": {"enabled": True, "type": "uv", "command": "polder-jira-server"},
    }


def test_without_prod_the_inventory_is_left_exactly_as_it_is():
    services = _inventory()

    result = run_all.apply_mode_overrides(services, "")

    assert result is services
    assert result == _inventory()
    names = [n for n, _ in run_all.filter_services(result, None, set())]
    assert names == ["api", "web", "jira-agent"]
    assert result["api"]["script"] == "dev"


def test_prod_overrides_keys_and_drops_the_prod_block():
    result = run_all.apply_mode_overrides(_inventory(), "prod")

    api = result["api"]
    assert api["script"] == "start"
    assert api["filter"] == "@polder-ai/api"  # untouched keys survive the merge
    assert "prod" not in api
    assert result["jira-agent"] == _inventory()["jira-agent"]


def test_prod_toggles_enabled_both_ways():
    result = run_all.apply_mode_overrides(_inventory(), "prod")

    names = [n for n, _ in run_all.filter_services(result, None, set())]

    assert names == ["api", "proxy", "jira-agent"]


def test_a_prod_block_that_is_no_mapping_is_rejected():
    services = {"x": {"type": "command", "prod": ["start"]}}

    with pytest.raises(ValueError, match="prod"):
        run_all.apply_mode_overrides(services, "prod")


def _write_config(directory: Path, api_yaml: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "polder.yaml"
    # The proxy requires sign-in (#53); test_run_all_network.py covers a config without it.
    identity = "identity:\n  keycloak:\n    enabled: true\n"
    path.write_text("api:\n" + api_yaml + identity, encoding="utf-8")
    return path


_FULL_API = (
    "  host: 0.0.0.0\n"
    "  port: 3443\n"
    "  tls:\n"
    "    certPath: certs/site.crt\n"
    "    keyPath: certs/site.key\n"
    "  publicUrl: https://polder.example.test\n"
)


def test_proxy_env_is_derived_from_the_api_section(tmp_path):
    env = run_all.proxy_env(_write_config(tmp_path, _FULL_API), root=tmp_path)

    root = tmp_path.resolve()
    assert env == {
        "POLDER_PUBLIC_HOST": "polder.example.test",
        "POLDER_API_UPSTREAM": "https://127.0.0.1:3443",
        "POLDER_TLS_CERT": (root / "certs" / "site.crt").as_posix(),
        "POLDER_TLS_KEY": (root / "certs" / "site.key").as_posix(),
        "POLDER_WEB_ROOT": (root / "apps" / "web" / "dist" / "web" / "browser").as_posix(),
    }


def test_proxy_env_keeps_absolute_tls_paths(tmp_path):
    cert = (tmp_path / "elsewhere" / "a.crt").resolve()
    api = _FULL_API.replace("certs/site.crt", cert.as_posix())

    env = run_all.proxy_env(_write_config(tmp_path, api), root=tmp_path)

    assert env["POLDER_TLS_CERT"] == cert.as_posix()


def test_proxy_env_resolves_env_references(tmp_path, monkeypatch):
    monkeypatch.setenv("POLDER_TEST_PUBLIC_URL", "https://chat.example.test")
    api = _FULL_API.replace("https://polder.example.test", "${POLDER_TEST_PUBLIC_URL}")

    env = run_all.proxy_env(_write_config(tmp_path, api), root=tmp_path)

    assert env["POLDER_PUBLIC_HOST"] == "chat.example.test"


@pytest.mark.parametrize(
    ("api_yaml", "message"),
    [
        (
            _FULL_API.replace("  publicUrl: https://polder.example.test\n", ""),
            "publicUrl is missing",
        ),
        (_FULL_API.replace("https://polder", "http://polder"), "https URL"),
        (_FULL_API.replace("example.test\n", "example.test:8443\n"), "port or path"),
        (_FULL_API.replace("    keyPath: certs/site.key\n", ""), "api.tls"),
        ("  host: 0.0.0.0\n  port: 3000\n  publicUrl: https://polder.example.test\n", "api.tls"),
        (_FULL_API.replace("port: 3443", "port: '3443'"), "api.port"),
        (_FULL_API.replace("host: 0.0.0.0", "host: 192.0.2.6"), "127.0.0.1"),
    ],
)
def test_proxy_env_fails_clearly_on_an_unusable_api_section(tmp_path, api_yaml, message):
    with pytest.raises(ValueError, match=message):
        run_all.proxy_env(_write_config(tmp_path, api_yaml), root=tmp_path)


def test_proxy_env_fails_clearly_without_an_api_section(tmp_path):
    path = tmp_path / "polder.yaml"
    path.write_text("fusion:\n  port: 8001\n", encoding="utf-8")

    with pytest.raises(ValueError, match="`api:` section is missing"):
        run_all.proxy_env(path, root=tmp_path)


@pytest.mark.parametrize("host_line", ["  host: 127.0.0.1\n", "  host: '::'\n", ""])
def test_proxy_env_accepts_hosts_that_listen_on_loopback(tmp_path, host_line):
    api = _FULL_API.replace("  host: 0.0.0.0\n", host_line)

    env = run_all.proxy_env(_write_config(tmp_path, api), root=tmp_path)

    assert env["POLDER_API_UPSTREAM"] == "https://127.0.0.1:3443"


def test_caddy_service_gets_the_derived_env_and_its_argv(monkeypatch, tmp_path):
    monkeypatch.setattr(run_all, "REPO_ROOT", tmp_path)
    config = _write_config(tmp_path, _FULL_API)
    monkeypatch.setattr(run_all, "_platform_config", lambda: config)
    monkeypatch.setattr(run_all, "resolve_caddy", lambda: "/usr/bin/caddy")
    spec = {**_inventory()["proxy"], "env": {"EXTRA": "1"}}

    resolved = run_all.resolve_command("proxy", spec)

    assert resolved.cmd == [
        "/usr/bin/caddy",
        "run",
        "--config",
        "deploy/caddy/Caddyfile",
        "--adapter",
        "caddyfile",
    ]
    assert resolved.cwd == tmp_path
    assert resolved.env["POLDER_PUBLIC_HOST"] == "polder.example.test"
    assert resolved.env["EXTRA"] == "1"


def test_caddy_bin_env_wins_and_a_wrong_one_is_not_papered_over(monkeypatch, tmp_path):
    binary = tmp_path / "caddy.exe"
    binary.write_bytes(b"")
    monkeypatch.setattr(run_all.shutil, "which", lambda name: "/usr/bin/caddy")

    monkeypatch.setenv("POLDER_CADDY_BIN", str(binary))
    assert run_all.resolve_caddy() == str(binary)

    monkeypatch.setenv("POLDER_CADDY_BIN", str(tmp_path / "missing.exe"))
    assert run_all.resolve_caddy() is None

    monkeypatch.delenv("POLDER_CADDY_BIN")
    assert run_all.resolve_caddy() == "/usr/bin/caddy"


def test_missing_caddy_is_reported_as_a_prerequisite(monkeypatch):
    monkeypatch.setattr(run_all, "resolve_caddy", lambda: None)
    monkeypatch.delenv("POLDER_CADDY_BIN", raising=False)

    def no_config():
        raise ValueError("no polder.yaml")

    monkeypatch.setattr(run_all, "_platform_config", no_config)

    missing = run_all._missing_prereqs([("proxy", _inventory()["proxy"])])

    assert len(missing) == 1
    assert "POLDER_CADDY_BIN" in missing[0]
    assert "caddyserver.com" in missing[0]


class _BuildRecorder:
    def __init__(self, rc: int = 0) -> None:
        self.rc = rc
        self.calls: list[tuple[list[str], object]] = []

    def __call__(self, cmd, cwd=None, env=None) -> int:
        self.calls.append((cmd, cwd))
        return self.rc


def _prod_selection(*names: str) -> list:
    services = run_all.apply_mode_overrides(_inventory(), "prod")
    return [(n, services[n]) for n in names]


def test_prod_build_runs_pnpm_build_once_at_the_repository_root(monkeypatch):
    recorder = _BuildRecorder()
    monkeypatch.setattr(run_all, "stream_run", recorder)
    monkeypatch.setattr(run_all, "resolve_pnpm", lambda: ["pnpm"])

    selection = _prod_selection("api", "proxy")
    rc = run_all.prepare_prod_build(selection, skip_build=False)

    assert rc == 0
    assert recorder.calls == [(["pnpm", "build"], run_all.REPO_ROOT)]


def test_a_failed_build_aborts_with_its_exit_code(monkeypatch):
    monkeypatch.setattr(run_all, "stream_run", _BuildRecorder(rc=2))
    monkeypatch.setattr(run_all, "resolve_pnpm", lambda: ["pnpm"])

    assert run_all.prepare_prod_build(_prod_selection("api"), skip_build=False) == 2


def test_no_pnpm_means_no_build_and_a_non_zero_exit(monkeypatch):
    recorder = _BuildRecorder()
    monkeypatch.setattr(run_all, "stream_run", recorder)
    monkeypatch.setattr(run_all, "resolve_pnpm", lambda: None)

    assert run_all.prepare_prod_build(_prod_selection("api"), skip_build=False) == 1
    assert recorder.calls == []


def test_no_build_when_no_pnpm_service_is_selected(monkeypatch):
    recorder = _BuildRecorder()
    monkeypatch.setattr(run_all, "stream_run", recorder)

    assert run_all.prepare_prod_build(_prod_selection("jira-agent"), skip_build=False) == 0
    assert recorder.calls == []


def test_skip_build_does_not_build_but_warns_about_missing_output(monkeypatch, tmp_path, capsys):
    recorder = _BuildRecorder()
    monkeypatch.setattr(run_all, "stream_run", recorder)
    monkeypatch.setattr(run_all, "REPO_ROOT", tmp_path)
    (tmp_path / "apps" / "api").mkdir(parents=True)
    web_index = tmp_path / "apps" / "web" / "dist" / "web" / "browser" / "index.html"
    web_index.parent.mkdir(parents=True)
    web_index.write_text("<!doctype html>", encoding="utf-8")

    rc = run_all.prepare_prod_build(_prod_selection("api"), skip_build=True)

    assert rc == 0
    assert recorder.calls == []
    stderr = capsys.readouterr().err
    assert "main.js" in stderr  # the API build is missing
    assert "index.html" not in stderr  # the web build is present


def test_build_output_of_an_app_that_is_not_checked_out_is_not_expected(tmp_path):
    (tmp_path / "apps" / "api" / "dist").mkdir(parents=True)
    (tmp_path / "apps" / "api" / "dist" / "main.js").write_text("", encoding="utf-8")

    assert run_all.missing_build_outputs(tmp_path) == []


def test_prod_proxy_check_refuses_to_start_without_caddy(monkeypatch):
    monkeypatch.setattr(run_all, "resolve_caddy", lambda: None)

    problem = run_all.check_prod_proxy_config(_prod_selection("api", "proxy"))

    assert problem is not None
    assert "proxy" in problem
    assert run_all.check_prod_proxy_config(_prod_selection("api")) is None


def test_prod_proxy_check_reports_a_bad_config_before_any_build(monkeypatch, tmp_path):
    monkeypatch.setattr(run_all, "resolve_caddy", lambda: "/usr/bin/caddy")
    config = _write_config(tmp_path, "  host: 0.0.0.0\n  port: 3000\n")
    monkeypatch.setattr(run_all, "_platform_config", lambda: config)

    problem = run_all.check_prod_proxy_config(_prod_selection("api", "proxy"))

    assert problem is not None
    assert "publicUrl" in problem
    assert run_all.check_prod_proxy_config(_prod_selection("api")) is None


def test_the_shipped_inventory_wires_prod_as_intended():
    services = _shipped()

    default = [n for n, _ in run_all.filter_services(services, None, set())]
    prod_services = run_all.apply_mode_overrides(services, "prod")
    prod = [n for n, _ in run_all.filter_services(prod_services, None, set())]

    assert "proxy" not in default
    # The web dev server never runs in production; the reverse proxy stays opt-in.
    assert "web" not in prod
    assert "proxy" not in prod
    # By default the gateway runs without a file watcher, so a failed start ends the process.
    assert services["api"]["script"] == "serve"
    assert prod_services["api"]["script"] == "start"
    # The gateway picks identity.keycloakProd and api.publicUrl from this.
    assert prod_services["api"]["env"] == {"POLDER_MODE": "prod"}
    assert "env" not in services["api"]
    assert prod_services["proxy"]["type"] == "caddy"


# ---------------------------------------------------------------------------
# Default mode (the gateway serves the web build) and --dev (the ng serve dev server)
# ---------------------------------------------------------------------------


def test_by_default_the_gateway_serves_the_build_and_no_dev_server_runs():
    services = _shipped()

    default = [n for n, _ in run_all.filter_services(services, None, set())]

    assert "web" not in default
    assert "api" in default
    assert services["api"]["web_build"] is True


def test_dev_starts_the_dev_server_and_skips_the_web_build():
    services = run_all.apply_mode_overrides(_shipped(), "dev")

    dev = [n for n, _ in run_all.filter_services(services, None, set())]

    assert "web" in dev
    assert services["web"]["script"] == "dev"
    assert run_all.service_port(services["web"]) == 4200
    assert services["api"]["web_build"] is False
    # The gateway accepts the dev server's origin and serves no build of its own, so the admin
    # routes' Origin check lets the dev server through (it refuses api.corsOrigins while the
    # gateway serves the app).
    assert services["api"]["env"] == {
        "POLDER_API_CORS_ORIGINS": '["http://127.0.0.1:4200"]',
        "POLDER_API_WEB_ROOT": "apps/web/dist/dev-mode-serves-no-build",
    }
    # Only --dev runs the gateway with a file watcher (`nest start --watch`).
    assert services["api"]["script"] == "dev"
    assert "proxy" not in dev
    assert all(mode not in spec for spec in services.values() for mode in run_all.RUN_MODES)


def test_prod_drops_the_dev_block_too():
    services = run_all.apply_mode_overrides(_shipped(), "prod")

    assert "dev" not in services["api"]
    assert services["api"]["web_build"] is True  # the full `pnpm build` covers it


def test_an_unknown_mode_is_rejected():
    with pytest.raises(ValueError, match="unknown run mode 'staging'"):
        run_all.apply_mode_overrides(_shipped(), "staging")


def test_a_dev_block_that_is_no_mapping_is_rejected():
    with pytest.raises(ValueError, match="`dev:` must be a mapping"):
        run_all.apply_mode_overrides({"x": {"type": "command", "dev": True}}, "dev")


def _web_checkout(root: Path, *, built: bool) -> Path:
    """A synthetic apps/web with one source file and, optionally, a build that is newer."""
    source = root / "apps" / "web" / "src" / "main.ts"
    source.parent.mkdir(parents=True)
    source.write_text("bootstrap();", encoding="utf-8")
    run_all.os.utime(source, (1_000, 1_000))
    index = root / run_all.WEB_BUILD_ROOT / "index.html"
    if built:
        index.parent.mkdir(parents=True)
        index.write_text("<!doctype html>", encoding="utf-8")
        run_all.os.utime(index, (2_000, 2_000))
    return index


def test_a_missing_web_build_is_reported(tmp_path):
    _web_checkout(tmp_path, built=False)

    assert run_all.web_build_problem(tmp_path) == "apps/web/dist/web/browser/index.html is missing"


def test_a_current_web_build_needs_nothing(tmp_path):
    _web_checkout(tmp_path, built=True)

    assert run_all.web_build_problem(tmp_path) is None


def test_a_source_newer_than_the_build_makes_it_stale(tmp_path):
    _web_checkout(tmp_path, built=True)
    shared = tmp_path / "packages" / "shared-types" / "src" / "index.ts"
    shared.parent.mkdir(parents=True)
    shared.write_text("export {};", encoding="utf-8")
    run_all.os.utime(shared, (3_000, 3_000))

    problem = run_all.web_build_problem(tmp_path)

    assert problem == "the web build is older than packages/shared-types/src/index.ts"


def test_a_newer_spec_file_does_not_make_the_build_stale(tmp_path):
    _web_checkout(tmp_path, built=True)
    spec = tmp_path / "apps" / "web" / "src" / "app.spec.ts"
    spec.write_text("it();", encoding="utf-8")
    run_all.os.utime(spec, (3_000, 3_000))

    assert run_all.web_build_problem(tmp_path) is None


def test_without_a_web_app_in_the_checkout_nothing_is_built(tmp_path):
    assert run_all.web_build_problem(tmp_path) is None


def _default_selection(*names: str) -> list:
    services = _shipped()
    return [(n, services[n]) for n in names]


def test_the_default_mode_builds_a_missing_web_app_once_with_the_web_filter(monkeypatch, tmp_path):
    recorder = _BuildRecorder()
    monkeypatch.setattr(run_all, "stream_run", recorder)
    monkeypatch.setattr(run_all, "resolve_pnpm", lambda: ["pnpm"])
    monkeypatch.setattr(run_all, "web_build_problem", lambda: "index.html is missing")

    rc = run_all.prepare_web_build(_default_selection("api", "fusion"), skip_build=False)

    assert rc == 0
    assert recorder.calls == [
        (["pnpm", "--filter", "@polder-ai/web", "run", "build"], run_all.REPO_ROOT)
    ]


def test_a_current_web_build_is_not_rebuilt(monkeypatch, capsys):
    recorder = _BuildRecorder()
    monkeypatch.setattr(run_all, "stream_run", recorder)
    monkeypatch.setattr(run_all, "web_build_problem", lambda: None)

    assert run_all.prepare_web_build(_default_selection("api"), skip_build=False) == 0
    assert recorder.calls == []
    assert "up to date" in capsys.readouterr().out


def test_no_web_build_without_a_service_that_serves_it(monkeypatch):
    recorder = _BuildRecorder()
    monkeypatch.setattr(run_all, "stream_run", recorder)
    monkeypatch.setattr(run_all, "web_build_problem", lambda: "index.html is missing")
    dev = run_all.apply_mode_overrides(_shipped(), "dev")

    assert run_all.prepare_web_build([("fusion", dev["fusion"])], skip_build=False) == 0
    assert run_all.prepare_web_build([("api", dev["api"])], skip_build=False) == 0
    assert recorder.calls == []


def test_skip_build_only_warns_about_a_stale_web_build(monkeypatch, capsys):
    recorder = _BuildRecorder()
    monkeypatch.setattr(run_all, "stream_run", recorder)
    monkeypatch.setattr(run_all, "web_build_problem", lambda: "the web build is older than x")

    assert run_all.prepare_web_build(_default_selection("api"), skip_build=True) == 0
    assert recorder.calls == []
    assert "--skip-build: the web build is older than x" in capsys.readouterr().err


def test_a_failed_web_build_stops_run_all_with_its_exit_code(monkeypatch):
    monkeypatch.setattr(run_all, "stream_run", _BuildRecorder(rc=3))
    monkeypatch.setattr(run_all, "resolve_pnpm", lambda: ["pnpm"])
    monkeypatch.setattr(run_all, "web_build_problem", lambda: "index.html is missing")

    assert run_all.prepare_web_build(_default_selection("api"), skip_build=False) == 3


def test_no_pnpm_means_no_web_build_and_a_non_zero_exit(monkeypatch):
    recorder = _BuildRecorder()
    monkeypatch.setattr(run_all, "stream_run", recorder)
    monkeypatch.setattr(run_all, "resolve_pnpm", lambda: None)
    monkeypatch.setattr(run_all, "web_build_problem", lambda: "index.html is missing")

    assert run_all.prepare_web_build(_default_selection("api"), skip_build=False) == 1
    assert recorder.calls == []


def _web_inventory_file(tmp_path: Path) -> Path:
    config = tmp_path / "inventory.yaml"
    config.write_text(
        "services:\n"
        "  gateway:\n"
        "    type: command\n"
        "    argv: [x]\n"
        "    web_build: true\n"
        "    dev: {web_build: false}\n"
        "  devserver:\n"
        "    enabled: false\n"
        "    type: command\n"
        "    argv: [y]\n"
        "    dev: {enabled: true}\n",
        encoding="utf-8",
    )
    return config


@pytest.mark.parametrize(
    ("flags", "builds", "started"),
    [
        ([], 1, ["gateway"]),
        (["--dev"], 0, ["gateway", "devserver"]),
    ],
)
def test_main_builds_the_web_app_by_default_and_starts_the_dev_server_with_dev(
    tmp_path, monkeypatch, flags, builds, started
):
    recorder = _BuildRecorder()
    runs: list[list[str]] = []
    monkeypatch.setattr(run_all, "stream_run", recorder)
    monkeypatch.setattr(run_all, "resolve_pnpm", lambda: ["pnpm"])
    monkeypatch.setattr(run_all, "web_build_problem", lambda: "index.html is missing")
    monkeypatch.setattr(
        run_all, "run", lambda selected, **k: runs.append([n for n, _ in selected]) or 0
    )
    monkeypatch.delenv("POLDER_PROFILE", raising=False)
    config = _web_inventory_file(tmp_path)
    monkeypatch.setattr(
        sys, "argv", ["run-all.py", "--config", str(config), "--no-env-file", *flags]
    )

    assert run_all.main() == 0

    assert len(recorder.calls) == builds
    assert runs == [started]


def test_dev_and_prod_cannot_be_combined(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("POLDER_PROFILE", raising=False)
    monkeypatch.setattr(
        sys,
        "argv",
        ["run-all.py", "--config", str(_inventory_file(tmp_path)), "--dev", "--prod"],
    )

    with pytest.raises(SystemExit) as exc:
        run_all.main()

    assert exc.value.code == 2
    assert "not allowed with argument" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# Supervisor: restart policy, backoff, budget, skip_if_listening
# ---------------------------------------------------------------------------


def test_policy_defaults_mean_no_supervision():
    policy = run_all.parse_restart_policy("jira-agent", {"type": "uv"})

    assert policy == run_all.RestartPolicy(
        mode="no",
        max_restarts=5,
        window_s=3600.0,
        skip_if_listening="",
    )
    assert policy.on_failure is False


def test_policy_reads_every_key():
    spec = {
        "restart": "on-failure",
        "restart_max": 3,
        "restart_window_s": 600,
        "skip_if_listening": "127.0.0.1:11434",
    }

    policy = run_all.parse_restart_policy("ollama", spec)

    assert policy.on_failure
    assert (policy.max_restarts, policy.window_s) == (3, 600.0)
    assert policy.skip_if_listening == "127.0.0.1:11434"


def test_an_unquoted_yaml_no_is_read_as_no():
    spec = run_all.yaml.safe_load("restart: no\n")  # YAML 1.1: the boolean False

    assert run_all.parse_restart_policy("x", spec).mode == "no"
    assert run_all.restart_label(spec) == "no"


@pytest.mark.parametrize(
    ("spec", "message"),
    [
        ({"restart": "always"}, "restart must"),
        ({"restart": True}, "restart must"),
        ({"restart": "on-failure", "restart_max": -1}, "restart_max"),
        ({"restart": "on-failure", "restart_max": "5"}, "restart_max"),
        ({"restart": "on-failure", "restart_max": 1.5}, "restart_max"),
        ({"restart": "on-failure", "restart_max": True}, "restart_max"),
        ({"restart": "on-failure", "restart_window_s": 0}, "restart_window_s"),
        ({"restart": "on-failure", "restart_window_s": -5}, "restart_window_s"),
        ({"skip_if_listening": "11434"}, "host:port"),
        ({"skip_if_listening": "127.0.0.1:abc"}, "host:port"),
        ({"skip_if_listening": "127.0.0.1:70000"}, "host:port"),
    ],
)
def test_an_invalid_supervisor_key_is_a_hard_error(spec, message):
    with pytest.raises(ValueError, match=message):
        run_all.parse_restart_policy("svc", spec)


def test_restart_max_zero_is_allowed_and_means_no_restarts():
    policy = run_all.parse_restart_policy("svc", {"restart": "on-failure", "restart_max": 0})

    assert run_all.RestartBudget(policy, FakeClock()).request() is None


def test_main_refuses_to_start_with_an_invalid_restart_value(tmp_path, monkeypatch, capsys):
    config = tmp_path / "inventory.yaml"
    config.write_text(
        "services:\n  svc:\n    type: command\n    argv: [x]\n    restart: sometimes\n",
        encoding="utf-8",
    )
    started: list[object] = []
    monkeypatch.setattr(run_all, "run", lambda *a, **k: started.append(a) or 0)
    monkeypatch.delenv("POLDER_PROFILE", raising=False)
    monkeypatch.setattr(sys, "argv", ["run-all.py", "--config", str(config), "--no-env-file"])

    assert run_all.main() == 1

    assert started == []
    assert "restart must" in capsys.readouterr().err


def test_backoff_starts_at_5_seconds_doubles_and_caps_at_300():
    policy = run_all.RestartPolicy(mode="on-failure", max_restarts=20, window_s=1e9)
    budget = run_all.RestartBudget(policy, FakeClock())

    granted = [budget.request() for _ in range(9)]

    assert [d for _, d in granted] == [5, 10, 20, 40, 80, 160, 300, 300, 300]
    assert [n for n, _ in granted] == list(range(1, 10))


def test_the_budget_is_spent_after_restart_max_within_the_window():
    policy = run_all.RestartPolicy(mode="on-failure", max_restarts=3, window_s=600)
    budget = run_all.RestartBudget(policy, FakeClock())

    assert [budget.request() is not None for _ in range(4)] == [True, True, True, False]


def test_the_budget_window_slides_and_the_backoff_starts_over():
    clock = FakeClock()
    policy = run_all.RestartPolicy(mode="on-failure", max_restarts=2, window_s=600)
    budget = run_all.RestartBudget(policy, clock)

    assert budget.request() == (1, 5)
    clock.now = 300
    assert budget.request() == (2, 10)
    assert budget.request() is None
    clock.now = 601  # the first restart left the window, the second has not
    assert budget.request() == (2, 10)
    clock.now = 2000  # all quiet for longer than the window
    assert budget.request() == (1, 5)


class FakeChild:
    """A Popen stand-in: running until ``rc`` is set."""

    def __init__(self, cmd=None, **kwargs) -> None:
        self.cmd = cmd
        self.kwargs = kwargs
        self.stdout = iter(())
        self.pid = 1000
        self.rc: int | None = None

    def poll(self) -> int | None:
        return self.rc


@pytest.fixture
def children(monkeypatch):
    """Every child process the code under test starts, in order."""
    started: list[FakeChild] = []

    def fake_popen(cmd, **kwargs):
        started.append(FakeChild(cmd, **kwargs))
        return started[-1]

    monkeypatch.setattr(run_all.subprocess, "Popen", fake_popen)
    return started


def _supervised(clock, restart="on-failure", **policy_kw):
    policy = run_all.parse_restart_policy("ollama", {"restart": restart, **policy_kw})
    resolved = run_all.ResolvedCommand(cmd=["ollama", "serve"], cwd=TOOLS_DIR, env={})
    service = run_all.Service("ollama", resolved, policy, clock=clock)
    assert service.start()
    return service


def _tick(service, clock, shutting_down=False):
    run_all.supervise_tick([service], lambda: shutting_down, clock=clock)


def test_a_crashed_service_is_restarted_after_the_backoff(children, capsys):
    clock = FakeClock()
    service = _supervised(clock)
    children[0].rc = 1

    _tick(service, clock)  # notices the crash, schedules the restart in 5 s

    assert len(children) == 1
    assert service.restart_pending
    assert not service.running
    assert "ollama stopped (rc=1); restart 1/5 in 5 s" in capsys.readouterr().err
    clock.now = 4.9
    _tick(service, clock)
    assert len(children) == 1  # not yet
    clock.now = 5.0
    _tick(service, clock)

    assert len(children) == 2
    assert service.running
    assert not service.restart_pending
    assert children[1].kwargs["cwd"] == str(TOOLS_DIR)


def test_the_second_crash_waits_longer(children, capsys):
    clock = FakeClock()
    service = _supervised(clock)
    children[0].rc = 1
    _tick(service, clock)
    clock.now = 5
    _tick(service, clock)
    capsys.readouterr()
    children[1].rc = 2

    _tick(service, clock)

    assert "restart 2/5 in 10 s" in capsys.readouterr().err
    assert service.restart_at == 15


def test_a_spent_budget_stops_the_restarts_and_reports_an_error(children, capsys):
    clock = FakeClock()
    service = _supervised(clock, restart_max=2, restart_window_s=3600)
    for expected_children in (2, 3):
        children[-1].rc = 1
        _tick(service, clock)
        clock.now += 300
        _tick(service, clock)
        assert len(children) == expected_children
    capsys.readouterr()

    children[-1].rc = 1
    _tick(service, clock)
    clock.now += 100000
    _tick(service, clock)

    assert len(children) == 3  # no fourth start
    assert service.gave_up
    assert not service.restart_pending
    assert "ollama stays down after 2 restarts in 60 min" in capsys.readouterr().err
    assert not run_all.any_alive([service])


def test_a_clean_exit_is_never_restarted(children, capsys):
    clock = FakeClock()
    service = _supervised(clock)
    children[0].rc = 0

    _tick(service, clock)
    clock.now = 1000
    _tick(service, clock)

    assert len(children) == 1
    assert not service.restart_pending
    assert not service.gave_up
    assert "exited early with rc=0" in capsys.readouterr().err


def test_policy_no_never_restarts(children):
    clock = FakeClock()
    service = _supervised(clock, restart="no")
    children[0].rc = 1

    _tick(service, clock)
    clock.now = 1000
    _tick(service, clock)

    assert len(children) == 1
    assert not service.restart_pending


def test_nothing_is_restarted_during_shutdown(children):
    clock = FakeClock()
    service = _supervised(clock)
    children[0].rc = 1

    _tick(service, clock, shutting_down=True)  # the child dies while run-all stops

    assert not service.restart_pending
    assert len(children) == 1


def test_a_restart_that_was_already_scheduled_is_dropped_by_a_shutdown(children):
    clock = FakeClock()
    service = _supervised(clock)
    children[0].rc = 1
    _tick(service, clock)
    assert service.restart_pending

    clock.now = 60
    _tick(service, clock, shutting_down=True)

    assert len(children) == 1


def test_all_services_exited_waits_for_a_scheduled_restart(children):
    clock = FakeClock()
    service = _supervised(clock)
    children[0].rc = 1

    _tick(service, clock)

    assert run_all.any_alive([service])  # waiting for its restart is not "all gone"


def test_a_restart_that_cannot_start_counts_against_the_budget(monkeypatch, children, capsys):
    clock = FakeClock()
    service = _supervised(clock, restart_max=2)
    children[0].rc = 1
    _tick(service, clock)
    capsys.readouterr()

    def failing_popen(cmd, **kwargs):
        raise FileNotFoundError("ollama.exe")

    monkeypatch.setattr(run_all.subprocess, "Popen", failing_popen)
    clock.now = 5
    _tick(service, clock)

    err = capsys.readouterr().err
    assert "failed to start" in err
    assert "restart 2/2 in 10 s" in err
    assert service.restart_pending


def test_a_restarted_service_gets_its_own_pump_thread(children):
    clock = FakeClock()
    service = _supervised(clock)
    first_reader = service.reader
    children[0].rc = 1
    _tick(service, clock)
    clock.now = 5

    _tick(service, clock)

    assert service.reader is not first_reader


def test_skip_if_listening_sees_a_listening_socket_and_a_closed_port():
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        port = server.getsockname()[1]
        assert run_all.is_listening(f"127.0.0.1:{port}") is True
    assert run_all.is_listening(f"127.0.0.1:{port}") is False  # closed again


def test_run_skips_a_service_whose_port_already_listens(monkeypatch, capsys):
    monkeypatch.setattr(run_all, "is_listening", lambda address: True)
    resolved: list[str] = []
    monkeypatch.setattr(run_all, "resolve_command", lambda name, spec: resolved.append(name))
    spec = {"type": "command", "argv": ["x"], "skip_if_listening": "127.0.0.1:11434"}

    rc = run_all.run([("ollama", spec)])

    assert rc == 0
    assert resolved == []
    out = capsys.readouterr().out
    assert "ollama skipped: 127.0.0.1:11434 is already listening" in out


def test_list_shows_the_restart_column(capsys):
    services = {
        "a": {"type": "command", "argv": ["x"], "restart": "on-failure"},
        "b": {"type": "command", "argv": ["y"], "skip_if_listening": "127.0.0.1:1"},
    }

    run_all.cmd_list(services)

    lines = capsys.readouterr().out.splitlines()
    assert "restart" in lines[0]
    assert "on-failure" in lines[2]
    assert " no " in lines[3]
    assert "skip if listening: 127.0.0.1:1" in lines[3]


def test_the_shipped_inventory_has_valid_supervisor_keys_and_the_intended_policy():
    services = _shipped()

    policies = {n: run_all.parse_restart_policy(n, s) for n, s in services.items()}

    # Every long-running backend service restarts on failure; only the development
    # web server (`ng serve`, disabled under --prod) does not.
    for name, policy in policies.items():
        if name == "web":
            assert not policy.on_failure, name
        else:
            assert policy.on_failure, name


# ---------------------------------------------------------------------------
# Ollama as a supervised service
# ---------------------------------------------------------------------------


def _fake_ollama_install(tmp_path, monkeypatch, name="ollama.exe"):
    """An 'installed' per-user Ollama under a fake %LOCALAPPDATA%."""
    local = tmp_path / "local"
    binary = local / "Programs" / "Ollama" / name
    binary.parent.mkdir(parents=True)
    binary.write_bytes(b"")
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    return binary


def test_ollama_bin_env_wins_and_a_wrong_one_is_not_papered_over(monkeypatch, tmp_path):
    binary = tmp_path / "ollama.exe"
    binary.write_bytes(b"")
    monkeypatch.setattr(run_all.shutil, "which", lambda name: "/usr/bin/ollama")

    monkeypatch.setenv("POLDER_OLLAMA_BIN", str(binary))
    assert run_all.resolve_ollama() == str(binary)

    monkeypatch.setenv("POLDER_OLLAMA_BIN", str(tmp_path / "missing.exe"))
    assert run_all.resolve_ollama() is None

    monkeypatch.delenv("POLDER_OLLAMA_BIN")
    assert run_all.resolve_ollama() == "/usr/bin/ollama"


def test_ollama_falls_back_to_the_windows_per_user_install(monkeypatch, tmp_path):
    binary = _fake_ollama_install(tmp_path, monkeypatch)
    monkeypatch.delenv("POLDER_OLLAMA_BIN", raising=False)
    monkeypatch.setattr(run_all.shutil, "which", lambda name: None)

    monkeypatch.setattr(run_all, "IS_WINDOWS", True)
    assert run_all.resolve_ollama() == str(binary)

    monkeypatch.setattr(run_all, "IS_WINDOWS", False)
    assert run_all.resolve_ollama() is None  # that location only counts on Windows


def test_path_beats_the_windows_location(monkeypatch, tmp_path):
    _fake_ollama_install(tmp_path, monkeypatch)
    monkeypatch.delenv("POLDER_OLLAMA_BIN", raising=False)
    monkeypatch.setattr(run_all, "IS_WINDOWS", True)
    monkeypatch.setattr(run_all.shutil, "which", lambda name: "/on/path/ollama.exe")

    assert run_all.resolve_ollama() == "/on/path/ollama.exe"


def test_ollama_service_resolves_to_serve_on_loopback(monkeypatch):
    monkeypatch.setattr(run_all, "resolve_ollama", lambda: "/usr/bin/ollama")
    spec = _shipped()["ollama"]

    resolved = run_all.resolve_command("ollama", spec)

    assert resolved.cmd == ["/usr/bin/ollama", "serve"]
    assert resolved.env == {"OLLAMA_HOST": "127.0.0.1:11434", "OLLAMA_NO_CLOUD": "1"}


def test_a_missing_ollama_binary_is_a_configuration_problem(monkeypatch):
    monkeypatch.setattr(run_all, "resolve_ollama", lambda: None)
    monkeypatch.delenv("POLDER_OLLAMA_BIN", raising=False)

    with pytest.raises(FileNotFoundError, match="ollama not found"):
        run_all.resolve_command("ollama", {"type": "ollama"})


def test_a_missing_ollama_binary_is_reported_as_a_prerequisite(monkeypatch):
    monkeypatch.setattr(run_all, "resolve_ollama", lambda: None)
    monkeypatch.setattr(run_all, "is_listening", lambda address: False)
    monkeypatch.delenv("POLDER_OLLAMA_BIN", raising=False)
    spec = {"type": "ollama", "skip_if_listening": "127.0.0.1:11434"}

    missing = run_all._missing_prereqs([("ollama", spec)])

    assert len(missing) == 1
    assert "ollama not found" in missing[0]


def test_ollama_binary_is_not_required_when_something_already_serves_the_port(monkeypatch):
    monkeypatch.setattr(run_all, "resolve_ollama", lambda: None)
    monkeypatch.setattr(run_all, "is_listening", lambda address: True)
    spec = {"type": "ollama", "skip_if_listening": "127.0.0.1:11434"}

    assert run_all._missing_prereqs([("ollama", spec)]) == []


def test_a_wrong_ollama_bin_names_the_variable(monkeypatch, tmp_path):
    monkeypatch.setenv("POLDER_OLLAMA_BIN", str(tmp_path / "nope.exe"))

    assert "POLDER_OLLAMA_BIN=" in run_all._ollama_missing_hint()


def test_the_shipped_ollama_service_is_loopback_only_and_supervised():
    spec = _shipped()["ollama"]
    policy = run_all.parse_restart_policy("ollama", spec)

    assert spec["enabled"] is True
    assert spec["type"] == "ollama"
    # OLLAMA_NO_CLOUD: an Ollama that Polder starts does not contact ollama.com (#130).
    assert spec["env"] == {"OLLAMA_HOST": "127.0.0.1:11434", "OLLAMA_NO_CLOUD": "1"}
    assert policy.on_failure
    assert policy.skip_if_listening == "127.0.0.1:11434"


# ---------------------------------------------------------------------------
# Inventory selection: --config, per-profile file, shared file
# ---------------------------------------------------------------------------


def test_a_per_profile_inventory_wins_when_it_exists(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(run_all, "REPO_ROOT", tmp_path)
    (tmp_path / "tools").mkdir()
    own = tmp_path / "tools" / "run-all.example-ingest.yaml"
    own.write_text("services: {}\n", encoding="utf-8")

    assert run_all._resolve_config_path("", "example-ingest") == own
    assert run_all._resolve_config_path("", "example-serving") == run_all.DEFAULT_CONFIG
    assert "no tools/run-all.example-serving.yaml" in capsys.readouterr().out
    assert run_all._resolve_config_path("x.yaml", "example-ingest") == Path("x.yaml")
    assert run_all._resolve_config_path("", "") == run_all.DEFAULT_CONFIG


# ---------------------------------------------------------------------------
# Daily log file: emit(), logging config, --log-dir, banner, crashes
# ---------------------------------------------------------------------------

_ISO = r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2}"


@pytest.fixture(autouse=True)
def _fresh_logging_state():
    """Every test starts console-only, and leaves nothing behind."""

    def reset():
        run_all.set_log_sink(None)
        run_all._early_lines = []
        run_all._stop_reason = ""

    reset()
    yield
    reset()


def _read_log(directory: Path) -> list[str]:
    [log] = sorted(directory.glob("run-all-*.log"))
    return log.read_text(encoding="utf-8").splitlines()


def _open_sink(tmp_path: Path, **kwargs) -> run_all.DailyFileSink:
    sink = run_all.DailyFileSink(run_all.SinkConfig(directory=tmp_path / "logs", **kwargs))
    run_all.set_log_sink(sink)
    return sink


def test_without_a_sink_warnings_and_errors_go_to_stderr(capsys):
    run_all.info("hello")
    run_all.warn("careful")
    run_all.err("broken")
    run_all.emit("[svc] line")

    captured = capsys.readouterr()
    assert captured.out == "[run-all] hello\n[svc] line\n"
    assert captured.err == "[run-all] WARN: careful\n[run-all] ERROR: broken\n"


def test_with_a_sink_everything_goes_to_stdout_and_the_file(tmp_path, capsys):
    _open_sink(tmp_path)

    run_all.info("hello")
    run_all.warn("careful")
    run_all.err("broken")
    run_all.emit("[filesystem-agent] pump line")

    captured = capsys.readouterr()
    assert captured.err == ""  # the stderr redirect only catches real start-up crashes
    assert captured.out.splitlines() == [
        "[run-all] hello",
        "[run-all] WARN: careful",
        "[run-all] ERROR: broken",
        "[filesystem-agent] pump line",
    ]
    lines = _read_log(tmp_path / "logs")
    assert all(re.match(rf"{_ISO} ", ln) for ln in lines)
    assert [ln.split(" ", 1)[1] for ln in lines] == captured.out.splitlines()


def test_the_pump_writes_service_output_through_emit(tmp_path, capsys):
    _open_sink(tmp_path)
    child = FakeChild()
    child.stdout = iter(["first\r\n", "\n", "second\n"])
    resolved = run_all.ResolvedCommand(cmd=["x"], cwd=TOOLS_DIR, env={})
    service = run_all.Service("ollama", resolved)

    service._pump(child, generation=0)

    assert [ln.split(" ", 1)[1] for ln in _read_log(tmp_path / "logs")] == [
        "[ollama] first",
        "[ollama] second",
    ]
    assert capsys.readouterr().out.splitlines() == ["[ollama] first", "[ollama] second"]


def test_a_paused_sink_hands_errors_back_to_stderr(tmp_path, capsys):
    sink = _open_sink(tmp_path)
    sink._failed_on = sink._now().date()  # as after an I/O error today

    run_all.warn("careful")

    captured = capsys.readouterr()
    assert captured.err == "[run-all] WARN: careful\n"


def test_console_timestamps_are_optional(tmp_path, capsys):
    run_all.set_log_sink(None, console_timestamps=True)

    run_all.info("hello")

    assert re.fullmatch(rf"{_ISO} \[run-all\] hello", capsys.readouterr().out.strip())


def test_lines_from_before_the_sink_are_replayed_after_the_banner(tmp_path, capsys):
    run_all.info("profile: example-serving")
    run_all.warn("early warning")
    config = run_all.LoggingConfig(dir=str(tmp_path / "logs"))

    sink = run_all.start_file_log("", config, "run-all started (pid=1)")

    assert sink is not None
    lines = [ln.split(" ", 1)[1] for ln in _read_log(tmp_path / "logs")]
    assert lines[0].startswith("[run-all] run-all started (pid=1), log=")
    assert lines[1:] == ["[run-all] profile: example-serving", "[run-all] WARN: early warning"]
    run_all.info("later")  # collecting has stopped; no double entries
    assert len(_read_log(tmp_path / "logs")) == 4


# -- logging: block -----------------------------------------------------------


def test_logging_defaults_match_the_contract():
    assert run_all.parse_logging_config(None, "x") == run_all.LoggingConfig(
        dir="",
        file_prefix="run-all",
        retention_days=10,
        max_file_mb=200,
        console_timestamps=False,
    )


@pytest.mark.parametrize(
    ("block", "message"),
    [
        ({"retention_days": -1}, "retention_days"),
        ({"retention_days": "10"}, "retention_days"),
        ({"max_file_mb": 1.5}, "max_file_mb"),
        ({"file_prefix": "../x"}, "file_prefix"),
        ({"file_prefix": ""}, "file_prefix"),
        ({"console_timestamps": "yes"}, "console_timestamps"),
        ({"dir": 5}, "logging.dir"),
        ({"retention": 10}, "unknown key"),
        ("nope", "mapping"),
    ],
)
def test_an_invalid_logging_block_is_a_hard_error(block, message):
    with pytest.raises(ValueError, match=message):
        run_all.parse_logging_config(block, "inventory.yaml")


def test_the_inventory_in_use_wins_and_run_all_yaml_is_the_fallback(tmp_path):
    own = tmp_path / "own.yaml"
    own.write_text("logging:\n  retention_days: 3\nservices: {}\n", encoding="utf-8")
    bare = tmp_path / "bare.yaml"
    bare.write_text("services: {}\n", encoding="utf-8")
    shared = tmp_path / "shared.yaml"
    shared.write_text("logging:\n  retention_days: 7\n  file_prefix: shared\n", encoding="utf-8")

    assert run_all.load_logging_config(own, shared).retention_days == 3
    assert run_all.load_logging_config(own, shared).file_prefix == "run-all"  # no per-key merge
    assert run_all.load_logging_config(bare, shared).retention_days == 7
    assert run_all.load_logging_config(bare, tmp_path / "missing.yaml") == run_all.LoggingConfig()


def test_the_shipped_logging_block_keeps_the_defaults():
    config = run_all.load_logging_config(run_all.DEFAULT_CONFIG)

    assert config == run_all.LoggingConfig(
        dir="",
        file_prefix="run-all",
        retention_days=10,
        max_file_mb=200,
        console_timestamps=False,
    )


def test_log_dir_flag_wins_over_the_config_and_variables_are_expanded(monkeypatch, tmp_path):
    monkeypatch.setenv("POLDER_TEST_LOGS", str(tmp_path))

    assert run_all.resolve_log_dir("", "") == (None, None)
    assert run_all.resolve_log_dir("", "${POLDER_TEST_LOGS}/cfg") == (tmp_path / "cfg", None)
    assert run_all.resolve_log_dir("${POLDER_TEST_LOGS}/cli", "/ignored") == (
        tmp_path / "cli",
        None,
    )
    assert run_all.resolve_log_dir("  ", "") == (None, None)


def test_an_unresolved_variable_means_no_file_log_and_a_warning(monkeypatch, tmp_path, capsys):
    monkeypatch.delenv("POLDER_TEST_UNSET", raising=False)
    config = run_all.LoggingConfig(dir="${POLDER_TEST_UNSET}/logs")

    sink = run_all.start_file_log("", config, "run-all started")

    assert sink is None
    assert run_all._log_sink is None
    assert "POLDER_TEST_UNSET" in capsys.readouterr().err
    assert not list(tmp_path.iterdir())


def test_an_empty_variable_counts_as_unresolved(monkeypatch):
    monkeypatch.setenv("POLDER_TEST_EMPTY", "")

    assert run_all.expand_vars("${POLDER_TEST_EMPTY}/x") == (
        "${POLDER_TEST_EMPTY}/x",
        ["POLDER_TEST_EMPTY"],
    )


def test_a_log_dir_that_cannot_be_created_is_not_fatal(tmp_path, capsys):
    blocker = tmp_path / "file"
    blocker.write_text("x", encoding="utf-8")
    config = run_all.LoggingConfig(dir=str(blocker / "logs"))

    sink = run_all.start_file_log("", config, "run-all started")

    assert sink is None
    assert run_all._log_sink is None
    err = capsys.readouterr().err
    assert "file log disabled" in err


# -- .env loading -----------------------------------------------------------------


def test_the_env_file_never_overrides_the_shell_and_never_logs_values(
    tmp_path, monkeypatch, capsys
):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "# comment\nPOLDER_TEST_NEW='s3cret-value'\nPOLDER_TEST_SHELL=from-file\nbroken line\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("POLDER_TEST_NEW", raising=False)
    monkeypatch.setenv("POLDER_TEST_SHELL", "from-shell")

    added = run_all.load_env_file(env_file)

    assert added == 1
    assert run_all.os.environ["POLDER_TEST_NEW"] == "s3cret-value"
    assert run_all.os.environ["POLDER_TEST_SHELL"] == "from-shell"
    captured = capsys.readouterr()
    assert "POLDER_TEST_NEW" in captured.out
    assert "s3cret-value" not in captured.out
    assert "malformed line" in captured.err


# -- main() / entrypoint --------------------------------------------------------


def _inventory_file(tmp_path: Path) -> Path:
    config = tmp_path / "inventory.yaml"
    config.write_text(
        "services:\n  svc:\n    type: command\n    argv: [x]\n",
        encoding="utf-8",
    )
    return config


def test_main_with_log_dir_writes_the_banner_first(tmp_path, monkeypatch, capsys):
    logs = tmp_path / "logs"
    monkeypatch.setattr(run_all, "run", lambda *a, **k: 0)
    monkeypatch.delenv("POLDER_PROFILE", raising=False)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "run-all.py",
            "--config",
            str(_inventory_file(tmp_path)),
            "--no-env-file",
            "--prod",
            "--log-dir",
            str(logs),
        ],
    )

    assert run_all.entrypoint() == 0

    lines = [ln.split(" ", 1)[1] for ln in _read_log(logs)]
    assert lines[0].startswith("[run-all] run-all started (pid=")
    assert "profile=-" in lines[0]
    assert "mode=prod" in lines[0]
    assert "inventory=inventory.yaml" in lines[0]
    assert lines[-1] == "[run-all] run-all stopped (done, rc=0)"
    assert capsys.readouterr().err == ""


def test_main_without_log_dir_writes_no_file_and_no_banner(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(run_all, "run", lambda *a, **k: 0)
    monkeypatch.delenv("POLDER_PROFILE", raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        sys,
        "argv",
        ["run-all.py", "--config", str(_inventory_file(tmp_path)), "--no-env-file"],
    )

    assert run_all.entrypoint() == 0

    assert not list(tmp_path.glob("**/run-all-*.log"))
    assert "started" not in capsys.readouterr().out


def test_list_never_creates_a_log_file(tmp_path, monkeypatch):
    logs = tmp_path / "logs"
    monkeypatch.delenv("POLDER_PROFILE", raising=False)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "run-all.py",
            "--config",
            str(_inventory_file(tmp_path)),
            "--no-env-file",
            "--list",
            "--log-dir",
            str(logs),
        ],
    )

    assert run_all.entrypoint() == 0

    assert not logs.exists()


def test_a_crash_in_main_leaves_a_traceback_and_a_stop_line_in_the_log(
    tmp_path, monkeypatch, capsys
):
    logs = tmp_path / "logs"

    def exploding_run(*args, **kwargs):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(run_all, "run", exploding_run)
    monkeypatch.delenv("POLDER_PROFILE", raising=False)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "run-all.py",
            "--config",
            str(_inventory_file(tmp_path)),
            "--no-env-file",
            "--log-dir",
            str(logs),
        ],
    )

    assert run_all.entrypoint() == 1

    text = "\n".join(_read_log(logs))
    assert "Traceback (most recent call last)" in text
    assert "RuntimeError: kaboom" in text
    assert "run-all stopped (crash (RuntimeError))" in text
    assert capsys.readouterr().err == ""


def test_a_crash_without_a_log_dir_stays_a_normal_python_traceback(tmp_path, monkeypatch):
    def exploding_run(*args, **kwargs):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(run_all, "run", exploding_run)
    monkeypatch.delenv("POLDER_PROFILE", raising=False)
    monkeypatch.setattr(
        sys,
        "argv",
        ["run-all.py", "--config", str(_inventory_file(tmp_path)), "--no-env-file"],
    )

    with pytest.raises(RuntimeError, match="kaboom"):
        run_all.entrypoint()


def test_the_excepthook_writes_uncaught_errors_to_the_log(tmp_path):
    _open_sink(tmp_path)

    try:
        raise ValueError("late failure")
    except ValueError as exc:
        run_all._excepthook(type(exc), exc, exc.__traceback__)

    assert "ValueError: late failure" in "\n".join(_read_log(tmp_path / "logs"))


def test_a_ctrl_c_is_reported_as_the_reason_to_stop(tmp_path, monkeypatch):
    logs = tmp_path / "logs"

    def interrupted_run(*args, **kwargs):
        run_all.note_stop_reason("Ctrl+C")
        return 0

    monkeypatch.setattr(run_all, "run", interrupted_run)
    monkeypatch.delenv("POLDER_PROFILE", raising=False)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "run-all.py",
            "--config",
            str(_inventory_file(tmp_path)),
            "--no-env-file",
            "--log-dir",
            str(logs),
        ],
    )

    run_all.entrypoint()

    assert _read_log(logs)[-1].endswith("run-all stopped (Ctrl+C)")


# -- Windows scheduled task wiring ------------------------------------------------


def _installer() -> str:
    return (WINDOWS_DEPLOY_DIR / "install-run-all-task.ps1").read_text(encoding="utf-8")


def test_the_installer_hands_run_all_the_log_dir_and_keeps_stderr_for_boot_crashes():
    script = _installer()

    assert '--log-dir `"$LogDir`"' in script
    assert '> NUL 2>> `"$BootLog`"' in script
    assert "run-all-boot.log" in script
    assert '>> `"$LogFile`" 2>&1' not in script


def test_the_installer_offers_fast_startup_off_and_warns_about_the_ollama_shortcut():
    script = _installer()

    assert "[switch]$DisableFastStartup" in script
    assert "powercfg.exe /h off" in script
    assert "hibernate" in script
    assert "Ollama.lnk" in script
    assert "Write-Warning" in script
    assert "Remove-Item" not in script  # the shortcut is never deleted by the script


def test_the_installer_uses_neutral_names_and_paths():
    script = _installer()

    assert "[string]$TaskName  = 'Polder-RunAll'" in script
    assert "'Polder\\logs'" in script  # %LOCALAPPDATA%\Polder\logs
    assert ".venv\\Scripts\\python.exe" in script
    assert "deploy\\windows\\stop-run-all.ps1" in script


def test_the_stop_script_matches_the_installer():
    script = (WINDOWS_DEPLOY_DIR / "stop-run-all.ps1").read_text(encoding="utf-8")

    assert "[string]$StopTaskName = 'Polder-RunAll-Stop'" in script
    assert "'Polder\\logs\\stop-run-all.log'" in script
    assert "GenerateConsoleCtrlEvent(0, 0)" in script


# ---------------------------------------------------------------------------
# Machine profile: consistency warning, installer wiring
# ---------------------------------------------------------------------------


def _write_profile(directory: Path, profile_id: str, role: str = "serving") -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{profile_id}.yaml").write_text(
        f"profile:\n  id: {profile_id}\n  role: {role}\n", encoding="utf-8"
    )


def test_a_profile_flag_that_differs_from_the_machine_profile_warns():
    message = run_all.profile_mismatch_warning("example-ingest", "example-serving")

    assert message == (
        "--profile example-ingest differs from the machine profile example-serving "
        "(POLDER_PROFILE); --profile wins for this run"
    )


@pytest.mark.parametrize(
    ("cli", "machine"),
    [("a", "a"), ("", "a"), ("b", ""), ("", "")],
)
def test_no_profile_warning_when_they_agree_or_one_is_absent(cli, machine):
    assert run_all.profile_mismatch_warning(cli, machine) is None


def test_main_warns_about_a_profile_flag_that_differs_and_the_flag_still_wins(
    tmp_path, monkeypatch, capsys
):
    profiles = tmp_path / "profiles"
    _write_profile(profiles, "example-serving")
    _write_profile(profiles, "example-ingest", role="ingest")
    monkeypatch.setenv("POLDER_PROFILES_DIR", str(profiles))
    monkeypatch.setenv("POLDER_PROFILE", "example-serving")
    monkeypatch.setattr(run_all, "ACTIVE_PROFILE", None)  # main() sets it; restored afterwards
    monkeypatch.setattr(run_all, "run", lambda *a, **k: 0)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "run-all.py",
            "--profile",
            "example-ingest",
            "--config",
            str(_inventory_file(tmp_path)),
            "--no-env-file",
        ],
    )

    assert run_all.main() == 0

    captured = capsys.readouterr()
    assert "--profile example-ingest differs from the machine profile example-serving" in (
        captured.err
    )
    assert "profile: example-ingest (role=ingest)" in captured.out
    assert run_all.os.environ["POLDER_PROFILE"] == "example-ingest"


def test_an_unknown_profile_stops_main(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("POLDER_PROFILES_DIR", str(tmp_path / "profiles"))
    monkeypatch.delenv("POLDER_PROFILE", raising=False)
    monkeypatch.setattr(run_all, "ACTIVE_PROFILE", None)
    monkeypatch.setattr(sys, "argv", ["run-all.py", "--profile", "nope", "--no-env-file"])

    assert run_all.main() == 1

    assert "unknown profile 'nope'" in capsys.readouterr().err


def test_the_installer_persists_the_machine_profile_and_guards_against_a_wrong_machine():
    script = _installer()

    assert "[switch]$ForceProfile" in script
    assert "[switch]$SkipMachineProfile" in script
    assert "SetEnvironmentVariable('POLDER_PROFILE', $Profile, 'Machine')" in script
    # A different existing value stops the script unless -ForceProfile.
    assert "$currentMachineProfile -ne $Profile -and -not $ForceProfile" in script
    assert "throw" in script.split("-not $ForceProfile", 1)[1].split("}", 1)[0]


def test_pnpm_services_run_silently_so_shutdown_is_not_reported_as_a_failure():
    """pnpm reports the dev servers' SIGTERM exit (143) as ERR_PNPM_RECURSIVE_RUN_FIRST_FAIL."""
    resolved = run_all._resolve_pnpm("web", {"filter": "@polder-ai/web", "script": "dev"})
    assert "--silent" in resolved.cmd  # also when pnpm resolves to `corepack pnpm`


# ---------------------------------------------------------------------------
# Agents without a configuration of their own are not started
# ---------------------------------------------------------------------------

AGENT_SERVICES = ("filesystem-agent", "confluence-agent", "jira-agent")


def _agent_spec(agent: str = "jira") -> dict:
    return {
        "type": "uv",
        "command": f"polder-{agent}-server",
        "requires_config": f"agents/{agent}/config.yaml",
        "config_env": f"POLDER_{agent.upper()}_CONFIG",
    }


def test_the_shipped_agents_need_a_config_of_their_own():
    services = _shipped()

    for name in AGENT_SERVICES:
        agent = name.removesuffix("-agent")
        assert services[name]["requires_config"] == f"agents/{agent}/config.yaml"
        assert services[name]["config_env"] == f"POLDER_{agent.upper()}_CONFIG"
    for name, spec in services.items():
        if name not in AGENT_SERVICES:
            assert "requires_config" not in spec, name


def test_a_service_without_the_key_is_never_held_back(tmp_path):
    assert run_all.missing_config_file({"type": "uv"}, root=tmp_path, environ={}) is None


def test_an_agent_without_config_yaml_is_held_back_until_the_file_exists(tmp_path):
    spec = _agent_spec()

    assert run_all.missing_config_file(spec, root=tmp_path, environ={}) == "agents/jira/config.yaml"

    (tmp_path / "agents" / "jira").mkdir(parents=True)
    (tmp_path / "agents" / "jira" / "config.example.yaml").write_text("x: 1\n", encoding="utf-8")
    assert run_all.missing_config_file(spec, root=tmp_path, environ={}) is not None, (
        "the example file does not count as a configuration"
    )

    (tmp_path / "agents" / "jira" / "config.yaml").write_text("x: 1\n", encoding="utf-8")
    assert run_all.missing_config_file(spec, root=tmp_path, environ={}) is None


def test_a_config_named_by_the_environment_counts_as_configured(tmp_path):
    spec = _agent_spec()

    assert run_all.missing_config_file(spec, root=tmp_path, environ={"POLDER_JIRA_CONFIG": ""})
    assert (
        run_all.missing_config_file(
            spec, root=tmp_path, environ={"POLDER_JIRA_CONFIG": "/etc/polder/jira.yaml"}
        )
        is None
    )


def test_run_skips_an_unconfigured_agent_with_one_notice(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(run_all, "REPO_ROOT", tmp_path)
    monkeypatch.delenv("POLDER_JIRA_CONFIG", raising=False)
    resolved: list[str] = []
    monkeypatch.setattr(run_all, "resolve_command", lambda name, spec: resolved.append(name))

    rc = run_all.run([("jira-agent", _agent_spec())])

    assert rc == 0
    assert resolved == [], "the agent must not be resolved, let alone started"
    out = [line for line in capsys.readouterr().out.splitlines() if "jira-agent" in line]
    assert len(out) == 1
    assert "jira-agent skipped" in out[0]
    assert "agents/jira/config.yaml" in out[0]
    assert "agents/jira/config.example.yaml" in out[0]


def test_run_still_starts_an_agent_that_has_a_config(monkeypatch, tmp_path):
    (tmp_path / "agents" / "jira").mkdir(parents=True)
    (tmp_path / "agents" / "jira" / "config.yaml").write_text("x: 1\n", encoding="utf-8")
    monkeypatch.setattr(run_all, "REPO_ROOT", tmp_path)
    monkeypatch.delenv("POLDER_JIRA_CONFIG", raising=False)
    resolved: list[str] = []

    def stop_here(name, spec):
        resolved.append(name)
        raise FileNotFoundError("not started in a unit test")

    monkeypatch.setattr(run_all, "resolve_command", stop_here)

    run_all.run([("jira-agent", _agent_spec())])

    assert resolved == ["jira-agent"]


# ---------------------------------------------------------------------------
# Machine roles: an ingest profile starts no serving services
# ---------------------------------------------------------------------------

SERVING_ONLY = {"inference", "fusion", "rerank", "document-tools", "api", "web", "proxy"}


def _profile(role: str, **runtime) -> run_all.Profile:
    return run_all.Profile(id=f"example-{role}", role=role, runtime=runtime)


def test_every_shipped_service_names_its_roles_and_only_serving_ones_skip_ingest():
    services = _shipped()

    for name, spec in services.items():
        assert "roles" in spec, f"{name}: state the roles explicitly"
    skipped = {
        name
        for name, spec in services.items()
        if run_all.role_skip_notice(name, spec, _profile("ingest"))
    }
    assert skipped == SERVING_ONLY
    # Ingest needs the classifier, the shard-rebuild embedding server, and the agents'
    # pipeline schedule.
    assert {"ollama", "embedding-shared", "filesystem-agent"}.isdisjoint(skipped)
    assert not any(
        run_all.role_skip_notice(name, spec, _profile("serving")) for name, spec in services.items()
    )


def test_without_a_profile_or_a_roles_key_nothing_is_held_back():
    spec = {"type": "command", "argv": ["x"], "roles": ["serving"]}

    assert run_all.role_skip_notice("svc", spec, None) is None
    assert run_all.role_skip_notice("svc", {"type": "command"}, _profile("ingest")) is None


@pytest.mark.parametrize(
    ("roles", "message"),
    [
        ("serving", "non-empty list"),
        ([], "non-empty list"),
        (["serving", "gpu"], "unknown role.*gpu"),
    ],
)
def test_an_invalid_roles_value_is_a_hard_error(roles, message):
    with pytest.raises(ValueError, match=message):
        run_all.service_roles("svc", {"roles": roles})


def _role_inventory(tmp_path: Path) -> Path:
    config = tmp_path / "inventory.yaml"
    config.write_text(
        "services:\n"
        "  answers:\n    type: command\n    argv: [x]\n    roles: [serving]\n"
        "  indexer:\n    type: command\n    argv: [y]\n    roles: [ingest, serving]\n",
        encoding="utf-8",
    )
    return config


def _main_with_profile(
    tmp_path, monkeypatch, role: str, *extra: str, missing: tuple[str, ...] = ()
):
    profiles = tmp_path / "profiles"
    _write_profile(profiles, f"example-{role}", role=role)
    monkeypatch.setenv("POLDER_PROFILES_DIR", str(profiles))
    monkeypatch.delenv("POLDER_PROFILE", raising=False)
    monkeypatch.setattr(run_all, "ACTIVE_PROFILE", None)  # main() sets it; restored afterwards
    started: list[list[str]] = []
    checked: list[list[str]] = []
    monkeypatch.setattr(
        run_all, "run", lambda selected, **k: started.append([n for n, _ in selected]) or 0
    )
    monkeypatch.setattr(
        run_all,
        "_missing_prereqs",
        lambda selected: checked.append([n for n, _ in selected]) or list(missing),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "run-all.py",
            "--profile",
            f"example-{role}",
            "--config",
            str(_role_inventory(tmp_path)),
            "--no-env-file",
            *extra,
        ],
    )
    return run_all.main(), started, checked


@pytest.mark.parametrize(("windows", "command"), [(False, "python3"), (True, "py -3")])
def test_missing_prerequisites_and_bootstrap_name_the_setup_command_of_the_platform(
    tmp_path, monkeypatch, capsys, windows, command
):
    monkeypatch.setattr(run_all, "IS_WINDOWS", windows)

    rc, _started, _checked = _main_with_profile(
        tmp_path, monkeypatch, "serving", missing=("something is missing",)
    )

    assert rc == 0
    assert f"run `{command} tools/setup.py` once, or re-run" in capsys.readouterr().err
    monkeypatch.setattr(sys, "argv", ["run-all.py", "--help"])
    with pytest.raises(SystemExit):
        run_all.main()
    assert f"run `{command} tools/setup.py` first" in " ".join(capsys.readouterr().out.split())


def test_an_ingest_profile_skips_serving_services_with_one_notice_each(
    tmp_path, monkeypatch, capsys
):
    rc, started, checked = _main_with_profile(tmp_path, monkeypatch, "ingest")

    assert rc == 0
    assert started == [["indexer"]]
    assert checked == [["indexer"]], "no prerequisite hints for a service that does not run"
    notices = [ln for ln in capsys.readouterr().out.splitlines() if "answers" in ln]
    assert notices == [
        "[run-all] answers skipped: profile 'example-ingest' has role ingest, and this service "
        "runs on serving machines only (`roles:` in the service inventory)"
    ]


def test_a_serving_profile_starts_both(tmp_path, monkeypatch, capsys):
    rc, started, _checked = _main_with_profile(tmp_path, monkeypatch, "serving")

    assert rc == 0
    assert started == [["answers", "indexer"]]
    assert "skipped" not in capsys.readouterr().out


def test_an_ingest_profile_with_only_serving_services_selected_starts_nothing(
    tmp_path, monkeypatch, capsys
):
    rc, started, _checked = _main_with_profile(tmp_path, monkeypatch, "ingest", "--only", "answers")

    assert rc == 0
    assert started == []
    out = capsys.readouterr().out
    assert "answers skipped: profile 'example-ingest' has role ingest" in out
    assert "every selected service was skipped; nothing to start" in out


def test_main_refuses_an_invalid_roles_value(tmp_path, monkeypatch, capsys):
    config = tmp_path / "inventory.yaml"
    config.write_text(
        "services:\n  svc:\n    type: command\n    argv: [x]\n    roles: [gpu]\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("POLDER_PROFILE", raising=False)
    monkeypatch.setattr(run_all, "run", lambda *a, **k: pytest.fail("must not start"))
    monkeypatch.setattr(sys, "argv", ["run-all.py", "--config", str(config), "--no-env-file"])

    assert run_all.main() == 1
    assert "unknown role(s) in `roles`: gpu" in capsys.readouterr().err


def test_list_marks_the_services_an_ingest_profile_skips(capsys):
    run_all.cmd_list(_shipped(), profile=_profile("ingest"))

    lines = {ln.split()[0]: ln for ln in capsys.readouterr().out.splitlines()[2:]}
    for name in SERVING_ONLY:
        assert "[not on ingest: runs on serving only]" in lines[name], name
    for name in set(lines) - SERVING_ONLY:
        assert "not on ingest" not in lines[name], name


def test_list_without_a_profile_shows_no_role_marks(capsys):
    run_all.cmd_list(_shipped())

    assert "not on " not in capsys.readouterr().out


# ---------------------------------------------------------------------------
# llama.gpu_layers: the profile's GPU offload reaches every llama-server
# ---------------------------------------------------------------------------


def _llama_cmd(monkeypatch, tmp_path, profile, extra_args=()):
    monkeypatch.setattr(run_all, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(run_all, "find_llama_server", lambda: Path("/llama/llama-server"))
    monkeypatch.setattr(run_all, "ACTIVE_PROFILE", profile)
    (tmp_path / "models").mkdir(exist_ok=True)
    (tmp_path / "models" / "m.gguf").write_bytes(b"")
    spec = {
        "type": "llama-server",
        "port": 8010,
        "model": "models/m.gguf",
        "extra_args": list(extra_args),
    }
    return run_all.resolve_command("embedding-shared", spec).cmd


def test_the_profile_gpu_layers_are_added_to_a_llama_server(monkeypatch, tmp_path):
    cmd = _llama_cmd(
        monkeypatch, tmp_path, _profile("ingest", llama={"gpu_layers": 99}), ["--embedding"]
    )

    assert cmd[-3:] == ["--embedding", "--n-gpu-layers", "99"]


@pytest.mark.parametrize(
    "own", [["-ngl", "20"], ["--gpu-layers", "20"], ["--n-gpu-layers", "20"], ["-ngl=20"]]
)
def test_a_layer_count_in_extra_args_wins_over_the_profile(monkeypatch, tmp_path, own):
    cmd = _llama_cmd(monkeypatch, tmp_path, _profile("ingest", llama={"gpu_layers": 99}), own)

    assert cmd[-len(own) :] == own
    assert "99" not in cmd


@pytest.mark.parametrize(
    "profile",
    [None, _profile("serving", llama={"backend": "cpu"}), _profile("serving")],
)
def test_without_gpu_layers_the_llama_command_is_unchanged(monkeypatch, tmp_path, profile):
    cmd = _llama_cmd(monkeypatch, tmp_path, profile, ["-x"])

    assert cmd[-1] == "-x"
    assert not any("gpu-layers" in arg for arg in cmd)


@pytest.mark.parametrize("value", [-1, "99", 1.5, True])
def test_an_invalid_gpu_layers_value_is_rejected(value):
    with pytest.raises(ValueError, match=r"llama\.gpu_layers must be a whole number"):
        run_all.profile_gpu_layers(_profile("ingest", llama={"gpu_layers": value}))


def test_main_refuses_a_profile_with_invalid_gpu_layers(tmp_path, monkeypatch, capsys):
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    (profiles / "example-gpu.yaml").write_text(
        "profile:\n  id: example-gpu\n  role: serving\n  llama:\n    gpu_layers: all\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("POLDER_PROFILES_DIR", str(profiles))
    monkeypatch.delenv("POLDER_PROFILE", raising=False)
    monkeypatch.setattr(run_all, "ACTIVE_PROFILE", None)
    monkeypatch.setattr(
        sys,
        "argv",
        ["run-all.py", "--profile", "example-gpu", "--list", "--no-env-file"],
    )

    assert run_all.main() == 1
    assert "llama.gpu_layers must be a whole number >= 0, not 'all'" in capsys.readouterr().err


def test_list_shows_the_gpu_layers_a_llama_server_gets(monkeypatch, capsys):
    monkeypatch.setattr(run_all, "ACTIVE_PROFILE", _profile("serving", llama={"gpu_layers": 99}))

    run_all.cmd_list(_shipped())

    out = capsys.readouterr().out
    assert re.search(
        r"inference .*Qwen3\.5-4B-Q4_K_M\.gguf  --n-gpu-layers 99 \(profile llama\.gpu_layers\)",
        out,
    )
    assert "bge-m3-f16.gguf  --n-gpu-layers 99" in out


# ---------------------------------------------------------------------------
# llama.parallel and the context per slot of the inference server (#464)
# ---------------------------------------------------------------------------


def _slots_cmd(monkeypatch, tmp_path, profile, extra_args=(), ctx_size=16384):
    monkeypatch.setattr(run_all, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(run_all, "find_llama_server", lambda: Path("/llama/llama-server"))
    monkeypatch.setattr(run_all, "ACTIVE_PROFILE", profile)
    monkeypatch.setattr(run_all, "verify_model_pin", lambda *_args, **_kw: None)
    (tmp_path / "models").mkdir(exist_ok=True)
    (tmp_path / "models" / "m.gguf").write_bytes(b"")
    spec = {
        "type": "llama-server",
        "port": 8005,
        "from_profile": "inference",
        "model": "models/m.gguf",
        "ctx_size": ctx_size,
        "extra_args": list(extra_args),
    }
    return run_all.resolve_command("inference", spec).cmd


def test_the_profile_parallel_reaches_the_inference_server_only(monkeypatch, tmp_path):
    profile = _profile("serving", llama={"parallel": 2})

    cmd = _slots_cmd(monkeypatch, tmp_path, profile)
    embedding = _llama_cmd(monkeypatch, tmp_path, profile, ["--embedding"])

    assert cmd[cmd.index("--parallel") + 1] == "2"
    assert "--parallel" not in embedding


@pytest.mark.parametrize("own", [["-np", "1"], ["--parallel", "1"], ["--parallel=1"]])
def test_a_slot_count_in_extra_args_wins_over_the_profile(monkeypatch, tmp_path, own):
    cmd = _slots_cmd(monkeypatch, tmp_path, _profile("serving", llama={"parallel": 2}), own)

    assert cmd[-len(own) :] == own
    assert "2" not in cmd[cmd.index("--ctx-size") + 2 :]


@pytest.mark.parametrize("value", [0, -1, "2", 1.5, True])
def test_an_invalid_parallel_value_is_rejected(value):
    with pytest.raises(ValueError, match=r"llama\.parallel must be a whole number >= 1"):
        run_all.profile_parallel(_profile("serving", llama={"parallel": value}))


@pytest.mark.parametrize(
    ("argv", "slots", "unified", "per_slot"),
    [
        # b11803 without --parallel: 4 slots over one unified cache, each may use all of it.
        (["--ctx-size", "16384"], 4, True, 16384),
        (["--ctx-size", "16384", "--parallel", "2"], 2, False, 8192),
        (["-c", "32768", "-np", "2"], 2, False, 16384),
        (["--ctx-size", "16384", "--parallel", "2", "--kv-unified"], 2, True, 16384),
        (["--ctx-size", "16384", "--parallel", "1"], 1, False, 16384),
        # split contexts are rounded up to a multiple of 256, as llama.cpp does
        (["--ctx-size", "10000", "--parallel", "3"], 3, False, 3584),
        (["--ctx-size", "16384", "--kv-unified-per-slot", "8192"], 4, True, 8192),
        (["--parallel", "2"], 2, False, None),
    ],
)
def test_slot_layout_follows_llama_cpp(argv, slots, unified, per_slot):
    layout = run_all.slot_layout(["/llama/llama-server", *argv])

    assert (layout.slots, layout.unified, layout.per_slot) == (slots, unified, per_slot)


def test_start_log_names_the_slots_and_warns_when_a_slot_is_too_small(
    monkeypatch, tmp_path, capsys
):
    """#464: --parallel 2 on 16384 leaves 8192 per slot, less than fusion budgets for one answer."""
    monkeypatch.setattr(run_all, "_LLAMA_WARNED", set())
    fusion = {"context_budget_tokens": 12800, "max_tokens": 1536}

    _slots_cmd(monkeypatch, tmp_path, _profile("serving", fusion=fusion))
    out = capsys.readouterr()
    assert "4 slots share one 16384-token context (up to 16384 per answer)" in out.out + out.err
    assert "long answers will fail" not in out.out + out.err

    _slots_cmd(monkeypatch, tmp_path, _profile("serving", fusion=fusion, llama={"parallel": 2}))
    out = capsys.readouterr()
    assert "2 slots x 8192 tokens" in out.out + out.err
    assert "less than fusion's prompt budget plus answer (12800 + 1536)" in out.out + out.err


def test_every_shipped_profile_fits_one_answer_in_one_slot():
    """A profile's fusion budget plus answer must fit the context of one inference slot."""
    services = _shipped()
    spec = services["inference"]
    for path in sorted((REPO_ROOT / "profiles").glob("*.yaml")):
        profile = run_all.load_profile(path.stem)
        settings = run_all.llama_settings(spec, profile)
        argv = [
            *run_all.ctx_size_args(spec, settings.ctx_size),
            *run_all.parallel_args(spec, profile),
            *spec.get("extra_args", []),
        ]
        layout = run_all.slot_layout(argv)
        assert not run_all.slot_budget_warning("inference", layout, profile), path.name


def test_list_shows_the_slots_of_the_inference_server(monkeypatch, capsys):
    monkeypatch.setattr(run_all, "ACTIVE_PROFILE", _profile("serving", llama={"parallel": 1}))

    run_all.cmd_list(_shipped())

    assert "[1 slot x 8192 tokens]" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# The per-user data directory (POLDER_DATA_DIR) and paths.modelsDir
# ---------------------------------------------------------------------------

_AWKWARD = Path("Zoë Müller") / "App Data" / "Polder"


@pytest.fixture(autouse=True)
def _no_data_dir(monkeypatch):
    """Checkout mode unless a test says otherwise; main() may set MODELS_DIR and HF_HOME."""
    monkeypatch.setattr(run_all, "MODELS_DIR", None)
    for name in ("POLDER_DATA_DIR", "HF_HOME"):
        # setenv first: delenv of an absent variable records no undo.
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)


@pytest.fixture
def data_dir(tmp_path, monkeypatch) -> Path:
    data = tmp_path / _AWKWARD
    monkeypatch.setenv("POLDER_DATA_DIR", str(data))
    # A root without polder.yaml: no paths.modelsDir from the developer's own file.
    (tmp_path / "repo").mkdir()
    monkeypatch.setenv("POLDER_ROOT", str(tmp_path / "repo"))
    # main() refuses a POLDER_ROOT that is not its own installation (pin_project_root).
    monkeypatch.setattr(run_all, "REPO_ROOT", tmp_path / "repo")
    monkeypatch.delenv("POLDER_CONFIG", raising=False)
    return data


def test_checkout_mode_changes_nothing(tmp_path, monkeypatch):
    (tmp_path / "repo").mkdir()
    monkeypatch.setenv("POLDER_ROOT", str(tmp_path / "repo"))
    monkeypatch.delenv("POLDER_CONFIG", raising=False)

    assert run_all.apply_data_layout() == []
    assert run_all.MODELS_DIR is None
    assert "HF_HOME" not in run_all.os.environ
    assert run_all.model_file("models/m.gguf") == run_all.REPO_ROOT / "models" / "m.gguf"


def test_a_data_dir_moves_the_llama_models_and_the_hugging_face_home(
    data_dir, monkeypatch, tmp_path
):
    monkeypatch.setattr(run_all, "find_llama_server", lambda: Path("/llama/llama-server"))
    (data_dir / "models").mkdir(parents=True)
    (data_dir / "models" / "m.gguf").write_bytes(b"")
    spec = {"type": "llama-server", "port": 8005, "model": "models/m.gguf"}

    lines = run_all.apply_data_layout()

    models = run_all.MODELS_DIR
    assert models == data_dir / "models"
    assert run_all.os.environ["HF_HOME"] == str(data_dir / "models" / "huggingface")
    assert any(str(data_dir) in line for line in lines)
    resolved = run_all.resolve_command("inference", spec)
    assert resolved.cmd[resolved.cmd.index("--model") + 1] == str(data_dir / "models" / "m.gguf")
    assert run_all._llama_server_prereqs("inference", spec) == []


def test_an_hf_home_from_the_shell_wins_over_the_data_dir(data_dir, monkeypatch, tmp_path):
    monkeypatch.setenv("HF_HOME", str(tmp_path / "own-hf"))
    run_all.apply_data_layout()
    assert run_all.os.environ["HF_HOME"] == str(tmp_path / "own-hf")


def test_paths_models_dir_relocates_the_models_of_a_checkout(tmp_path, monkeypatch):
    big_disk = tmp_path / "Große Platte" / "models"
    (tmp_path / "repo").mkdir()
    (tmp_path / "repo" / "polder.yaml").write_text(
        f"paths:\n  modelsDir: '{big_disk}'\n", encoding="utf-8"
    )
    monkeypatch.setenv("POLDER_ROOT", str(tmp_path / "repo"))
    monkeypatch.delenv("POLDER_CONFIG", raising=False)

    run_all.apply_data_layout()

    assert run_all.model_file("models/m.gguf") == big_disk / "m.gguf"
    assert run_all.os.environ["HF_HOME"] == str(big_disk / "huggingface")


def test_a_relative_data_dir_stops_run_all_before_anything_starts(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("POLDER_DATA_DIR", "relative/polder")
    monkeypatch.setattr(run_all, "run", lambda *a, **k: pytest.fail("started"))
    monkeypatch.delenv("POLDER_PROFILE", raising=False)
    monkeypatch.setattr(
        sys, "argv", ["run-all.py", "--config", str(_inventory_file(tmp_path)), "--no-env-file"]
    )

    assert run_all.main() == 1
    assert "absolute" in capsys.readouterr().err


def test_an_agent_configured_in_the_data_dir_counts_as_configured(tmp_path):
    spec = _agent_spec()
    data = tmp_path / _AWKWARD
    env = {"POLDER_DATA_DIR": str(data)}

    assert run_all.missing_config_file(spec, root=tmp_path, environ=env) == (
        "agents/jira/config.yaml"
    )
    target = data / "config" / "agents" / "jira" / "config.yaml"
    target.parent.mkdir(parents=True)
    target.write_text("x: 1\n", encoding="utf-8")
    assert run_all.missing_config_file(spec, root=tmp_path, environ=env) is None
    # Without the variable the data directory is never consulted.
    assert run_all.missing_config_file(spec, root=tmp_path, environ={}) is not None


def test_the_skip_notice_names_the_data_dir_config(data_dir, tmp_path, monkeypatch, capsys):
    repo = tmp_path / "repo"
    (repo / "agents" / "jira").mkdir(parents=True)
    (repo / "agents" / "jira" / "config.example.yaml").write_text("x: 1\n", encoding="utf-8")
    monkeypatch.setattr(run_all, "REPO_ROOT", repo)
    monkeypatch.delenv("POLDER_JIRA_CONFIG", raising=False)
    target = str(data_dir / "config" / "agents" / "jira" / "config.yaml")
    example = str(repo / "agents" / "jira" / "config.example.yaml")

    planned = run_all.plan_services([("jira-agent", _agent_spec())], False)

    assert planned.skipped == ["jira-agent"]
    assert planned.skip_reasons == {"jira-agent": f"{target} does not exist"}
    notice = capsys.readouterr().out
    assert f"jira-agent skipped: {target} does not exist; copy {example} to it" in notice
    assert "agents/jira/config.yaml" not in notice.replace(target, "")


def test_the_skip_notice_names_the_repo_config_without_a_data_dir(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(run_all, "REPO_ROOT", tmp_path)
    monkeypatch.delenv("POLDER_JIRA_CONFIG", raising=False)

    planned = run_all.plan_services([("jira-agent", _agent_spec())], False)

    assert planned.skip_reasons == {"jira-agent": "agents/jira/config.yaml does not exist"}
    assert (
        "jira-agent skipped: agents/jira/config.yaml does not exist; copy "
        "agents/jira/config.example.yaml to it" in capsys.readouterr().out
    )


def test_the_log_dir_falls_back_to_the_data_dir_last(tmp_path):
    fallback = tmp_path / _AWKWARD / "logs" / "run-all"
    assert run_all.resolve_log_dir("", "", fallback) == (fallback, None)
    assert run_all.resolve_log_dir("", str(tmp_path / "cfg"), fallback) == (tmp_path / "cfg", None)
    assert run_all.resolve_log_dir(str(tmp_path / "cli"), "", fallback) == (tmp_path / "cli", None)


def test_with_a_data_dir_run_all_logs_into_it(data_dir, tmp_path, monkeypatch):
    monkeypatch.setattr(run_all, "run", lambda *a, **k: 0)
    monkeypatch.delenv("POLDER_PROFILE", raising=False)
    monkeypatch.setattr(
        sys,
        "argv",
        ["run-all.py", "--config", str(_inventory_file(tmp_path)), "--no-env-file", "--prod"],
    )

    assert run_all.entrypoint() == 0

    lines = [ln.split(" ", 1)[1] for ln in _read_log(data_dir / "logs" / "run-all")]
    assert lines[0].startswith("[run-all] run-all started (pid=")
    assert any(f"data directory: {data_dir}" in line for line in lines)


def test_run_all_creates_the_data_dir_folders(data_dir):
    run_all.apply_data_layout()
    for name in ("config", "models", "index", "db", "logs"):
        assert (data_dir / name).is_dir()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX modes")
def test_run_all_warns_about_a_models_dir_others_can_write(tmp_path, monkeypatch, capsys):
    shared = tmp_path / "shared models"
    shared.mkdir()
    shared.chmod(0o777)
    (tmp_path / "repo").mkdir()
    (tmp_path / "repo" / "polder.yaml").write_text(
        f"paths:\n  modelsDir: '{shared}'\n", encoding="utf-8"
    )
    monkeypatch.setenv("POLDER_ROOT", str(tmp_path / "repo"))
    monkeypatch.delenv("POLDER_CONFIG", raising=False)

    run_all.apply_data_layout()

    assert "writable by other users" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# Profile contract v2: the inference block, ctx_size, and --profile auto
# ---------------------------------------------------------------------------


def _inference_cmd(monkeypatch, tmp_path, profile, spec=None):
    monkeypatch.setattr(run_all, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(run_all, "find_llama_server", lambda: Path("/llama/llama-server"))
    monkeypatch.setattr(run_all, "ACTIVE_PROFILE", profile)
    (tmp_path / "models").mkdir(exist_ok=True)
    for name in ("Qwen3.5-4B-Q4_K_M.gguf", "bge-m3-f16.gguf"):
        (tmp_path / "models" / name).write_bytes(b"")
    spec = spec or dict(_shipped()["inference"])
    return run_all.resolve_command("inference", spec).cmd


def _flag_value(cmd: list[str], flag: str) -> str:
    assert cmd.count(flag) == 1, cmd
    return cmd[cmd.index(flag) + 1]


def test_the_shipped_inference_service_takes_model_and_context_from_the_profile():
    spec = _shipped()["inference"]

    assert spec["from_profile"] == "inference"
    assert spec["model"] == "models/Qwen3.5-4B-Q4_K_M.gguf"
    assert spec["ctx_size"] == 8192
    assert "--ctx-size" not in spec["extra_args"]
    assert "from_profile" not in _shipped()["embedding-shared"]


def test_without_a_profile_the_inference_server_keeps_todays_model_and_context(
    monkeypatch, tmp_path
):
    cmd = _inference_cmd(monkeypatch, tmp_path, None)

    assert _flag_value(cmd, "--model") == str(tmp_path / "models" / "Qwen3.5-4B-Q4_K_M.gguf")
    assert _flag_value(cmd, "--ctx-size") == "8192"
    assert cmd[cmd.index("--ctx-size") + 2] == "--n-predict"


def test_the_profile_inference_block_sets_model_and_context(monkeypatch, tmp_path):
    profile = _profile("serving", inference={"model": "bge-m3-f16", "ctx_size": 4096})

    cmd = _inference_cmd(monkeypatch, tmp_path, profile)

    assert _flag_value(cmd, "--model") == str(tmp_path / "models" / "bge-m3-f16.gguf")
    assert _flag_value(cmd, "--ctx-size") == "4096"


def test_a_profile_with_only_a_context_keeps_the_inventory_model(monkeypatch, tmp_path):
    cmd = _inference_cmd(monkeypatch, tmp_path, _profile("serving", inference={"ctx_size": 16384}))

    assert _flag_value(cmd, "--model").endswith("Qwen3.5-4B-Q4_K_M.gguf")
    assert _flag_value(cmd, "--ctx-size") == "16384"


def test_cpu_16gb_gives_exactly_todays_inference_command(monkeypatch, tmp_path):
    monkeypatch.setenv("POLDER_PROFILES_DIR", str(REPO_ROOT / "profiles"))
    shipped_profile = run_all.load_profile("cpu-16gb")
    without = _inference_cmd(monkeypatch, tmp_path, None)

    assert _inference_cmd(monkeypatch, tmp_path, shipped_profile) == without


@pytest.mark.parametrize("own", [["--ctx-size", "2048"], ["-c", "2048"], ["--ctx-size=2048"]])
def test_a_context_in_extra_args_wins(monkeypatch, tmp_path, own):
    spec = {**_shipped()["inference"], "extra_args": own}
    profile = _profile("serving", inference={"ctx_size": 4096})

    cmd = _inference_cmd(monkeypatch, tmp_path, profile, spec)

    assert "4096" not in cmd
    assert cmd[-len(own) :] == own


def test_an_unknown_inference_model_is_refused(monkeypatch, tmp_path):
    profile = _profile("serving", inference={"model": "no-such-model"})

    with pytest.raises(ValueError, match="no model named 'no-such-model'"):
        _inference_cmd(monkeypatch, tmp_path, profile)


def test_a_model_that_is_not_a_gguf_is_refused():
    with pytest.raises(ValueError, match="not a GGUF model"):
        run_all.llama_settings(
            {"model": "models/x.gguf", "from_profile": "inference"},
            _profile("serving", inference={"model": "qwen3-14b"}),
        )


@pytest.mark.parametrize("content", ["models: [unclosed\n", "- a\n", "models: 5\n"])
def test_a_damaged_models_inventory_is_refused_with_its_name(tmp_path, monkeypatch, content):
    inventory = tmp_path / "models.yaml"
    inventory.write_text(content, encoding="utf-8")
    monkeypatch.setattr(run_all, "MODELS_INVENTORY", inventory)
    spec = {"type": "llama-server", "model": "models/x.gguf", "from_profile": "inference"}
    profile = _profile("serving", inference={"model": "qwen3-14b"})

    with pytest.raises(ValueError, match=r"inference: cannot read models\.yaml"):
        run_all.validate_selection([("inference", spec)], profile)


def test_main_refuses_a_profile_with_an_unknown_inference_model(tmp_path, monkeypatch, capsys):
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    (profiles / "example-gpu.yaml").write_text(
        "profile:\n  id: example-gpu\n  role: serving\n  inference:\n    model: nope\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("POLDER_PROFILES_DIR", str(profiles))
    # main() exports the profile; setenv first so the test restores the variable.
    monkeypatch.setenv("POLDER_PROFILE", "")
    monkeypatch.delenv("POLDER_PROFILE")
    monkeypatch.setattr(run_all, "ACTIVE_PROFILE", None)
    monkeypatch.setattr(run_all, "run", lambda *a, **k: 0)
    monkeypatch.setattr(
        sys,
        "argv",
        ["run-all.py", "--profile", "example-gpu", "--only", "inference", "--no-env-file"],
    )

    assert run_all.main() == 1
    assert "inference: tools/models.yaml has no model named 'nope'" in capsys.readouterr().err


def test_list_names_the_profile_as_the_source_of_model_and_context(monkeypatch, capsys):
    profile = _profile("serving", inference={"model": "qwen3.5-4b-q4_k_m", "ctx_size": 4096})
    monkeypatch.setattr(run_all, "ACTIVE_PROFILE", profile)

    run_all.cmd_list(_shipped())

    out = capsys.readouterr().out
    assert re.search(
        r"inference .*Qwen3\.5-4B-Q4_K_M\.gguf  --ctx-size 4096  "
        r"\(model and ctx_size from profile inference\)",
        out,
    )


def _example_report(memory_gb: int):
    from polder_sdk.hardware import CpuInfo, HardwareReport, MemoryInfo

    return HardwareReport(
        os="linux",
        platform="Linux",
        arch="x86_64",
        cpu=CpuInfo(name="Example CPU"),
        memory=MemoryInfo(visible_bytes=memory_gb * 1024**3),
    )


def _auto_main(monkeypatch, tmp_path, report, extra=()):
    from polder_sdk import hardware

    profiles = tmp_path / "profiles"
    _write_profile(profiles, "example-serving")
    monkeypatch.setenv("POLDER_PROFILES_DIR", str(profiles))
    # main() exports the profile; setenv first so the test restores the variable.
    monkeypatch.setenv("POLDER_PROFILE", "")
    monkeypatch.delenv("POLDER_PROFILE")
    monkeypatch.setattr(run_all, "ACTIVE_PROFILE", None)
    monkeypatch.setattr(run_all, "run", lambda *a, **k: 0)
    monkeypatch.setattr(hardware, "detect_hardware", lambda **_k: report)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "run-all.py",
            "--profile",
            "auto",
            "--config",
            str(_inventory_file(tmp_path)),
            "--no-env-file",
            *extra,
        ],
    )
    return run_all.main()


def test_profile_auto_without_a_record_asks_for_setup(data_dir, tmp_path, monkeypatch, capsys):
    assert _auto_main(monkeypatch, tmp_path, _example_report(16)) == 1

    err = capsys.readouterr().err
    assert "--profile auto: no profile recorded in" in err
    assert "tools/setup.py --profile auto" in err


@pytest.mark.parametrize(("windows", "command"), [(False, "python3"), (True, "py -3")])
def test_profile_auto_without_a_record_names_the_setup_command_of_the_platform(
    data_dir, tmp_path, monkeypatch, capsys, windows, command
):
    monkeypatch.setattr(run_all, "IS_WINDOWS", windows)

    assert _auto_main(monkeypatch, tmp_path, _example_report(16)) == 1

    assert f"`{command} tools/setup.py --profile auto`" in capsys.readouterr().err


def test_profile_auto_uses_the_recorded_profile(data_dir, tmp_path, monkeypatch, capsys):
    from polder_sdk.profile import record_profile_state

    record_profile_state("example-serving", _example_report(16))

    assert _auto_main(monkeypatch, tmp_path, _example_report(16)) == 0

    captured = capsys.readouterr()
    assert "profile example-serving from" in captured.out
    assert "profile: example-serving (role=serving)" in captured.out
    assert "hardware changed" not in captured.err
    assert run_all.os.environ["POLDER_PROFILE"] == "example-serving"


def test_profile_auto_keeps_the_profile_when_the_hardware_changed(
    data_dir, tmp_path, monkeypatch, capsys
):
    from polder_sdk.profile import record_profile_state

    record_profile_state("example-serving", _example_report(16))

    assert _auto_main(monkeypatch, tmp_path, _example_report(64)) == 0

    captured = capsys.readouterr()
    assert "hardware changed since profile example-serving was chosen (memory 16 GB -> 64 GB)" in (
        captured.err
    )
    assert run_all.os.environ["POLDER_PROFILE"] == "example-serving"


def test_profile_auto_preflight_checks_the_cpu_brand_not_the_windows_family(
    data_dir, tmp_path, monkeypatch, capsys
):
    from polder_sdk import hardware
    from polder_sdk.profile import record_profile_state

    profiles = tmp_path / "profiles"
    profiles.mkdir()
    (profiles / "example-ryzen.yaml").write_text(
        "profile:\n  id: example-ryzen\n  role: serving\n"
        "  match:\n    cpu_contains: Ryzen AI Max\n",
        encoding="utf-8",
    )
    record_profile_state("example-ryzen", _example_report(64))
    monkeypatch.setattr(
        hardware, "cpu_name", lambda **_k: "AMD RYZEN AI MAX+ PRO 395 w/ Radeon 8060S"
    )
    monkeypatch.setenv("PROCESSOR_IDENTIFIER", "AMD64 Family 26 Model 112 Stepping 0, AuthenticAMD")

    assert _auto_main(monkeypatch, tmp_path, _example_report(64), extra=("--preflight",)) == 0

    captured = capsys.readouterr()
    assert "profile: example-ryzen (role=serving)" in captured.out
    assert "does not contain" not in captured.out + captured.err
