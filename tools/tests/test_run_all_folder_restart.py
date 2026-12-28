"""Tests for the documents folder change after setup: run-all restarts the agent first (#224).

A `filesystem-root` job rewrites the filesystem agent's config. In running mode run-all then
restarts the services whose `requires_config` names that config, on its main thread and through
the stop protocol, and refuses `/index` until that is done: an index run must never reach the
agent that still has the previous folder, nor an index run of that folder that still goes on.

Offline: the services are the fake children of test_run_all_setup.py, the job's step is a fake
process that prints what the real step prints, and nothing listens on a port.

    uv run pytest tools/tests/test_run_all_folder_restart.py -q
"""

from __future__ import annotations

import importlib.util
import sys
import time
from pathlib import Path
from typing import Any

import pytest

TOOLS_DIR = Path(__file__).resolve().parent.parent


def _load_setup_tests() -> Any:
    """test_run_all_setup.py (its fake children), loaded once by path (--import-mode=importlib)."""
    name = "run_all_setup_fakes"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(
        name, Path(__file__).with_name("test_run_all_setup.py")
    )
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


_fakes = _load_setup_tests()
run_all = _fakes.run_all
setup_jobs = run_all.setup_jobs
children = _fakes.children  # the fixture: every service is a fake child process
_service = _fakes._service

AGENT = "filesystem-agent"
CONFIG = "agents/filesystem/config.yaml"
KEY_ENV = "POLDER_FILESYSTEM_API_KEY"
INDEX = {
    "run_path": "/v1/admin/run",
    "api_key_env": KEY_ENV,
    "pipeline": "polder-filesystem-pipeline",
}
REFUSED = (409, {"error": "the documents folder is changing; index once that is done"})


def _agent_spec(**extra: Any) -> tuple[str, dict[str, Any]]:
    spec = {"type": "command", "argv": [AGENT], "port": 7777, "requires_config": CONFIG}
    return AGENT, {**spec, "index": INDEX, **extra}


OTHER = (
    "confluence-agent",
    {
        "type": "command",
        "argv": ["confluence-agent"],
        "port": 8888,
        "requires_config": "agents/confluence/config.yaml",
    },
)
GATEWAY = ("api", {"type": "command", "argv": ["api"], "port": 3000, "gateway": True})


class StepProc:
    """The job step's process: prints ``lines`` and exits with ``rc``."""

    def __init__(self, lines: list[str], rc: int) -> None:
        self.stdout = iter(f"{line}\n" for line in lines)
        self.rc = rc
        self.pid = 4242

    def poll(self) -> int:
        return self.rc

    def wait(self, timeout: float | None = None) -> int:
        return self.rc

    def kill(self) -> None:
        pass


def _step(lines: list[str], rc: int = 0) -> Any:
    steps: list[list[str]] = []

    def popen(argv: list[str], **kwargs: Any) -> StepProc:
        steps.append(argv)
        return StepProc(lines, rc)

    popen.steps = steps  # type: ignore[attr-defined]
    return popen


SAVED = ['{"result": {"config": "/data/config/agents/filesystem/config.yaml", "root": "/docs"}}']


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    """The index marker in a temporary folder; no inherited agent key."""
    marker = tmp_path / "data" / "index-state.json"
    monkeypatch.setattr(run_all, "index_state_file", lambda env=None, root=None: marker)
    monkeypatch.delenv(KEY_ENV, raising=False)


def _control(selected, *, setup_mode: bool = False) -> Any:
    runners = [_service(name) for name, _spec in selected]
    options = run_all.ControlOptions(setup_mode=setup_mode, step_s=0.1)
    control = run_all.SupervisorControl(
        runners, selected, {}, options, grace_s=1.0, request_stop=lambda reason: None
    )
    for runner in control.runners:
        assert runner.start()
    return control


def _submit(control: Any, folder: Path, step: Any) -> str:
    control.jobs._popen = step
    code, body = control.submit_job("filesystem-root", {"path": str(folder)})
    assert code == 202, body
    return str(body["id"])


def _job(control: Any, job_id: str) -> dict[str, Any]:
    code, body = control.job(job_id)
    assert code == 200
    return body


def _wait_for_restart_step(control: Any, job_id: str) -> None:
    deadline = time.monotonic() + 20
    while (_job(control, job_id).get("progress") or {}).get("step") != "restart":
        assert _job(control, job_id)["state"] == "running", _job(control, job_id)
        assert time.monotonic() < deadline, "the job never asked for the restart"
        time.sleep(0.01)


def _wait_done(control: Any, job_id: str) -> dict[str, Any]:
    deadline = time.monotonic() + 20
    while (job := _job(control, job_id))["state"] == "running":
        assert time.monotonic() < deadline, f"the job still runs: {job}"
        time.sleep(0.01)
    return job


def _record_posts(monkeypatch, control: Any) -> list[tuple[str, Any]]:
    """Every POST to an agent, with the agent process that ran at that moment."""
    posts: list[tuple[str, Any]] = []

    def post(url: str, headers: dict[str, str], timeout_s: float = 5.0):
        agent = next(r for r in control.runners if r.name == AGENT)
        posts.append((url, agent.proc))
        return 202, {"status": "started"}

    monkeypatch.setattr(run_all, "_post_loopback", post)
    return posts


def test_the_folder_job_restarts_what_the_shipped_inventory_has_read_that_config():
    shipped = run_all.load_services(run_all.DEFAULT_CONFIG)
    readers = [n for n, s in shipped.items() if s.get("requires_config") == CONFIG]
    context = setup_jobs.JobContext(
        root=run_all.REPO_ROOT, python=(sys.executable,), profiles=list, role=str
    )

    plan = setup_jobs.plan_job("filesystem-root", {"path": str(TOOLS_DIR)}, context)

    assert plan.restart_services_for == CONFIG
    assert readers == [AGENT]


def test_a_folder_change_restarts_the_agent_before_index_can_reach_it(
    children, monkeypatch, tmp_path
):
    started, events = children
    monkeypatch.setenv(KEY_ENV, "k-test")
    control = _control([OTHER, _agent_spec(), GATEWAY])
    agent_a = control.runners[1].proc
    other = control.runners[0].proc
    posts = _record_posts(monkeypatch, control)

    job_id = _submit(control, tmp_path, _step(SAVED))
    _wait_for_restart_step(control, job_id)

    assert control.index() == REFUSED, "no index run while the folder changes"
    assert posts == []
    assert agent_a.rc is None, "nothing stops before the supervisor loop runs"

    control.handle_restart()  # run()'s loop, on its main thread
    job = _wait_done(control, job_id)

    assert job["state"] == "succeeded", job
    assert job["result"]["restarted"] == [AGENT]
    assert job["result"]["root"] == "/docs"
    assert job["progress"]["step"] == "restart"
    assert (job["progress"]["step_index"], job["progress"]["steps"]) == (2, 2)
    agent_b = control.runners[1].proc
    assert agent_a.rc is not None, "the agent with the previous folder was stopped"
    assert agent_b is not agent_a
    assert agent_b.rc is None
    assert agent_b is started[-1]
    assert [name for _what, name in events] == [AGENT], "only the agent that reads the config"
    assert other.rc is None
    assert control.runners[0].proc is other
    assert control.runners[2].proc.rc is None, "the gateway keeps running"

    code, body = control.index()

    assert code == 202, body
    assert posts == [("http://127.0.0.1:7777/v1/admin/run", agent_b)], "only the new agent is asked"


def test_the_index_run_of_the_previous_folder_is_stopped(children, monkeypatch, tmp_path):
    started, events = children

    def fake_resolve(name, spec):
        return run_all.ResolvedCommand(cmd=["pipeline"], cwd=TOOLS_DIR, env=spec["env"])

    monkeypatch.setattr(run_all, "_resolve_uv", fake_resolve)
    control = _control([_agent_spec(), GATEWAY])
    assert control.index()[1]["results"][0]["status"] == "started"
    old_run = started[-1]
    assert control.index()[1]["results"][0]["status"] == "already-running"

    job_id = _submit(control, tmp_path, _step(SAVED))
    _wait_for_restart_step(control, job_id)
    control.handle_restart()
    assert _wait_done(control, job_id)["state"] == "succeeded"

    assert old_run.rc is not None, "the index run of the previous folder was stopped"
    assert [name for _what, name in events] == ["pipeline", AGENT], "the index run stops first"
    code, body = control.index()
    assert code == 202
    assert body["results"][0]["status"] == "started"
    assert started[-1] is not old_run
    assert started[-1].rc is None
    assert [entry["state"] for entry in control.status()[1]["index"]] == ["running"]


def test_a_config_edited_by_hand_restarts_nothing(children, monkeypatch, tmp_path):
    _started, events = children
    monkeypatch.setenv(KEY_ENV, "k-test")
    control = _control([_agent_spec(), GATEWAY])
    agent = control.runners[0].proc
    refusal = '{"error": "agents/filesystem/config.yaml was changed by hand, so setup leaves it"}'

    job = _wait_done(control, _submit(control, tmp_path, _step([refusal], rc=1)))
    control.handle_restart()

    assert job["state"] == "failed"
    assert "changed by hand" in job["error"]
    assert job["progress"]["step"] == "filesystem-root"
    assert events == []
    assert control.runners[0].proc is agent
    assert agent.rc is None


def test_in_setup_mode_nothing_is_restarted(children, tmp_path):
    _started, events = children
    control = _control([GATEWAY], setup_mode=True)

    job = _wait_done(control, _submit(control, tmp_path, _step(SAVED)))

    assert job["state"] == "succeeded", job
    assert job["result"]["restarted"] == []
    assert events == []


def test_a_restart_that_does_not_happen_in_time_fails_the_job(children, monkeypatch, tmp_path):
    _started, events = children
    control = _control([_agent_spec(), GATEWAY])
    agent = control.runners[0].proc
    monkeypatch.setattr(control, "_restart_wait_s", lambda: 0.05)

    job = _wait_done(control, _submit(control, tmp_path, _step(SAVED)))

    assert job["state"] == "failed"
    assert job["error"] == (
        "The folder is saved, but the documents agent did not restart: restart Polder."
    )
    assert job["result"] is None
    control.handle_restart()  # too late: the request was withdrawn
    assert events == []
    assert control.runners[0].proc is agent


def test_a_stop_ends_a_restart_that_waits(children, tmp_path):
    _started, events = children
    control = _control([_agent_spec(), GATEWAY])
    job_id = _submit(control, tmp_path, _step(SAVED))
    _wait_for_restart_step(control, job_id)

    control.begin_stop()

    job = _wait_done(control, job_id)
    assert job["state"] == "failed"
    assert "restart Polder" in job["error"]
    control.handle_restart()
    assert events == []


STILL_OLD = (
    409,
    {"error": "the documents agent may still read the previous folder: restart Polder"},
)


def _supervised(control: Any) -> Any:
    """The agent with the shipped policy (`restart: on-failure`), as run-all plans it."""
    agent = next(r for r in control.runners if r.name == AGENT)
    agent.policy = run_all.parse_restart_policy(AGENT, {"restart": "on-failure"})
    agent.budget = run_all.RestartBudget(agent.policy, time.monotonic)
    return agent


def _change_folder(control: Any, folder: Path) -> dict[str, Any]:
    """A folder job through its restart step, with run()'s loop doing the restart."""
    job_id = _submit(control, folder, _step(SAVED))
    _wait_for_restart_step(control, job_id)
    control.handle_restart()
    return _wait_done(control, job_id)


def test_a_port_still_taken_leaves_the_agent_down_and_index_refused(
    children, monkeypatch, tmp_path
):
    started, _events = children
    monkeypatch.setenv(KEY_ENV, "k-test")
    control = _control([_agent_spec(), GATEWAY])
    agent = _supervised(control)
    old = agent.proc
    posts = _record_posts(monkeypatch, control)
    monkeypatch.setattr(run_all, "is_listening", lambda address, timeout_s=1.0: True)
    control.grace_s = 0.2
    count = len(started)

    job = _change_folder(control, tmp_path)

    assert job["state"] == "failed"
    assert "restart Polder" in job["error"]
    assert old.rc is not None
    assert len(started) == count, "nothing starts while the old process may hold the port"
    assert agent.proc is None
    assert agent.restart_at is None, "no backoff start: it stays down until Polder restarts"
    assert agent.gave_up
    assert control.index() == STILL_OLD
    assert posts == []

    # No backoff start next to a process that may still hold the port with the old folder.
    run_all.supervise_tick(control.runners, lambda: False, clock=lambda: time.monotonic() + 3600)
    assert len(started) == count
    assert control.index() == STILL_OLD


def test_a_failed_start_also_refuses_index(children, monkeypatch, tmp_path):
    monkeypatch.setenv(KEY_ENV, "k-test")
    control = _control([_agent_spec(), GATEWAY])
    agent = _supervised(control)
    posts = _record_posts(monkeypatch, control)
    monkeypatch.setattr(agent, "start", lambda: False)

    job = _change_folder(control, tmp_path)

    assert job["state"] == "failed"
    assert agent.restart_at is not None
    assert control.index() == STILL_OLD

    # The backoff starts it; that alone does not lift the refusal, a clean restart does.
    monkeypatch.delattr(agent, "start")  # the class's start() again
    for later in (3600, 7200):  # the stub left the stopped process: one tick notes its exit
        run_all.supervise_tick(
            control.runners, lambda: False, clock=lambda later=later: time.monotonic() + later
        )
    assert agent.running
    assert control.index() == STILL_OLD, "a start by the backoff alone does not lift the refusal"
    assert _change_folder(control, tmp_path)["state"] == "succeeded"
    code, _body = control.index()
    assert code == 202
    assert posts == [("http://127.0.0.1:7777/v1/admin/run", agent.proc)]


def test_no_start_once_a_stop_began_during_the_restart(children, monkeypatch, tmp_path):
    started, _events = children
    control = _control([_agent_spec(), GATEWAY])
    count = len(started)

    def stop_begins(runners):
        with control._lock:  # as a stop request does, while the restart waits for the port
            control._stopping = True
        return []

    monkeypatch.setattr(control, "_wait_for_free_ports", stop_begins)

    job = _change_folder(control, tmp_path)

    assert job["state"] == "failed"
    assert len(started) == count, "a stop is under way: nothing is started"


def test_an_index_run_started_during_the_restart_is_kept(children, monkeypatch, tmp_path):
    started, _events = children

    def fake_resolve(name, spec):
        return run_all.ResolvedCommand(cmd=["pipeline"], cwd=TOOLS_DIR, env=spec["env"])

    monkeypatch.setattr(run_all, "_resolve_uv", fake_resolve)
    control = _control([_agent_spec(), GATEWAY])
    assert control.index()[0] == 202
    old_run = control.index_runs[AGENT]
    newer = _service("pipeline")

    def meanwhile(runners):  # an index run that got in while the restart waited for the port
        assert newer.start()
        with control._lock:
            control.index_runs[AGENT] = newer
        return []

    monkeypatch.setattr(control, "_wait_for_free_ports", meanwhile)

    assert _change_folder(control, tmp_path)["state"] == "succeeded"

    assert old_run.proc.rc is not None, "the index run of the previous folder was stopped"
    assert control.index_runs.get(AGENT) is newer, "only the run it stopped is forgotten"
    assert started[-1].rc is None


def test_index_waits_for_a_restart_the_loop_took_even_after_the_job_gave_up(
    children, monkeypatch, tmp_path
):
    import threading

    monkeypatch.setenv(KEY_ENV, "k-test")
    control = _control([_agent_spec(), GATEWAY])
    posts = _record_posts(monkeypatch, control)
    monkeypatch.setattr(control, "_restart_wait_s", lambda: 0.2)
    release = threading.Event()
    real_restart = control._restart

    def slow_restart(config):
        assert release.wait(20)
        return real_restart(config)

    monkeypatch.setattr(control, "_restart", slow_restart)
    job_id = _submit(control, tmp_path, _step(SAVED))
    _wait_for_restart_step(control, job_id)
    loop = threading.Thread(target=control.handle_restart, daemon=True)
    loop.start()  # run()'s loop takes the request, then works longer than the job waits

    job = _wait_done(control, job_id)
    assert job["state"] == "failed"
    assert control.jobs.running_kind() is None

    assert control.index() == REFUSED, "the restart still runs"
    assert posts == []
    release.set()
    loop.join(20)
    assert control.index()[0] == 202
    assert posts == [("http://127.0.0.1:7777/v1/admin/run", control.runners[0].proc)]
