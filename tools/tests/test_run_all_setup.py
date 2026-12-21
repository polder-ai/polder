"""Tests for run-all's setup mode, setup jobs, reload, and the gateway's channel access (#48).

Offline: every service is a fake child process, the run file and the state file live in
temporary folders, and no job downloads anything.

    uv run pytest tools/tests/test_run_all_setup.py -q
"""

from __future__ import annotations

import itertools
import json
import signal
import subprocess
import sys
import types
from pathlib import Path
from typing import Any

import pytest

TOOLS_DIR = Path(__file__).resolve().parent.parent


def _load_run_all():
    if "run_all" in sys.modules:
        return sys.modules["run_all"]
    import importlib.util

    if str(TOOLS_DIR) not in sys.path:
        sys.path.insert(0, str(TOOLS_DIR))
    spec = importlib.util.spec_from_file_location("run_all", TOOLS_DIR / "run-all.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


run_all = _load_run_all()
_PIDS = itertools.count(7001)


class Child:
    """A Popen stand-in: records what it is asked and exits on a clean stop or a kill."""

    def __init__(self, cmd, events: list[tuple[str, str]], **kwargs: Any) -> None:
        self.cmd = cmd
        self.kwargs = kwargs
        self.pid = next(_PIDS)
        self.stdout = iter(())
        self.rc: int | None = None
        self.events = events
        self.name = cmd[0]

    def poll(self) -> int | None:
        return self.rc

    @property
    def returncode(self) -> int | None:
        return self.rc

    def wait(self, timeout: float | None = None) -> int:
        if self.rc is None:
            raise subprocess.TimeoutExpired(self.cmd, timeout or 0)
        return self.rc

    def send_signal(self, sig: int) -> None:
        self.events.append(("signal", self.name))
        self.rc = 0

    def terminate(self) -> None:
        self.events.append(("terminate", self.name))
        self.rc = 1

    def kill(self) -> None:
        self.events.append(("kill", self.name))
        self.rc = -9


@pytest.fixture
def children(monkeypatch):
    started: list[Child] = []
    events: list[tuple[str, str]] = []

    def fake_popen(cmd, **kwargs):
        child = Child(cmd, events, **kwargs)
        started.append(child)
        return child

    proxy = types.ModuleType("subprocess")
    proxy.__dict__.update(vars(subprocess))
    proxy.Popen = fake_popen  # type: ignore[attr-defined]
    monkeypatch.setattr(run_all, "subprocess", proxy)
    monkeypatch.setattr(run_all, "is_listening", lambda address, timeout_s=1.0: False)
    return started, events


@pytest.fixture(autouse=True)
def _restore_state(monkeypatch):
    saved = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
    monkeypatch.setattr(run_all, "ACTIVE_PROFILE", None)
    monkeypatch.delenv("POLDER_PROFILE", raising=False)
    monkeypatch.delenv("POLDER_CONTROL_URL", raising=False)
    monkeypatch.delenv("POLDER_CONTROL_TOKEN", raising=False)
    yield
    for sig, handler in saved.items():
        signal.signal(sig, handler)


def _spec(name: str, port: int | None = None, **extra: Any) -> tuple[str, dict[str, Any]]:
    spec: dict[str, Any] = {"type": "command", "argv": [name], **extra}
    if port is not None:
        spec["port"] = port
    return name, spec


GATEWAY = _spec("api", 3000, gateway=True, setup=True)
AUTO = ["run-all.py", "--profile", "auto", "--config"]


def _service(name: str) -> Any:
    resolved = run_all.ResolvedCommand(cmd=[name], cwd=TOOLS_DIR, env={"KEEP": "1"})
    return run_all.Service(name, resolved)


def _control(
    selected: list[tuple[str, dict[str, Any]]],
    *,
    setup_mode: bool = True,
    reselect: Any = None,
    run_file: Path | None = None,
) -> Any:
    runners = [_service(name) for name, _spec in selected]
    options = run_all.ControlOptions(
        setup_mode=setup_mode, reselect=reselect, step_s=0.1, run_file=run_file
    )
    return run_all.SupervisorControl(
        runners, selected, {}, options, grace_s=1.0, request_stop=lambda reason: None
    )


def _start_all(control: Any) -> None:
    for runner in control.runners:
        assert runner.start()


# ---------------------------------------------------------------------------
# Setup mode: which services start
# ---------------------------------------------------------------------------


def test_the_shipped_inventory_runs_only_the_gateway_for_setup():
    services = run_all.load_services(run_all.DEFAULT_CONFIG)

    setup = [name for name, spec in services.items() if spec.get("setup")]

    assert setup == ["api"]
    assert services["api"].get("gateway") is True


def _inventory(tmp_path: Path, *, setup: bool = True) -> Path:
    config = tmp_path / "inventory.yaml"
    flag = "    setup: true\n" if setup else ""
    config.write_text(
        "services:\n"
        "  inference:\n    type: command\n    argv: [x]\n    port: 3998\n"
        "  api:\n    type: command\n    argv: [x]\n    port: 3999\n    gateway: true\n" + flag,
        encoding="utf-8",
    )
    return config


def _no_state(monkeypatch, tmp_path: Path) -> Path:
    state = tmp_path / "state" / "state.json"
    monkeypatch.setattr(run_all, "state_file", lambda: state)
    return state


def test_without_a_recorded_profile_auto_starts_the_setup_services_only(
    tmp_path, monkeypatch, capsys
):
    config = _inventory(tmp_path)
    _no_state(monkeypatch, tmp_path)
    monkeypatch.setattr(run_all, "run", lambda *a, **k: pytest.fail("must not start"))
    monkeypatch.setattr(run_all, "is_listening", lambda address, timeout_s=1.0: False)
    monkeypatch.setattr(
        sys,
        "argv",
        [*AUTO, str(config), "--no-env-file", "--preflight"],
    )

    assert run_all.main() == 0

    output = capsys.readouterr()
    report = json.loads(output.out.strip().splitlines()[-1])
    assert [s["name"] for s in report["services"]] == ["api"]
    assert report["profile"] == ""
    assert "setup mode" in output.out + output.err


def test_setup_mode_reaches_run_with_the_setup_flag_and_a_reload(tmp_path, monkeypatch):
    config = _inventory(tmp_path)
    _no_state(monkeypatch, tmp_path)
    calls: list[tuple[Any, ...]] = []
    monkeypatch.setattr(run_all, "run", lambda *a, **k: calls.append((a, k)) or 0)
    monkeypatch.setattr(run_all, "load_section", lambda name, path=None: {})
    monkeypatch.setattr(
        sys,
        "argv",
        ["run-all.py", "--profile", "auto", "--config", str(config), "--no-env-file"],
    )
    monkeypatch.setattr(run_all, "start_file_log", lambda *a, **k: None)

    assert run_all.main() == 0

    (selected,), kwargs = calls[-1]
    assert [name for name, _spec in selected] == ["api"]
    control = kwargs["control"]
    assert control.setup_mode is True
    assert control.profile == ""
    assert callable(control.reselect)


def test_an_inventory_without_a_setup_service_still_needs_a_recorded_profile(
    tmp_path, monkeypatch, capsys
):
    config = _inventory(tmp_path, setup=False)
    _no_state(monkeypatch, tmp_path)
    monkeypatch.setattr(run_all, "run", lambda *a, **k: pytest.fail("must not start"))
    monkeypatch.setattr(sys, "argv", [*AUTO, str(config), "--no-env-file", "--preflight"])

    assert run_all.main() == 1
    err = capsys.readouterr().err
    assert "--profile auto: no profile recorded in" in err
    assert "tools/setup.py --profile auto" in err


@pytest.mark.parametrize(("windows", "command"), [(False, "python3"), (True, "py -3")])
def test_the_missing_setup_service_error_names_the_setup_command_of_the_platform(
    tmp_path, monkeypatch, capsys, windows, command
):
    config = _inventory(tmp_path, setup=False)
    _no_state(monkeypatch, tmp_path)
    monkeypatch.setattr(run_all, "IS_WINDOWS", windows)
    monkeypatch.setattr(sys, "argv", [*AUTO, str(config), "--no-env-file", "--preflight"])

    assert run_all.main() == 1
    assert f"`{command} tools/setup.py --profile auto`" in capsys.readouterr().err


def test_setup_mode_needs_a_setup_service_among_the_selected(tmp_path, monkeypatch, capsys):
    config = _inventory(tmp_path)
    _no_state(monkeypatch, tmp_path)
    monkeypatch.setattr(run_all, "run", lambda *a, **k: pytest.fail("must not start"))
    argv = [*AUTO, str(config), "--no-env-file", "--preflight", "--skip", "api"]
    monkeypatch.setattr(sys, "argv", argv)

    assert run_all.main() == 1
    assert "setup: true" in capsys.readouterr().err


def test_a_broken_state_file_is_still_an_error_not_setup_mode(tmp_path, monkeypatch, capsys):
    config = _inventory(tmp_path)
    state = _no_state(monkeypatch, tmp_path)
    state.parent.mkdir(parents=True)
    state.write_text("{broken", encoding="utf-8")
    monkeypatch.setattr(run_all, "run", lambda *a, **k: pytest.fail("must not start"))
    monkeypatch.setattr(
        sys,
        "argv",
        [*AUTO, str(config), "--no-env-file", "--preflight"],
    )

    assert run_all.main() == 1
    assert "not readable JSON" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# Status, jobs, and the gateway's environment
# ---------------------------------------------------------------------------


def test_status_names_the_mode_and_the_derived_setup_state(children, monkeypatch):
    seen: list[Path] = []
    monkeypatch.setattr(
        run_all.setup_jobs,
        "setup_status",
        lambda root, env, **kw: seen.append(root) or {"state": "models-missing"},
    )
    control = _control([GATEWAY])

    code, body = control.status()

    assert code == 200
    assert body["mode"] == "setup"
    assert body["setup"] == {"state": "models-missing"}
    assert seen == [run_all.REPO_ROOT]
    assert _control([GATEWAY], setup_mode=False).status()[1]["mode"] == "running"


def test_a_failing_setup_status_does_not_break_status(children, monkeypatch):
    def explode(root, env, **kw):
        raise RuntimeError("a detail that must not reach the client")

    monkeypatch.setattr(run_all.setup_jobs, "setup_status", explode)

    code, body = _control([GATEWAY]).status()

    assert code == 200
    assert body["setup"] == {"state": "unknown", "problem": "RuntimeError"}


def test_only_the_gateway_gets_the_channels_address_and_token(children, tmp_path, capsys):
    started, _events = children
    control = _control([_spec("inference", 8005), GATEWAY], run_file=tmp_path / "run.json")

    assert control.open() is True
    try:
        _start_all(control)
        token = control.channel.token
        port = control.channel.port
    finally:
        control.finish(run_all.StopReport())

    by_name = {child.name: child.kwargs["env"] for child in started}
    assert by_name["api"]["POLDER_CONTROL_URL"] == f"http://127.0.0.1:{port}"
    assert by_name["api"]["POLDER_CONTROL_TOKEN"] == token
    assert by_name["api"]["KEEP"] == "1"
    assert "POLDER_CONTROL_TOKEN" not in by_name["inference"]
    assert "POLDER_CONTROL_URL" not in by_name["inference"]
    output = capsys.readouterr()
    assert token not in output.out + output.err, "the token is never logged"


def test_main_drops_a_control_token_it_inherited(tmp_path, monkeypatch):
    config = _inventory(tmp_path)
    monkeypatch.setenv("POLDER_CONTROL_TOKEN", "inherited-from-somewhere")
    monkeypatch.setenv("POLDER_CONTROL_URL", "http://127.0.0.1:1")
    monkeypatch.setattr(run_all, "run", lambda *a, **k: pytest.fail("must not start"))
    monkeypatch.setattr(run_all, "is_listening", lambda address, timeout_s=1.0: False)
    monkeypatch.setattr(
        sys, "argv", ["run-all.py", "--config", str(config), "--no-env-file", "--preflight"]
    )

    assert run_all.main() == 0
    import os

    assert "POLDER_CONTROL_TOKEN" not in os.environ
    assert "POLDER_CONTROL_URL" not in os.environ


@pytest.fixture(autouse=True)
def recorded(monkeypatch, tmp_path) -> Path:
    """state.json in a temporary folder, with a recorded profile (the reload's pre-check)."""
    state = tmp_path / "recorded" / "state.json"
    state.parent.mkdir(parents=True)
    state.write_text(json.dumps({"profile": {"id": "cpu-16gb"}}), encoding="utf-8")
    monkeypatch.setattr(run_all, "state_file", lambda: state)
    return state


def test_an_invalid_job_is_a_bad_request(children):
    control = _control([GATEWAY])

    assert control.submit_job("format-disk", {})[0] == 400
    code, body = control.submit_job(
        "download-models", {"profile": "no-such-profile", "accept_licenses": []}
    )
    assert code == 400
    assert "no-such-profile" in body["error"]


def test_jobs_run_with_this_interpreter_and_the_installation_tools(children):
    control = _control([GATEWAY])

    plan = control.plan_job("download-models", {"profile": "cpu-16gb", "accept_licenses": []})

    assert plan.steps[0].argv[0] == sys.executable
    assert plan.steps[0].argv[1] == str(run_all.REPO_ROOT / "tools" / "download-models.py")


def test_the_role_of_a_shipped_profile_decides_the_model_jobs(children):
    control = _control([GATEWAY])
    ingest = [
        name for name in run_all.available_profiles() if run_all.load_profile(name).role == "ingest"
    ]
    if not ingest:
        pytest.skip("no ingest profile ships")

    code, body = control.submit_job(
        "download-models", {"profile": ingest[0], "accept_licenses": []}
    )

    assert code == 400
    assert body["error"] == "this profile only indexes; set it up with tools/setup.py"


def test_no_job_while_stopping(children):
    control = _control([GATEWAY])
    control.begin_stop()

    assert control.submit_job("hardware", {}) == (409, {"error": "Polder is stopping"})


def _models_present(monkeypatch, present: bool) -> list[str]:
    """Whether the recorded profile's models are on disk; the profiles asked, in order."""
    asked: list[str] = []

    def check(tools: Path, profile: str) -> bool:
        asked.append(profile)
        return present

    monkeypatch.setattr(run_all.setup_jobs, "installed_models_present", check)
    return asked


@pytest.mark.parametrize("kind", ["download-models", "import-pack"])
def test_model_jobs_run_only_in_setup_mode(children, kind, monkeypatch):
    _models_present(monkeypatch, True)
    control = _control([GATEWAY], setup_mode=False)
    control.jobs.submit = lambda *a: pytest.fail("must not start")  # type: ignore[method-assign]

    code, body = control.submit_job(kind, {"profile": "cpu-16gb"})

    assert code == 409
    assert "set up already" in body["error"]


@pytest.mark.parametrize("kind", ["download-models", "import-pack"])
def test_a_running_polder_installs_the_missing_models_of_the_recorded_profile(
    children, kind, monkeypatch
):
    # #422: an update gave the recorded profile (cpu-16gb here) a model that is not on disk.
    asked = _models_present(monkeypatch, False)
    control = _control([GATEWAY], setup_mode=False)
    plans: list[Any] = []

    def submit(k: str, args: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        plans.append(control.plan_job(k, args))  # planned for real, never started
        return 202, {"id": "0123456789abcdef", "kind": k, "state": "running"}

    control.jobs.submit = submit  # type: ignore[method-assign]
    args: dict[str, Any] = {"profile": "cpu-16gb"}
    if kind == "import-pack":
        args["path"] = str(Path(TOOLS_DIR.anchor) / "polder-models-cpu-16gb.zip")

    assert control.submit_job(kind, args)[0] == 202
    assert asked == ["cpu-16gb"]
    assert plans[0].reload_after is True, "the services start again with the new models"
    names = [step.name for step in plans[0].steps]
    assert names[-1] == "configs"
    assert "record" not in names, "the recorded profile keeps its `chosen` and its hardware"


@pytest.mark.parametrize("kind", ["download-models", "import-pack"])
def test_a_running_polder_installs_no_other_profile(children, kind, monkeypatch):
    _models_present(monkeypatch, False)
    control = _control([GATEWAY], setup_mode=False)
    control.jobs.submit = lambda *a: pytest.fail("must not start")  # type: ignore[method-assign]

    code, body = control.submit_job(kind, {"profile": "apple-silicon-32gb"})

    assert code == 409
    assert "missing models of the recorded profile (cpu-16gb)" in body["error"]


def test_a_running_polder_without_a_recorded_profile_installs_nothing(
    children, recorded, monkeypatch
):
    recorded.unlink()
    asked = _models_present(monkeypatch, False)
    control = _control([GATEWAY], setup_mode=False)
    control.jobs.submit = lambda *a: pytest.fail("must not start")  # type: ignore[method-assign]

    code, body = control.submit_job("download-models", {"profile": "cpu-16gb"})

    assert code == 409
    assert "set up already" in body["error"]
    assert asked == []


def test_model_jobs_in_setup_mode_leave_the_reload_to_the_wizard(children):
    control = _control([GATEWAY], setup_mode=True)

    plan = control.plan_job("download-models", {"profile": "cpu-16gb", "accept_licenses": []})

    assert plan.reload_after is False


@pytest.mark.parametrize("kind", ["hardware", "filesystem-root"])
def test_hardware_and_the_folder_stay_allowed_after_setup(children, kind):
    control = _control([GATEWAY], setup_mode=False)
    seen: list[str] = []
    control.jobs.submit = lambda k, a: seen.append(k) or (202, {})  # type: ignore[method-assign]

    assert control.submit_job(kind, {})[0] == 202
    assert seen == [kind]


@pytest.mark.parametrize("setup_mode", [True, False], ids=["setup", "running"])
def test_the_search_for_model_packs_is_allowed_in_setup_and_after(children, setup_mode):
    control = _control([GATEWAY], setup_mode=setup_mode)
    plans: list[Any] = []

    def submit(kind: str, args: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        # Planned for real (the shipped run-all.yaml), but never started.
        plans.append(control.plan_job(kind, args))
        return 202, {}

    control.jobs.submit = submit  # type: ignore[method-assign]

    assert control.submit_job("find-packs", {})[0] == 202
    assert [step.name for step in plans[0].steps] == ["find-packs"]


# ---------------------------------------------------------------------------
# Reload: from setup to the full selection, the gateway untouched
# ---------------------------------------------------------------------------


def _reload(control: Any) -> tuple[int, dict[str, Any], dict[str, Any]]:
    """POST /reload, then one pass of run()'s loop; (status, answer, the status `reload`)."""
    code, body = control.reload()
    control.handle_reload()
    return code, body, control.status()[1]["reload"]


def test_reload_answers_at_once_and_status_tells_how_it_went(children, monkeypatch):
    started, events = children
    monkeypatch.setattr(run_all.setup_jobs, "setup_status", lambda root, env, **kw: {})
    full = [_spec("inference", 8005), _spec("fusion", 8001), _spec("api", 3000, gateway=True)]
    control = _control([GATEWAY], reselect=lambda: ("cpu-16gb", full))
    _start_all(control)
    gateway_child = started[0]
    assert control.status()[1]["reload"] == {
        "state": "idle",
        "profile": None,
        "error": None,
        "started_at": None,
        "ended_at": None,
    }

    code, body = control.reload()

    assert (code, body) == (202, {"status": "reloading"})
    running = control.status()[1]["reload"]
    assert running["state"] == "running"
    assert running["started_at"]
    assert [r.name for r in control.runners] == ["api"], "nothing changed before the loop ran"
    assert control.reload()[0] == 409, "one reload at a time"

    control.handle_reload()

    status = control.status()[1]
    assert status["reload"]["state"] == "succeeded"
    assert status["reload"]["profile"] == "cpu-16gb"
    assert status["reload"]["error"] is None
    assert status["reload"]["ended_at"]
    assert [r.name for r in control.runners] == ["inference", "fusion", "api"]
    assert control.runners[2].proc is gateway_child, "the gateway keeps running"
    assert gateway_child.rc is None
    assert not [e for e in events if e[1] == "api"], "the gateway is never asked to stop"
    assert status["mode"] == "running"
    assert status["supervisor"]["profile"] == "cpu-16gb"
    assert [s["name"] for s in status["services"]] == ["inference", "fusion", "api"]


def test_reload_stops_every_other_service_first(children, monkeypatch):
    started, events = children
    monkeypatch.setattr(run_all.setup_jobs, "setup_status", lambda root, env, **kw: {})
    before = [_spec("fusion", 8001), GATEWAY]
    after = [_spec("fusion", 8001), _spec("rerank", 8004), _spec("api", 3000, gateway=True)]
    control = _control(before, reselect=lambda: ("cpu-16gb", after))
    _start_all(control)
    old_fusion = started[0]

    code, _body, state = _reload(control)

    assert (code, state["state"]) == (202, "succeeded")
    assert old_fusion.rc is not None, "the old fusion was stopped"
    assert [e[1] for e in events] == ["fusion"]
    assert [child.name for child in started] == ["fusion", "api", "fusion", "rerank"]


def test_reload_without_a_recorded_profile_is_refused_at_once(children, recorded):
    _started, events = children
    recorded.unlink()
    control = _control([_spec("helper", 9000), GATEWAY], reselect=lambda: pytest.fail("no"))
    _start_all(control)

    code, body = control.reload()

    assert code == 409
    assert "no profile is recorded" in body["error"]
    assert events == []
    assert control.status()[1]["reload"]["state"] == "idle"


def test_a_reload_that_fails_is_reported_and_changes_nothing(children, monkeypatch):
    _started, events = children
    monkeypatch.setattr(run_all.setup_jobs, "setup_status", lambda root, env, **kw: {})

    def broken():
        raise ValueError("run-all.yaml: inference: unknown key")

    control = _control([_spec("helper", 9000), GATEWAY], reselect=broken)
    _start_all(control)

    code, _body, state = _reload(control)

    assert code == 202
    assert state["state"] == "failed"
    assert "unknown key" in state["error"]
    assert state["profile"] is None
    assert events == []
    assert [r.name for r in control.runners] == ["helper", "api"]
    assert control.mode == "setup"


def test_the_computer_test_runs_only_in_setup_mode(children):
    control = _control([GATEWAY], setup_mode=False)
    control.jobs.submit = lambda *a: pytest.fail("must not start")  # type: ignore[method-assign]

    code, body = control.submit_job("benchmark", {})

    assert code == 409
    assert "only during setup" in body["error"]


def test_reload_runs_only_in_setup_mode(children):
    control = _control([GATEWAY], setup_mode=False, reselect=lambda: pytest.fail("no"))

    code, body = control.reload()

    assert code == 409
    assert "set up already" in body["error"]


def test_after_the_missing_models_run_all_reloads_in_running_mode(children, monkeypatch):
    # #422: the job's reload hook, then one pass of run()'s loop.
    started, events = children
    monkeypatch.setattr(run_all.setup_jobs, "setup_status", lambda root, env, **kw: {})
    full = [_spec("inference", 8005), _spec("fusion", 8001), _spec("api", 3000, gateway=True)]
    control = _control(full, setup_mode=False, reselect=lambda: ("cpu-16gb", full))
    _start_all(control)
    old_inference, _old_fusion, gateway_child = started
    assert control.reload()[0] == 409, "POST /reload itself stays setup only"

    control.reload_after_repair()

    assert control.status()[1]["reload"]["state"] == "running"
    assert control.submit_job("hardware", {})[0] == 409, "no job while the services restart"
    control.handle_reload()
    status = control.status()[1]
    assert status["reload"]["state"] == "succeeded"
    assert status["reload"]["profile"] == "cpu-16gb"
    assert status["mode"] == "running"
    assert old_inference.rc is not None, "the inference server without its model was stopped"
    assert [child.name for child in started[3:]] == ["inference", "fusion"]
    assert gateway_child.rc is None, "the gateway keeps running"
    assert not [e for e in events if e[1] == "api"]


def test_the_reload_hook_refuses_while_stopping(children):
    control = _control([GATEWAY], setup_mode=False, reselect=lambda: pytest.fail("no"))
    control.begin_stop()

    with pytest.raises(RuntimeError, match="stopping"):
        control.reload_after_repair()
    assert control.status()[1]["reload"]["state"] == "idle"


def test_the_reload_hook_refuses_while_an_index_run_is_active(children):
    # A reload stops every index run: a repair must not kill indexing; the job fails with
    # RELOAD_FAILED and asks for a restart instead.
    started, events = children
    control = _control([GATEWAY], setup_mode=False, reselect=lambda: pytest.fail("no"))
    run = _service("pipeline")
    assert run.start()
    control.index_runs["agent"] = run

    with pytest.raises(RuntimeError, match="index run is active"):
        control.reload_after_repair()

    assert control.status()[1]["reload"]["state"] == "idle"
    assert run.running, "the index run was not stopped"
    assert events == []
    control.handle_reload()  # nothing was requested
    assert run.running

    started[-1].rc = 0  # the run finished: the hook may ask for the reload now
    control.reload_after_repair()
    assert control.status()[1]["reload"]["state"] == "running"


def test_reload_is_refused_while_a_setup_job_runs(children, monkeypatch):
    control = _control([GATEWAY], reselect=lambda: pytest.fail("must not reselect"))
    monkeypatch.setattr(type(control.jobs), "busy", property(lambda self: True))

    code, body = control.reload()

    assert code == 409
    assert "setup job" in body["error"]


def test_reload_is_refused_while_stopping(children):
    control = _control([GATEWAY], reselect=lambda: pytest.fail("must not reselect"))
    control.begin_stop()

    assert control.reload() == (409, {"error": "Polder is stopping"})


def test_a_reload_rewrites_run_json_with_the_new_profile(children, tmp_path, monkeypatch):
    started, _events = children
    monkeypatch.setattr(run_all.setup_jobs, "setup_status", lambda root, env, **kw: {})
    monkeypatch.setattr(run_all, "load_section", lambda name, path=None: {})
    run_file = tmp_path / "run.json"
    full = [_spec("fusion", 8001), _spec("api", 3000, gateway=True)]
    control = _control(
        [_spec("helper", 9000, setup=True)], reselect=lambda: ("cpu-16gb", full), run_file=run_file
    )
    control.options.launch_id = "ab" * 16
    assert control.open() is True
    try:
        _start_all(control)
        before = json.loads(run_file.read_text(encoding="utf-8"))
        assert _reload(control)[2]["state"] == "succeeded"
        after = json.loads(run_file.read_text(encoding="utf-8"))
        token = control.channel.token
    finally:
        control.finish(run_all.StopReport())

    assert before["profile"] == ""
    assert after["profile"] == "cpu-16gb"
    assert after["gateway_url"] == "http://127.0.0.1:3000/"
    for key in ("token", "port", "launch_id", "pid", "started_at"):
        assert after[key] == before[key], key
    env = {child.name: child.kwargs["env"] for child in started}
    assert env["api"]["POLDER_CONTROL_TOKEN"] == token, "a new gateway gets the channel"
    assert "POLDER_CONTROL_TOKEN" not in env["fusion"]


# ---------------------------------------------------------------------------
# The whole way through run() and the channel
# ---------------------------------------------------------------------------


def _call(info: dict[str, Any], method: str, path: str) -> tuple[int, dict[str, Any]]:
    import http.client

    connection = http.client.HTTPConnection("127.0.0.1", info["port"], timeout=30)
    connection.request(
        method,
        path,
        body=b"" if method == "POST" else None,
        headers={"Authorization": f"Bearer {info['token']}"},
    )
    response = connection.getresponse()
    body = json.loads(response.read() or b"{}")
    connection.close()
    return response.status, body


def test_run_in_setup_mode_reloads_into_the_full_selection(children, tmp_path, monkeypatch):
    import threading
    import time

    started, _events = children
    monkeypatch.setattr(run_all.setup_jobs, "setup_status", lambda root, env, **kw: {})

    def killpg(pgid: int, sig: int) -> None:  # POSIX: the fake children's "groups"
        for child in started:
            if child.pid == pgid:
                child.send_signal(sig)

    monkeypatch.setattr(run_all.os, "killpg", killpg, raising=False)
    run_file = tmp_path / "run.json"
    full = [_spec("inference", 8005), _spec("api", 3000, gateway=True)]
    options = run_all.ControlOptions(
        detached=True,
        step_s=0.1,
        run_file=run_file,
        setup_mode=True,
        reselect=lambda: ("cpu-16gb", full),
    )
    seen: dict[str, Any] = {}

    def client() -> None:
        try:
            deadline = time.monotonic() + 20
            while not run_file.exists():
                assert time.monotonic() < deadline, "run.json did not appear"
                time.sleep(0.02)
            info = json.loads(run_file.read_text(encoding="utf-8"))
            seen["before"] = _call(info, "GET", "/status")
            seen["reload"] = _call(info, "POST", "/reload")
            while True:
                after = _call(info, "GET", "/status")
                if after[1]["reload"]["state"] not in ("idle", "running"):
                    break
                assert time.monotonic() < deadline + 20, "the reload did not finish"
                time.sleep(0.05)
            seen["after"] = after
            seen["stop"] = _call(info, "POST", "/stop")
        except Exception as exc:  # surfaced below; stop run() so the test cannot hang
            seen["error"] = exc
            handler = signal.getsignal(signal.SIGINT)
            if callable(handler):
                handler(signal.SIGINT, None)

    thread = threading.Thread(target=client, daemon=True)
    thread.start()
    rc = run_all.run([GATEWAY], shutdown_grace_s=2.0, use_job=False, control=options)
    thread.join(30)

    assert "error" not in seen, seen.get("error")
    assert rc == 0
    assert seen["before"][1]["mode"] == "setup"
    assert [s["name"] for s in seen["before"][1]["services"]] == ["api"]
    assert seen["reload"] == (202, {"status": "reloading"})
    assert seen["after"][1]["reload"]["state"] == "succeeded"
    assert seen["after"][1]["mode"] == "running"
    assert [s["name"] for s in seen["after"][1]["services"]] == ["inference", "api"]
    assert [child.name for child in started] == ["api", "inference"]
    assert seen["stop"][1]["report"]["clean"] == ["api", "inference"]
