"""Tests for run-all's control channel, stop protocol, index trigger, and preflight (ADR 0015).

Offline: every child process is a fake, the run file lives in a temporary folder, and the agent
that `index` calls is a stub HTTP server on 127.0.0.1.

    uv run pytest tools/tests/test_run_all_control.py -q
"""

from __future__ import annotations

import http.client
import http.server
import itertools
import json
import os
import signal
import stat
import subprocess
import sys
import threading
import time
import types
from collections.abc import Callable
from pathlib import Path
from typing import Any, ClassVar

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
posix_only = pytest.mark.skipif(os.name == "nt", reason="POSIX signals and process groups")

_PIDS = itertools.count(5001)


class Child:
    """A Popen stand-in that records the signals it gets and exits on the ones it honors."""

    def __init__(self, cmd, events: list[tuple[str, str, int]], honors=(signal.SIGTERM,), **kw):
        self.cmd = cmd
        self.kwargs = kw
        self.pid = next(_PIDS)
        self.stdout = iter(())
        self.rc: int | None = None
        self.events = events
        self.honors = honors
        self.name = ""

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
        self.events.append(("signal", self.name, int(sig)))
        if sig in self.honors:
            self.rc = 0

    def terminate(self) -> None:
        self.events.append(("terminate", self.name, 0))
        self.rc = 1

    def kill(self) -> None:
        self.events.append(("kill", self.name, 0))
        self.rc = -9


@pytest.fixture
def children(monkeypatch):
    """Patch Popen; returns (started children, event log). A child's name is its argv[0]."""
    started: list[Child] = []
    events: list[tuple[str, str, int]] = []
    honors: dict[str, tuple[int, ...]] = {}

    def fake_popen(cmd, **kwargs):
        child = Child(cmd, events, honors.get(cmd[0], (signal.SIGTERM,)), **kwargs)
        child.name = cmd[0]
        started.append(child)
        return child

    # run-all gets its own copy of the module. Patching the real `subprocess.Popen` would also
    # hit everything else in the process, such as `icacls` in `polder_sdk.runfile` on Windows.
    proxy = types.ModuleType("subprocess")
    proxy.__dict__.update(vars(subprocess))
    proxy.Popen = fake_popen  # type: ignore[attr-defined]
    monkeypatch.setattr(run_all, "subprocess", proxy)
    return started, events, honors


@pytest.fixture(autouse=True)
def _restore_signals_and_state():
    saved = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
    run_all._stop_reason = ""
    yield
    for sig, handler in saved.items():
        signal.signal(sig, handler)
    run_all._stop_reason = ""


def _spec(name: str, port: int | None = None, **extra: Any) -> tuple[str, dict[str, Any]]:
    spec: dict[str, Any] = {"type": "command", "argv": [name], **extra}
    if port is not None:
        spec["port"] = port
    return name, spec


def _free_ports(monkeypatch):
    monkeypatch.setattr(run_all, "is_listening", lambda address, timeout_s=1.0: False)


def _wait_for(path: Path, timeout_s: float = 10.0) -> None:
    deadline = time.monotonic() + timeout_s
    while not path.exists():
        if time.monotonic() > deadline:
            raise AssertionError(f"{path} did not appear")
        time.sleep(0.02)


def _wait_for_children(started: list[Any], count: int, timeout_s: float = 10.0) -> None:
    deadline = time.monotonic() + timeout_s
    while len(started) < count:
        if time.monotonic() > deadline:
            raise AssertionError(f"{len(started)} of {count} services started")
        time.sleep(0.02)


def _call(info: dict[str, Any], method: str, path: str) -> tuple[int, dict[str, Any]]:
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


def _status_once_running(info: dict[str, Any], timeout_s: float = 10.0):
    """`GET /status`, once every service runs: the channel opens before the first one starts.

    Returns the last answer after `timeout_s`, so a service that never runs fails the test.
    """
    deadline = time.monotonic() + timeout_s
    while True:
        code, status = _call(info, "GET", "/status")
        running = all(s["state"] == "running" for s in status.get("services", []))
        if running or time.monotonic() > deadline:
            return code, status
        time.sleep(0.02)


def _in_background(
    fn, on_error: Callable[[], None] | None = None
) -> tuple[threading.Thread, dict[str, Any]]:
    """Run `fn` in a thread. A failure is stored for `_joined`; `on_error` runs after it."""
    result: dict[str, Any] = {}

    def target():
        try:
            result["value"] = fn()
        except Exception as exc:  # surfaced by the test
            result["error"] = exc
            if on_error is not None:
                on_error()

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    return thread, result


def _joined(thread: threading.Thread, result: dict[str, Any], timeout_s: float = 30) -> Any:
    """Wait for a background thread; re-raise what it raised, else return its value."""
    thread.join(timeout_s)
    assert not thread.is_alive(), "the background thread did not finish"
    if "error" in result:
        raise result["error"]
    return result["value"]


def _interrupt_run_all() -> None:
    """Ask the running run-all to stop, as Ctrl+C does, unless it has not installed its handler."""
    handler = signal.getsignal(signal.SIGINT)
    if callable(handler) and handler is not signal.default_int_handler:
        handler(signal.SIGINT, None)


def _stop_when_ready(run_file: Path, also: Any = None, timeout_s: float = 10.0):
    """A background job that stops run-all through its channel once the run file appears.

    When the channel does not open (or the stop fails), the job interrupts run-all itself, so the
    test fails within about `timeout_s` instead of hanging.
    """

    def go():
        try:
            _wait_for(run_file, timeout_s)
            info = json.loads(run_file.read_text(encoding="utf-8"))
            seen = {"mode": stat.S_IMODE(run_file.stat().st_mode), "info": info}
            if also is not None:
                seen["also"] = also(info)
            seen["stop"] = _call(info, "POST", "/stop")
            return seen
        except Exception:
            _interrupt_run_all()
            raise

    return go


# ---------------------------------------------------------------------------
# The whole lifecycle through the channel
# ---------------------------------------------------------------------------


@posix_only
def test_a_stop_through_the_channel_asks_in_reverse_order_and_cleans_up(
    tmp_path, monkeypatch, children
):
    _free_ports(monkeypatch)
    started, events, _honors = children
    run_file = tmp_path / "state" / "run.json"
    options = run_all.ControlOptions(
        profile="cpu-16gb", gateway_url="http://127.0.0.1:3000/", step_s=0.2, run_file=run_file
    )
    thread, result = _in_background(_stop_when_ready(run_file, also=_status_once_running))

    rc = run_all.run(
        [_spec("inference", 8005), _spec("fusion", 8001), _spec("api", 3000, gateway=True)],
        shutdown_grace_s=5.0,
        control=options,
    )
    _joined(thread, result)

    assert rc == 0
    assert "error" not in result, result
    seen = result["value"]
    assert seen["mode"] == 0o600
    assert seen["info"]["pid"] == os.getpid()
    assert seen["info"]["profile"] == "cpu-16gb"
    assert seen["info"]["gateway_url"] == "http://127.0.0.1:3000/"
    status_code, status = seen["also"]
    assert status_code == 200
    assert [s["name"] for s in status["services"]] == ["inference", "fusion", "api"]
    assert {s["state"] for s in status["services"]} == {"running"}
    stop_code, stop = seen["stop"]
    assert stop_code == 200
    assert stop["report"]["clean"] == ["api", "fusion", "inference"]
    assert stop["report"]["killed"] == []
    # Console mode: SIGTERM to each child, the gateway first.
    assert [(name, sig) for kind, name, sig in events if kind == "signal"] == [
        ("api", signal.SIGTERM),
        ("fusion", signal.SIGTERM),
        ("inference", signal.SIGTERM),
    ]
    assert not run_file.exists(), "run.json is removed on exit"
    assert all("process_group" not in c.kwargs for c in started), "console mode shares the group"


@posix_only
def test_what_ignores_the_clean_stop_is_killed_after_the_grace_period(
    tmp_path, monkeypatch, children, capsys
):
    _free_ports(monkeypatch)
    _started, events, honors = children
    honors["stubborn"] = ()
    run_file = tmp_path / "run.json"
    thread, result = _in_background(_stop_when_ready(run_file))

    run_all.run(
        [_spec("stubborn", 8004), _spec("api", 3000)],
        shutdown_grace_s=0.6,
        control=run_all.ControlOptions(step_s=0.1, run_file=run_file),
    )
    _joined(thread, result)

    report = result["value"]["stop"][1]["report"]
    assert report == {
        "reason": "polder stop",
        "clean": ["api"],
        "killed": ["stubborn"],
        "not_running": [],
    }
    assert ("kill", "stubborn", 0) in events
    assert "killed after the grace period: stubborn" in capsys.readouterr().out


@posix_only
def test_detached_services_get_their_own_process_group_and_the_group_is_signalled(
    tmp_path, monkeypatch, children
):
    _free_ports(monkeypatch)
    started, _events, _honors = children
    groups: list[tuple[int, int]] = []

    def killpg(pgid: int, sig: int) -> None:
        groups.append((pgid, sig))
        # `started` as it is now: run-all writes the run file before it starts the services, so
        # when the stop below is called on a busy machine they may not all be there yet.
        for child in started:
            if child.pid == pgid and sig in (signal.SIGTERM, signal.SIGKILL):
                child.rc = 0

    monkeypatch.setattr(run_all.os, "killpg", killpg)
    run_file = tmp_path / "run.json"

    def stop():
        _wait_for(run_file)
        return _call(json.loads(run_file.read_text(encoding="utf-8")), "POST", "/stop")

    thread, result = _in_background(stop, on_error=_interrupt_run_all)
    run_all.run(
        [_spec("fusion", 8001), _spec("api", 3000)],
        control=run_all.ControlOptions(detached=True, step_s=0.1, run_file=run_file),
    )
    _joined(thread, result)

    assert [c.kwargs.get("process_group") for c in started] == [0, 0]
    fusion, api = started
    assert groups[:2] == [(api.pid, signal.SIGTERM), (fusion.pid, signal.SIGTERM)]
    assert result["value"][1]["report"]["clean"] == ["api", "fusion"]


def test_detached_refuses_to_start_when_a_port_is_taken(tmp_path, monkeypatch, children, capsys):
    started, _events, _honors = children
    monkeypatch.setattr(
        run_all, "is_listening", lambda address, timeout_s=1.0: address.endswith(":3000")
    )
    monkeypatch.setattr(run_all, "port_owner", lambda port: "node (pid 99)")
    run_file = tmp_path / "run.json"

    rc = run_all.run(
        [_spec("fusion", 8001), _spec("api", 3000)],
        control=run_all.ControlOptions(detached=True, run_file=run_file),
    )

    assert rc == run_all.EXIT_PORTS_BUSY
    assert started == []
    assert not run_file.exists()
    err = capsys.readouterr().err
    assert "api: port 3000 is already in use by node (pid 99)" in err
    assert "nothing is started" in err


@posix_only
def test_sigterm_to_run_all_runs_the_stop_protocol(tmp_path, monkeypatch, children, capsys):
    _free_ports(monkeypatch)
    _started, events, _honors = children
    run_file = tmp_path / "run.json"

    def send_sigterm():
        _wait_for(run_file)
        os.kill(os.getpid(), signal.SIGTERM)

    thread, result = _in_background(send_sigterm, on_error=_interrupt_run_all)
    rc = run_all.run(
        [_spec("fusion", 8001), _spec("api", 3000)],
        control=run_all.ControlOptions(step_s=0.1, run_file=run_file),
    )
    _joined(thread, result)

    assert rc == 0
    assert [name for kind, name, _ in events if kind == "signal"] == ["api", "fusion"]
    assert "stop report: stopped cleanly: api, fusion" in capsys.readouterr().out
    assert not run_file.exists()


@posix_only
def test_the_parent_going_away_is_a_stop(tmp_path, monkeypatch, children, capsys):
    _free_ports(monkeypatch)
    run_file = tmp_path / "run.json"
    gone = os.getppid() + 100_000  # never this process's parent

    rc = run_all.run(
        [_spec("api", 3000)],
        control=run_all.ControlOptions(parent_pid=gone, step_s=0.1, run_file=run_file),
    )

    assert rc == 0
    out = capsys.readouterr().out
    assert f"stop requested (parent process {gone} exited)" in out
    assert "stop report: stopped cleanly: api" in out
    assert not run_file.exists()


def test_on_a_windows_console_a_stop_is_a_ctrl_c_for_the_whole_console(
    tmp_path, monkeypatch, children, capsys
):
    _free_ports(monkeypatch)
    started, events, _honors = children
    monkeypatch.setattr(run_all, "IS_WINDOWS", True)
    monkeypatch.setattr(run_all, "enable_kill_on_close_job", lambda: (True, ""))
    run_file = tmp_path / "run.json"

    def ctrl_c() -> tuple[bool, str]:
        # Windows delivers the event to every process on the console: run-all's Ctrl+C
        # handler runs, and the services exit on their own.
        run_all_handler = signal.getsignal(signal.SIGINT)
        assert callable(run_all_handler)
        run_all_handler(signal.SIGINT, None)
        for child in started:
            child.rc = 0
        return True, ""

    monkeypatch.setattr(run_all, "send_console_ctrl_c", ctrl_c)
    thread, result = _in_background(_stop_when_ready(run_file))

    run_all.run(
        [_spec("fusion", 8001), _spec("api", 3000)],
        shutdown_grace_s=2.0,
        control=run_all.ControlOptions(run_file=run_file),
    )
    _joined(thread, result)

    assert result["value"]["stop"][1]["report"]["clean"] == ["fusion", "api"]
    assert [e for e in events if e[0] == "signal"] == [], "no per-service signal on a console"
    assert "Ctrl+C sent to this console" in capsys.readouterr().out


def test_without_a_console_to_signal_windows_falls_back_to_stopping_one_by_one(
    tmp_path, monkeypatch, children, capsys
):
    _free_ports(monkeypatch)
    _started, events, _honors = children
    monkeypatch.setattr(run_all, "IS_WINDOWS", True)
    monkeypatch.setattr(run_all, "enable_kill_on_close_job", lambda: (True, ""))
    monkeypatch.setattr(run_all, "send_console_ctrl_c", lambda: (False, "no console"))
    run_file = tmp_path / "run.json"
    thread, result = _in_background(_stop_when_ready(run_file))

    run_all.run(
        [_spec("fusion", 8001), _spec("api", 3000)],
        control=run_all.ControlOptions(step_s=0.1, run_file=run_file),
    )
    _joined(thread, result)

    assert [(kind, name) for kind, name, _ in events] == [
        ("terminate", "api"),
        ("terminate", "fusion"),
    ]
    report = result["value"]["stop"][1]["report"]
    assert (report["clean"], report["killed"]) == ([], ["api", "fusion"]), "no clean stop claimed"
    assert "could not send Ctrl+C to this console (no console)" in capsys.readouterr().err


def test_a_run_file_that_never_appears_fails_instead_of_hanging(
    tmp_path, monkeypatch, children, capsys
):
    _free_ports(monkeypatch)

    def refuse(*args, **kwargs):
        raise OSError("the run file cannot be written")

    monkeypatch.setattr(run_all, "write_run_file", refuse)
    run_file = tmp_path / "run.json"
    thread, result = _in_background(_stop_when_ready(run_file, timeout_s=1))

    # use_job=False: the kill-on-close job would otherwise include the pytest process itself.
    rc = run_all.run(
        [_spec("api", 3000)],
        shutdown_grace_s=0.5,
        use_job=False,
        control=run_all.ControlOptions(step_s=0.1, run_file=run_file),
    )

    assert rc == 0
    with pytest.raises(AssertionError, match="did not appear"):
        _joined(thread, result)
    assert "control channel not opened" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# One service: how each OS asks it to stop
# ---------------------------------------------------------------------------


def _service(children, new_group: bool, name: str = "api"):
    service = run_all.Service(
        name,
        run_all.ResolvedCommand(cmd=[name], cwd=TOOLS_DIR, env={}),
        new_group=new_group,
    )
    assert service.start()
    return service


def test_windows_detached_services_start_in_a_new_group_and_get_ctrl_break(monkeypatch, children):
    started, events, honors = children
    monkeypatch.setattr(run_all, "IS_WINDOWS", True)
    monkeypatch.setattr(run_all.subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200, raising=False)
    monkeypatch.setattr(run_all.signal, "CTRL_BREAK_EVENT", 1, raising=False)
    honors["api"] = (1,)

    service = _service(children, new_group=True)
    service.request_clean_stop()

    assert started[0].kwargs["creationflags"] == 0x200
    assert "process_group" not in started[0].kwargs
    assert events == [("signal", "api", 1)]
    assert not service.running


def test_windows_hard_stop_terminates_the_child_the_job_object_does_the_rest(monkeypatch, children):
    _started, events, honors = children
    monkeypatch.setattr(run_all, "IS_WINDOWS", True)
    monkeypatch.setattr(run_all.subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200, raising=False)
    honors["api"] = ()

    _service(children, new_group=True).hard_stop()

    assert events == [("kill", "api", 0)]


@posix_only
def test_posix_hard_stop_kills_the_whole_group(monkeypatch, children):
    started, _events, _honors = children
    groups: list[tuple[int, int]] = []

    def killpg(pgid, sig):
        groups.append((pgid, sig))
        started[0].rc = -9

    monkeypatch.setattr(run_all.os, "killpg", killpg)

    _service(children, new_group=True).hard_stop()

    assert groups == [(started[0].pid, signal.SIGKILL)]


def test_a_console_service_starts_without_a_group_of_its_own(children):
    started, _events, _honors = children

    _service(children, new_group=False)

    assert "process_group" not in started[0].kwargs
    assert "creationflags" not in started[0].kwargs


# ---------------------------------------------------------------------------
# Status and index (SupervisorControl)
# ---------------------------------------------------------------------------

AGENT = "filesystem-agent"
INDEX = {
    "run_path": "/v1/admin/run",
    "api_key_env": "POLDER_EXAMPLE_API_KEY",
    "pipeline": "polder-example-pipeline",
}


@pytest.fixture(autouse=True)
def index_marker(monkeypatch, tmp_path) -> Path:
    """Where run-all records that an index run started: a temporary folder, never the checkout."""
    marker = tmp_path / "data" / "index-state.json"
    monkeypatch.setattr(run_all, "index_state_file", lambda env=None, root=None: marker)
    return marker


def _control(children, selected, skipped=None, running=(AGENT,)):
    runners = []
    for name, _ignored in selected:
        if name in running:
            runners.append(_service(children, new_group=False, name=name))
    return run_all.SupervisorControl(
        runners,
        selected,
        skipped or {},
        run_all.ControlOptions(),
        grace_s=1.0,
        request_stop=lambda reason: None,
    )


class AgentStub(http.server.BaseHTTPRequestHandler):
    keys: ClassVar[list[str]] = []
    paths: ClassVar[list[str]] = []
    answer = 200

    def do_POST(self):
        AgentStub.keys.append(self.headers.get("X-API-Key", ""))
        AgentStub.paths.append(self.path)
        reply: dict[str, object] = {"status": "started"}
        if "retry_failed=true" in self.path:
            reply["files_to_retry"] = 3
        body = json.dumps(reply).encode()
        self.send_response(AgentStub.answer)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        return


@pytest.fixture
def agent_stub():
    AgentStub.keys = []
    AgentStub.paths = []
    AgentStub.answer = 200
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), AgentStub)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server.server_address[1]
    server.shutdown()
    server.server_close()


def test_index_without_an_indexing_agent_says_so(children):
    control = _control(children, [_spec("api", 3000)], running=("api",))

    code, body = control.index()

    assert code == 409
    assert "no agent that can index runs" in body["error"]
    assert "started: api" in body["error"]


def test_index_names_why_the_agent_does_not_run(children):
    selected = [_spec(AGENT, 7777, index=INDEX)]
    control = _control(
        children,
        selected,
        skipped={AGENT: "agents/filesystem/config.yaml does not exist"},
        running=(),
    )

    code, body = control.index()

    assert code == 409
    assert body["error"] == (
        f"no agent could start indexing: {AGENT}: agents/filesystem/config.yaml does not exist"
    )
    assert body["results"] == [
        {
            "service": AGENT,
            "status": "not-running",
            "error": "agents/filesystem/config.yaml does not exist",
        }
    ]


def test_a_refused_index_names_every_agent_once_and_records_nothing(children, index_marker):
    other = "notes-agent"
    selected = [_spec(AGENT, 7777, index=INDEX), _spec(other, 7778, index=INDEX)]
    control = _control(children, selected, skipped={other: "it was turned off"})
    started, _events, _honors = children
    started[-1].rc = 1  # the agent exited

    code, body = control.index()

    assert code == 409
    assert body["error"] == (
        f"no agent could start indexing: {AGENT} is not running; {other}: it was turned off"
    )
    assert [r["service"] for r in body["results"]] == [AGENT, other]
    assert not index_marker.exists(), "a refused request is not an index run"


def test_index_goes_through_the_agent_when_its_key_is_set(
    children, agent_stub, monkeypatch, index_marker
):
    monkeypatch.setenv("POLDER_EXAMPLE_API_KEY", "k-123")
    control = _control(children, [_spec(AGENT, agent_stub, index=INDEX)])

    code, body = control.index()

    assert code == 202
    assert body["results"] == [{"service": AGENT, "status": "started", "via": "agent"}]
    assert AgentStub.keys == ["k-123"]
    assert control.status()[1]["index"][0]["via"] == "agent"
    assert json.loads(index_marker.read_text(encoding="utf-8"))["index_started_at"]


RETRY = {"retry_query": "retry_failed=true", "retry_arg": "--retry-failed"}


def test_retry_failed_asks_the_agent_for_it_and_reports_how_many_files(
    children, agent_stub, monkeypatch
):
    monkeypatch.setenv("POLDER_EXAMPLE_API_KEY", "k-123")
    control = _control(children, [_spec(AGENT, agent_stub, index={**INDEX, **RETRY})])

    code, body = control.index(retry_failed=True)

    assert code == 202
    assert body == {
        "results": [{"service": AGENT, "status": "started", "via": "agent", "files_to_retry": 3}],
        "retry_failed": True,
    }
    assert AgentStub.paths == ["/v1/admin/run?retry_failed=true"]
    assert AgentStub.keys == ["k-123"]


def test_a_plain_index_asks_for_no_retry(children, agent_stub, monkeypatch):
    monkeypatch.setenv("POLDER_EXAMPLE_API_KEY", "k-123")
    control = _control(children, [_spec(AGENT, agent_stub, index={**INDEX, **RETRY})])

    code, body = control.index()

    assert code == 202
    assert "retry_failed" not in body
    assert "files_to_retry" not in body["results"][0]
    assert AgentStub.paths == ["/v1/admin/run"]


def test_retry_failed_runs_the_pipeline_with_its_option_when_there_is_no_key(children, monkeypatch):
    monkeypatch.delenv("POLDER_EXAMPLE_API_KEY", raising=False)
    specs: list[dict] = []

    def fake_resolve(name, spec):
        specs.append(spec)
        return run_all.ResolvedCommand(cmd=["pipeline"], cwd=TOOLS_DIR, env=spec["env"])

    monkeypatch.setattr(run_all, "_resolve_uv", fake_resolve)
    control = _control(children, [_spec(AGENT, 7777, index={**INDEX, **RETRY})])

    code, body = control.index(retry_failed=True)

    assert code == 202
    assert body["results"] == [{"service": AGENT, "status": "started", "via": "pipeline"}]
    assert body["retry_failed"] is True
    assert [(s["command"], s["args"]) for s in specs] == [
        ("polder-example-pipeline", ["--retry-failed"])
    ]


def test_an_agent_that_cannot_retry_is_not_started_for_a_retry_request(
    children, agent_stub, monkeypatch, index_marker
):
    monkeypatch.setenv("POLDER_EXAMPLE_API_KEY", "k-123")
    _pipeline(monkeypatch, [])
    control = _control(children, [_spec(AGENT, agent_stub, index=INDEX)])

    code, body = control.index(retry_failed=True)

    assert code == 409
    assert body["results"] == [
        {"service": AGENT, "status": "failed", "error": "it cannot retry failed files"}
    ]
    assert AgentStub.paths == [], "the agent was not asked for a plain run either"
    assert not index_marker.exists()


def _pipeline(monkeypatch, resolved: list[str]):
    def fake_resolve(name, spec):
        resolved.append(spec["command"])
        return run_all.ResolvedCommand(cmd=["pipeline"], cwd=TOOLS_DIR, env=spec["env"])

    monkeypatch.setattr(run_all, "_resolve_uv", fake_resolve)


def test_without_a_key_index_runs_the_pipeline_once(children, monkeypatch):
    monkeypatch.delenv("POLDER_EXAMPLE_API_KEY", raising=False)
    resolved: list[str] = []
    _pipeline(monkeypatch, resolved)
    started, _events, _honors = children
    control = _control(children, [_spec(AGENT, 7777, index=INDEX, env={"HF_HUB_OFFLINE": "1"})])

    first = control.index()
    second = control.index()

    assert first == (202, {"results": [{"service": AGENT, "status": "started", "via": "pipeline"}]})
    assert second[0] == 200
    assert second[1]["results"][0]["status"] == "already-running"
    assert resolved == ["polder-example-pipeline"]
    assert started[-1].cmd == ["pipeline"]
    assert started[-1].kwargs["env"]["HF_HUB_OFFLINE"] == "1"
    # The pipeline run is stopped before the services it needs.
    assert control.stoppable[-1].name == f"{AGENT}-index"


def test_index_falls_back_to_the_pipeline_when_the_agent_refuses(
    children, agent_stub, monkeypatch, capsys
):
    monkeypatch.setenv("POLDER_EXAMPLE_API_KEY", "wrong")
    AgentStub.answer = 401
    resolved: list[str] = []
    _pipeline(monkeypatch, resolved)
    control = _control(children, [_spec(AGENT, agent_stub, index=INDEX)])

    code, body = control.index()

    assert code == 202
    assert body["results"][0]["via"] == "pipeline"
    err = capsys.readouterr().err
    assert "answered HTTP 401" in err
    assert "wrong" not in err, "the key is never logged"


def test_an_index_run_that_starts_or_already_runs_is_recorded(children, monkeypatch, index_marker):
    monkeypatch.delenv("POLDER_EXAMPLE_API_KEY", raising=False)
    _pipeline(monkeypatch, [])
    control = _control(children, [_spec(AGENT, 7777, index=INDEX)])

    assert control.index()[0] == 202
    first = json.loads(index_marker.read_text(encoding="utf-8"))
    index_marker.unlink()
    assert control.index()[0] == 200  # already-running
    second = json.loads(index_marker.read_text(encoding="utf-8"))

    for recorded in (first, second):
        assert list(recorded) == ["index_started_at"]
        assert run_all.datetime.fromisoformat(recorded["index_started_at"]).tzinfo is not None
    assert not list(index_marker.parent.glob(".*.tmp")), "the temporary file is renamed"


def test_a_marker_that_cannot_be_written_never_fails_the_index_request(
    children, monkeypatch, tmp_path, capsys
):
    monkeypatch.delenv("POLDER_EXAMPLE_API_KEY", raising=False)
    _pipeline(monkeypatch, [])
    blocker = tmp_path / "a-file"
    blocker.write_text("not a folder", encoding="utf-8")
    marker = blocker / "index-state.json"
    monkeypatch.setattr(run_all, "index_state_file", lambda env=None, root=None: marker)
    control = _control(children, [_spec(AGENT, 7777, index=INDEX)])

    code, body = control.index()

    assert code == 202
    assert body["results"][0]["status"] == "started"
    assert "could not record that indexing started" in capsys.readouterr().err
    assert not marker.exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_the_marker_is_owner_only(children, monkeypatch, index_marker):
    monkeypatch.delenv("POLDER_EXAMPLE_API_KEY", raising=False)
    _pipeline(monkeypatch, [])
    control = _control(children, [_spec(AGENT, 7777, index=INDEX)])

    assert control.index()[0] == 202
    assert stat.S_IMODE(index_marker.stat().st_mode) == 0o600


def test_a_failed_rename_removes_the_temporary_file_and_still_indexes(
    children, monkeypatch, index_marker, capsys
):
    monkeypatch.delenv("POLDER_EXAMPLE_API_KEY", raising=False)
    _pipeline(monkeypatch, [])
    control = _control(children, [_spec(AGENT, 7777, index=INDEX)])

    def busy(src, dst):  # as on Windows while a reader holds the file open
        raise PermissionError(13, "the file is in use", str(dst))

    with monkeypatch.context() as patched:
        patched.setattr(run_all.os, "replace", busy)
        code, _body = control.index()

    assert code == 202
    assert "could not record that indexing started" in capsys.readouterr().err
    assert not index_marker.exists()
    assert list(index_marker.parent.iterdir()) == [], "the temporary file is removed"


def test_index_is_refused_while_stopping(children):
    control = _control(children, [_spec(AGENT, 7777, index=INDEX)])
    control.request_stop("test")

    assert control.index() == (409, {"error": "Polder is stopping"})
    assert control.status()[1]["supervisor"]["state"] == "stopping"


def test_a_stop_started_by_ctrl_c_also_closes_index(children, index_marker):
    control = _control(children, [_spec(AGENT, 7777, index=INDEX)])
    control.begin_stop()

    assert control.index() == (409, {"error": "Polder is stopping"})
    assert not index_marker.exists()


def test_status_reports_state_and_whether_the_port_answers(children, monkeypatch):
    monkeypatch.setattr(
        run_all, "is_listening", lambda address, timeout_s=1.0: address.endswith(":3000")
    )
    selected = [_spec("fusion", 8001), _spec("api", 3000)]
    control = _control(children, selected, running=("fusion", "api"))
    control.runners[0].proc.rc = 1  # fusion crashed

    code, body = control.status()

    assert code == 200
    assert [(s["name"], s["state"], s["health"]) for s in body["services"]] == [
        ("fusion", "stopped", "down"),
        ("api", "running", "ok"),
    ]


def test_status_reports_which_services_start_waits_for(children, monkeypatch):
    _free_ports(monkeypatch)
    selected = [_spec("fusion", 8001, start_waits=True), _spec("api", 3000, gateway=True)]
    control = _control(children, selected, running=("fusion", "api"))

    _code, body = control.status()

    assert [(s["name"], s["start_waits"]) for s in body["services"]] == [
        ("fusion", True),
        ("api", False),
    ]


@pytest.mark.parametrize("value", ["yes", 1, None], ids=repr)
def test_validate_selection_refuses_a_start_waits_that_is_not_a_bool(value):
    with pytest.raises(ValueError, match=r"fusion: start_waits must be true or false"):
        run_all.validate_selection([_spec("fusion", 8001, start_waits=value)], None)


def test_validate_selection_refuses_start_waits_without_a_port():
    with pytest.raises(ValueError, match=r"^worker: start_waits needs a port$"):
        run_all.validate_selection([_spec("worker", start_waits=True)], None)
    # Without the key, or with false, a service needs no port.
    run_all.validate_selection([_spec("worker"), _spec("other", start_waits=False)], None)


def test_validate_selection_accepts_a_bool_start_waits():
    run_all.validate_selection(
        [_spec("fusion", 8001, start_waits=True), _spec("rerank", 8004, start_waits=False)], None
    )


def test_the_inventory_marks_the_services_an_answer_needs():
    services = run_all.load_services(run_all.DEFAULT_CONFIG)

    waits = sorted(name for name, spec in services.items() if spec.get("start_waits") is True)
    assert waits == ["fusion", "rerank"]
    run_all.validate_selection(list(services.items()), None)


# What the gateway prints when its configuration check fails (#52, F1).
IDENTITY = (
    "identity.keycloak.enabled is not true, which leaves /api/* unauthenticated and keys every "
    "thread and rate limit on a browser-supplied cookie or header. Enable Keycloak sign-in, or "
    "set identity.allowAnonymousIdentity: true to run single-user on loopback."
)
GATEWAY_FAILS = [
    "> @polder-ai/api@0.1.0 serve",
    "[Nest] 4242  - 11/23/2026, 10:00:00 AM     LOG [NestFactory] Starting Nest application...",
    "\x1b[31mError: Configuration validation failed\x1b[39m",
    f"  [cause]: Error: {IDENTITY}",
    "      at load (/srv/polder/apps/api/dist/config/error-handler.js:12:13)",
    "      at async Promise.all (index 0)",
    "Node.js v22.12.0",
]


def _printing(
    monkeypatch,
    *outputs: list[str],
    gate: threading.Event | None = None,
    clock: Callable[[], float] = time.monotonic,
):
    """A service whose n-th start prints ``outputs[n]``; ``gate`` holds back the first output.

    Only single calls of the service's own methods: no run() loop (#56).
    """
    queue = list(outputs)
    started: list[Child] = []

    def lines(text: list[str], wait: threading.Event | None):
        if wait is not None:
            wait.wait(10)
        for line in text:
            yield f"{line}\n"

    def fake_popen(cmd, **kwargs):
        child = Child(cmd, [], **kwargs)
        child.stdout = lines(queue.pop(0), gate if not started else None)
        started.append(child)
        return child

    proxy = types.ModuleType("subprocess")
    proxy.__dict__.update(vars(subprocess))
    proxy.Popen = fake_popen  # type: ignore[attr-defined]
    monkeypatch.setattr(run_all, "subprocess", proxy)
    service = run_all.Service(
        "api", run_all.ResolvedCommand(cmd=["api"], cwd=TOOLS_DIR, env={}), clock=clock
    )
    return service, started


def _drained(service) -> None:
    """Wait until the pump has read everything the fake child printed."""
    assert service.reader is not None
    service.reader.join(5)
    assert not service.reader.is_alive(), "the pump thread did not finish"


def _status_of(service, monkeypatch, listening: bool = False) -> dict[str, Any]:
    monkeypatch.setattr(run_all, "is_listening", lambda address, timeout_s=1.0: listening)
    control = run_all.SupervisorControl(
        [service],
        [_spec("api", 3000)],
        {},
        run_all.ControlOptions(),
        grace_s=1.0,
        request_stop=lambda reason: None,
    )
    _code, body = control.status()
    [entry] = body["services"]
    return entry


def test_status_reports_the_last_error_line_of_a_service(monkeypatch):
    service, started = _printing(monkeypatch, GATEWAY_FAILS)

    assert service.start()
    _drained(service)
    started[0].rc = 1
    entry = _status_of(service, monkeypatch)

    # The last line that names an error, without its ANSI colors; stack frames and the Node
    # version line after it do not count, and the identity advice survives the redaction.
    assert entry["last_error"] == f"[cause]: Error: {IDENTITY}"
    assert "allowAnonymousIdentity: true" in entry["last_error"]
    assert isinstance(entry["up_s"], int | float)
    assert entry["up_s"] >= 0


def test_a_service_that_printed_no_error_has_an_empty_last_error(monkeypatch):
    service, _started = _printing(monkeypatch, ["INFO:     Uvicorn running", "ready"])

    assert service.start()
    _drained(service)

    assert _status_of(service, monkeypatch)["last_error"] == ""


@pytest.mark.parametrize(
    ("line", "secret"),
    [
        ("Error: upstream refused, Authorization: Bearer abc123def456ghi789", "abc123def456"),
        ("ERROR calling the model with api_key=s3cr3t-value-for-tests", "s3cr3t"),
    ],
    ids=["bearer", "api-key"],
)
def test_the_last_error_is_redacted_before_it_is_stored(monkeypatch, line, secret):
    service, _started = _printing(monkeypatch, [line])

    assert service.start()
    _drained(service)

    assert service.last_error
    assert secret not in service.last_error
    assert "<redacted>" in service.last_error


def test_the_last_error_masks_the_checkout_path(monkeypatch):
    path = run_all.REPO_ROOT / "apps" / "api" / "dist" / "main.js"
    service, _started = _printing(monkeypatch, [f"Error: Cannot find module '{path}'"])

    assert service.start()
    _drained(service)

    assert str(run_all.REPO_ROOT) not in service.last_error
    assert "<repo>" in service.last_error


def test_an_error_line_that_may_carry_a_question_is_withheld(monkeypatch):
    service, _started = _printing(monkeypatch, ["ERROR answering question: what is my salary?"])

    assert service.start()
    _drained(service)

    assert "salary" not in service.last_error
    assert service.last_error.startswith("<line withheld")


def test_an_error_survives_a_restart_marked_as_from_the_previous_start(monkeypatch):
    service, started = _printing(monkeypatch, GATEWAY_FAILS, ["INFO starting again"])
    assert service.start()
    _drained(service)
    started[0].rc = 1
    assert _status_of(service, monkeypatch)["last_error_from_previous_start"] is False

    assert service.start()
    _drained(service)
    entry = _status_of(service, monkeypatch)

    assert entry["last_error"] == f"[cause]: Error: {IDENTITY}"
    assert entry["last_error_from_previous_start"] is True


def test_an_error_of_the_previous_start_is_cleared_once_the_service_answers(monkeypatch):
    service, started = _printing(monkeypatch, GATEWAY_FAILS, ["INFO listening"])
    assert service.start()
    _drained(service)
    started[0].rc = 1
    assert service.start()
    _drained(service)

    entry = _status_of(service, monkeypatch, listening=True)

    assert entry["health"] == "ok"
    assert entry["last_error"] == ""
    assert entry["last_error_from_previous_start"] is False
    assert service.last_error == ""


def test_an_error_of_the_current_process_stays_while_it_answers(monkeypatch):
    service, _started = _printing(monkeypatch, ["ERROR: one request failed"])
    assert service.start()
    _drained(service)

    entry = _status_of(service, monkeypatch, listening=True)

    assert entry["last_error"] == "ERROR: one request failed"
    assert entry["last_error_from_previous_start"] is False


def test_an_error_of_the_new_process_replaces_the_previous_one(monkeypatch):
    service, started = _printing(monkeypatch, GATEWAY_FAILS, ["Error: listen EADDRINUSE"])
    assert service.start()
    _drained(service)
    started[0].rc = 1

    assert service.start()
    _drained(service)
    entry = _status_of(service, monkeypatch)

    assert entry["last_error"] == "Error: listen EADDRINUSE"
    assert entry["last_error_from_previous_start"] is False


def test_a_late_line_of_a_previous_process_never_replaces_a_newer_error(monkeypatch):
    gate = threading.Event()
    service, started = _printing(
        monkeypatch, ["Error: from the old process"], ["Error: from the new process"], gate=gate
    )
    assert service.start()
    old_pump = service.reader
    started[0].rc = 1

    assert service.start()
    _drained(service)
    gate.set()  # the first child's output arrives only now
    assert old_pump is not None
    old_pump.join(5)

    assert not old_pump.is_alive()
    assert service.last_error == "Error: from the new process"
    assert _status_of(service, monkeypatch)["last_error_from_previous_start"] is False


def test_a_late_line_of_a_previous_process_does_not_count_after_a_restart(monkeypatch):
    gate = threading.Event()
    service, started = _printing(monkeypatch, ["Error: from the old process"], [], gate=gate)
    assert service.start()
    old_pump = service.reader
    started[0].rc = 1

    assert service.start()
    _drained(service)
    gate.set()
    assert old_pump is not None
    old_pump.join(5)

    assert not old_pump.is_alive()
    assert service.last_error == ""


def test_up_s_counts_from_the_last_start(monkeypatch):
    now = [100.0]
    service, started = _printing(monkeypatch, [], [], clock=lambda: now[0])
    assert service.start()
    now[0] = 130.0
    assert _status_of(service, monkeypatch)["up_s"] == 30
    started[0].rc = 1

    assert service.start()
    now[0] = 135.0

    assert _status_of(service, monkeypatch)["up_s"] == 5


def test_a_service_never_started_has_no_up_s(monkeypatch):
    service, _started = _printing(monkeypatch)

    entry = _status_of(service, monkeypatch)

    assert entry["up_s"] is None
    assert entry["last_error"] == ""


@pytest.mark.parametrize(
    "line",
    [
        "ERROR: Exception in ASGI application",  # uvicorn
        "ERROR:root:the index could not be opened",  # Python logging
        "CRITICAL:polder_fusion:no agent answers",
        "FATAL: cannot bind 127.0.0.1:8001",
        "[10:00:00.000] ERROR (4242): request failed",  # pino-pretty
        "time=2026-11-23T10:00:00Z level=error msg=boom",
        "[Nest] 4242  - 11/23/2026, 10:00:00 AM   ERROR [ExceptionHandler] boom",
        "ValueError: invalid literal for int() with base 10",
        "ModuleNotFoundError: No module named 'polder_fusion'",
        "pydantic_core._pydantic_core.ValidationError: 1 validation error for Settings",
        "Error: listen EADDRINUSE: address already in use 127.0.0.1:3000",
        f"  [cause]: Error: {IDENTITY}",
        "  [cause]: TypeError: Cannot read properties of undefined (reading 'enabled')",
    ],
)
def test_error_shaped_lines_are_kept(line):
    assert run_all.error_line(line) == line.strip()


@pytest.mark.parametrize(
    "line",
    [
        "INFO:     retrying after an error from the agent",
        "  Input should be a valid string [type=string_type, input_value='why does the printer "
        "show error 0x50?', input_type=int]",
        '  File "/srv/polder/services/fusion/error.py", line 3, in <module>',
        "    at load (/srv/polder/apps/api/dist/config/error-handler.js:12:13)",
        "    throw new Error(`${path}: ${reason}`, { cause: err });",
        "the user asked about a fatal error in the report",
    ],
    ids=["mentions-error", "pydantic-input", "python-frame", "node-frame", "source", "prose"],
)
def test_lines_that_only_mention_an_error_are_ignored(line):
    assert run_all.error_line(line) == ""


def test_a_python_exception_line_is_stored(monkeypatch):
    service, _started = _printing(
        monkeypatch,
        [
            "Traceback (most recent call last):",
            '  File "/srv/polder/services/fusion/error.py", line 3, in <module>',
            "ValueError: profile cpu-16gb has no fusion section",
        ],
    )

    assert service.start()
    _drained(service)

    assert service.last_error == "ValueError: profile cpu-16gb has no fusion section"


def test_a_pydantic_input_value_is_never_stored(monkeypatch):
    service, _started = _printing(
        monkeypatch,
        [
            "pydantic_core._pydantic_core.ValidationError: 1 validation error for Ask",
            "question",
            "  Input should be a valid string [type=string_type, input_value='why does the "
            "printer show error 0x50?', input_type=int]",
            "ERROR: validation failed for input_value='why does the printer show error 0x50?'",
        ],
    )

    assert service.start()
    _drained(service)

    assert "printer" not in service.last_error
    assert service.last_error.startswith("<line withheld")


def test_a_very_long_error_line_is_cut_before_it_is_redacted(monkeypatch):
    seen: list[int] = []
    redact = run_all.diagnostics.withhold_or_redact

    def spy(line, redactor, max_chars):
        seen.append(len(line))
        return redact(line, redactor, max_chars)

    monkeypatch.setattr(run_all.diagnostics, "withhold_or_redact", spy)
    service, _started = _printing(monkeypatch, ["ERROR: " + "a@" * 500_000])

    assert service.start()
    _drained(service)

    assert seen
    assert max(seen) <= 2 * run_all.LAST_ERROR_MAX_CHARS
    assert len(service.last_error) <= run_all.LAST_ERROR_MAX_CHARS + 40


def test_the_last_error_masks_this_runs_own_secrets(monkeypatch):
    # Short values with dots: no other redaction rule would catch them.
    monkeypatch.setattr(run_all, "_run_secrets", frozenset({"k3y.v4lue.x9", "t0k.en.q7w"}))
    service, _started = _printing(
        monkeypatch, ["ERROR: upstream refused k3y.v4lue.x9 and t0k.en.q7w"]
    )

    assert service.start()
    _drained(service)

    assert "k3y.v4lue.x9" not in service.last_error
    assert "t0k.en.q7w" not in service.last_error
    assert service.last_error.count("<redacted>") == 2


def test_the_llama_key_and_the_channel_token_are_remembered_as_run_secrets(
    children, tmp_path, monkeypatch
):
    monkeypatch.setattr(run_all, "_run_secrets", frozenset())
    monkeypatch.setattr(run_all, "_llama_key", "")
    key = run_all.llama_api_key()
    control = _control(children, [_spec("api", 3000)], running=("api",))
    control.options.run_file = tmp_path / "run.json"

    assert control.open() is True
    try:
        assert control.channel is not None
        token = control.channel.token
    finally:
        control.finish(run_all.StopReport())

    assert run_all._run_secrets == {key, token}


def test_a_second_supervisor_leaves_a_live_run_file_alone(children, tmp_path, monkeypatch, capsys):
    run_file = tmp_path / "run.json"
    from polder_sdk.runfile import RunInfo, write_run_file

    write_run_file(run_file, RunInfo(pid=os.getppid(), port=1, token="other"))
    monkeypatch.setattr(run_all, "supervisor_reachable", lambda info: True)
    control = _control(children, [_spec("api", 3000)], running=("api",))
    control.options.run_file = run_file

    assert control.open() is False
    assert json.loads(run_file.read_text(encoding="utf-8"))["token"] == "other"
    assert f"another run-all (pid {os.getppid()}) owns" in capsys.readouterr().err


def test_a_stale_run_file_is_replaced(children, tmp_path, monkeypatch):
    run_file = tmp_path / "run.json"
    from polder_sdk.runfile import RunInfo, write_run_file

    write_run_file(run_file, RunInfo(pid=os.getppid(), port=1, token="old"))
    monkeypatch.setattr(run_all, "supervisor_reachable", lambda info: False)
    control = _control(children, [_spec("api", 3000)], running=("api",))
    control.options.run_file = run_file

    assert control.open() is True
    try:
        assert json.loads(run_file.read_text(encoding="utf-8"))["pid"] == os.getpid()
    finally:
        control.finish(run_all.StopReport())
    assert not run_file.exists()


# ---------------------------------------------------------------------------
# The record a crash leaves behind: session and service groups (ADR 0016)
# ---------------------------------------------------------------------------

_CHANNEL = types.SimpleNamespace(port=40123, token="t" * 43)
BOOT = "linux:7d2f3c1e-0b1a-4c5d-9e8f-123456789abc:4026531836"


def _detached_control(children, monkeypatch, names=("inference", "fusion", "api")):
    """A --detached SupervisorControl on POSIX whose run-all leads its own session."""
    monkeypatch.setattr(run_all, "IS_WINDOWS", False)
    monkeypatch.setattr(run_all, "own_session", lambda: True)
    monkeypatch.setattr(run_all, "current_boot", lambda: BOOT)
    runners = [_service(children, new_group=True, name=name) for name in names]
    return run_all.SupervisorControl(
        runners,
        [_spec(name) for name in names],
        {},
        run_all.ControlOptions(detached=True),
        grace_s=1.0,
        request_stop=lambda reason: None,
    )


def test_detached_services_are_recorded_by_group_in_inventory_order(children, monkeypatch):
    from polder_sdk.runfile import RunGroup

    started, _events, _honors = children
    control = _detached_control(children, monkeypatch)
    started[1].rc = 1  # fusion exited: its group is no longer recorded

    info = control._run_info(_CHANNEL)

    assert info.session is True
    assert info.boot == BOOT
    assert info.groups == (
        RunGroup("inference", started[0].pid),
        RunGroup("api", started[2].pid),
    )


def test_console_services_record_no_groups_and_no_session(children, monkeypatch):
    monkeypatch.setattr(run_all, "IS_WINDOWS", False)
    monkeypatch.setattr(run_all, "own_session", lambda: True)
    control = _control(children, [_spec("api", 3000)], running=("api",))

    info = control._run_info(_CHANNEL)

    assert (info.session, info.groups) == (False, ())


def test_on_windows_no_groups_and_no_session_are_recorded(children, monkeypatch):
    probe = run_all.own_session
    control = _detached_control(children, monkeypatch)
    monkeypatch.setattr(run_all, "IS_WINDOWS", True)
    monkeypatch.setattr(run_all, "own_session", probe)

    info = control._run_info(_CHANNEL)

    assert (info.session, info.groups) == (False, ())


def test_own_session_is_false_on_windows(monkeypatch):
    monkeypatch.setattr(run_all, "IS_WINDOWS", True)

    assert run_all.own_session() is False


def test_tick_rewrites_the_run_file_once_when_a_service_restarts(children, tmp_path, monkeypatch):
    started, _events, _honors = children
    control = _detached_control(children, monkeypatch, names=("fusion", "api"))
    control.options.run_file = tmp_path / "run.json"
    writes: list[Any] = []
    original = run_all.write_run_file

    def counting(path, info, on_problem=None):
        writes.append(info)
        return original(path, info, on_problem=on_problem)

    monkeypatch.setattr(run_all, "write_run_file", counting)

    assert control.open() is True
    try:
        control.tick()
        control.tick()
        assert len(writes) == 1, "nothing changed: no rewrite"

        api = control.runners[1]
        started[1].rc = 1  # api crashed; the supervisor loop restarts it with a new pid
        assert api.start()
        control.tick()
        control.tick()

        assert len(writes) == 2
        written = json.loads(control.options.run_file.read_text(encoding="utf-8"))
        assert written["session"] is True
        assert written["boot"] == BOOT
        assert written["groups"] == [
            {"name": "fusion", "pgid": started[0].pid},
            {"name": "api", "pgid": started[2].pid},
        ]
        assert written["token"] == control.channel.token
    finally:
        control.finish(run_all.StopReport())


def test_a_stale_run_file_that_anchors_leftovers_is_not_replaced(
    children, tmp_path, monkeypatch, capsys
):
    from polder_sdk.leftovers import LeftoverGroup, Leftovers
    from polder_sdk.runfile import RunGroup, RunInfo, write_run_file

    run_file = tmp_path / "run.json"
    old = RunInfo(
        pid=os.getppid(), port=1, token="old", session=True, groups=(RunGroup("api", 4300),)
    )
    write_run_file(run_file, old)
    monkeypatch.setattr(run_all, "supervisor_reachable", lambda info: False)
    asked: list[RunInfo] = []
    found = Leftovers(old.pid, (LeftoverGroup(4300, "api"), LeftoverGroup(4400)))
    monkeypatch.setattr(run_all, "find_leftovers", lambda info: asked.append(info) or found)
    control = _control(children, [_spec("api", 3000)], running=("api",))
    control.options.run_file = run_file

    try:
        assert control.open() is False
    finally:
        control.finish(run_all.StopReport())

    assert asked == [old]
    assert control.channel is None
    assert json.loads(run_file.read_text(encoding="utf-8"))["token"] == "old"
    err = capsys.readouterr().err
    assert f"(pid {old.pid})" in err
    assert "api, process group 4400" in err
    assert "polder stop" in err


def test_a_stale_run_file_is_replaced_when_the_leftovers_cannot_be_checked(
    children, tmp_path, monkeypatch, capsys
):
    from polder_sdk.leftovers import LeftoverCheckError
    from polder_sdk.runfile import RunGroup, RunInfo, write_run_file

    run_file = tmp_path / "run.json"
    write_run_file(
        run_file,
        RunInfo(pid=os.getppid(), port=1, token="old", session=True, groups=(RunGroup("a", 43),)),
    )
    monkeypatch.setattr(run_all, "supervisor_reachable", lambda info: False)

    def broken(info):
        raise LeftoverCheckError("/bin/ps failed")

    monkeypatch.setattr(run_all, "find_leftovers", broken)
    control = _control(children, [_spec("api", 3000)], running=("api",))
    control.options.run_file = run_file

    assert control.open() is True
    try:
        assert json.loads(run_file.read_text(encoding="utf-8"))["pid"] == os.getpid()
    finally:
        control.finish(run_all.StopReport())
    assert "/bin/ps failed" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# Inventory keys, preflight, port owners
# ---------------------------------------------------------------------------


def test_the_shipped_inventory_marks_the_gateway_and_the_indexing_agent():
    services = run_all.load_services(run_all.DEFAULT_CONFIG)

    assert [n for n, s in services.items() if s.get("gateway")] == ["api"]
    block = run_all.index_block("filesystem-agent", services["filesystem-agent"])
    assert block == {
        "run_path": "/v1/admin/run",
        "api_key_env": "POLDER_FILESYSTEM_API_KEY",
        "pipeline": "polder-filesystem-pipeline",
        "retry_query": "retry_failed=true",
        "retry_arg": "--retry-failed",
    }
    order = list(services)
    # A stop goes the other way round: the gateway first, the model servers last.
    for dependency in ("inference", "embedding-shared", "filesystem-agent", "fusion", "rerank"):
        assert order.index(dependency) < order.index("api")


def test_the_shipped_inventory_sets_the_stop_timing():
    assert run_all.load_shutdown_config(run_all.DEFAULT_CONFIG) == run_all.ShutdownConfig(20, 5)


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ([], "must be a mapping"),
        ({"grace": 1}, "unknown key"),
        ({"grace_s": 0}, "grace_s must be a number >= 1"),
        ({"step_s": -1}, "step_s must be a number >= 0"),
        ({"grace_s": True}, "grace_s"),
    ],
)
def test_an_invalid_shutdown_block_is_refused(raw, message):
    with pytest.raises(ValueError, match=message):
        run_all.parse_shutdown_config(raw, "inventory.yaml")


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ("x", "must be a mapping"),
        ({"pipeline": "p", "extra": 1}, "unknown key"),
        ({"api_key_env": "K"}, "needs a `pipeline` or a `run_path`"),
        ({"run_path": "api/run"}, "must start with /"),
        ({"pipeline": "p", "retry_query": "a=1&b=2"}, "one `key=value` pair"),
        ({"pipeline": "p", "retry_query": "retry_failed"}, "one `key=value` pair"),
        ({"pipeline": "p", "retry_arg": "--a --b"}, "one option"),
        ({"pipeline": "p", "retry_arg": "retry"}, "one option"),
    ],
)
def test_an_invalid_index_block_is_refused(raw, message):
    with pytest.raises(ValueError, match=message):
        run_all.index_block("agent", {"index": raw})


def test_the_gateway_url_comes_from_the_gateway_service(monkeypatch):
    monkeypatch.setattr(run_all, "load_section", lambda name, path=None: {})
    assert run_all.gateway_url([_spec("api", 3000, gateway=True)]) == "http://127.0.0.1:3000/"
    assert run_all.gateway_url([_spec("fusion", 8001)]) == ""

    monkeypatch.setattr(
        run_all,
        "load_section",
        lambda name, path=None: {"tls": {"certPath": "c.pem", "keyPath": "k.pem"}},
    )
    assert run_all.gateway_url([_spec("api", 3443, gateway=True)]) == "https://127.0.0.1:3443/"


def test_preflight_reports_skips_prerequisites_and_taken_ports(tmp_path, monkeypatch):
    monkeypatch.setattr(run_all, "REPO_ROOT", tmp_path)
    monkeypatch.delenv("POLDER_JIRA_CONFIG", raising=False)
    monkeypatch.delenv("POLDER_DATA_DIR", raising=False)
    (tmp_path / "agents" / "jira").mkdir(parents=True)
    (tmp_path / "agents" / "jira" / "config.example.yaml").write_text("x: 1\n", encoding="utf-8")
    selected = [
        _spec("jira-agent", 9999, requires_config="agents/jira/config.yaml"),
        _spec("wiki-agent", 9998, requires_config="agents/wiki/config.yaml"),
        _spec("ollama", None, skip_if_listening="127.0.0.1:11434"),
        _spec("llama-server", None, skip_if_listening="127.0.0.1:8080"),
        _spec("odd", None, skip_if_listening="no-port-here"),
        ("inference", {"type": "command", "argv": [str(tmp_path / "missing-bin")], "port": 8005}),
        _spec("api", 3000, gateway=True),
    ]
    listening = {"127.0.0.1:11434", "127.0.0.1:8080", "no-port-here", "127.0.0.1:3000"}
    monkeypatch.setattr(run_all, "load_section", lambda name, path=None: {})
    # 8080: the lookup failed, or the program belongs to another user.
    owners = {11434: "ollama (pid 9)", 3000: "node (pid 7)"}
    asked: list[int] = []

    def owner(port: int) -> str | None:
        asked.append(port)
        return owners.get(port)

    report = run_all.preflight_report(
        selected, "cpu-16gb", listening=listening.__contains__, owner=owner
    )

    by_name = {s["name"]: s for s in report["services"]}
    assert report["profile"] == "cpu-16gb"
    assert report["gateway_url"] == "http://127.0.0.1:3000/"
    assert by_name["jira-agent"]["skipped"] == "agents/jira/config.yaml does not exist"
    assert "already listening" in by_name["ollama"]["skipped"]
    # What `polder doctor` builds its advice from.
    jira = by_name["jira-agent"]
    assert (jira["skip_kind"], jira["config_path"], jira["config_example"]) == (
        "config",
        "agents/jira/config.yaml",
        "agents/jira/config.example.yaml",
    )
    assert (by_name["wiki-agent"]["skip_kind"], by_name["wiki-agent"]["config_example"]) == (
        "config",
        "",
    ), "no example next to it: none is named"
    assert by_name["wiki-agent"]["config_path"] == "agents/wiki/config.yaml"
    assert (by_name["ollama"]["skip_kind"], by_name["ollama"]["config_path"]) == ("served", "")
    # Who serves a skipped address: Polder sends its requests there.
    assert (by_name["ollama"]["owner"], by_name["ollama"]["busy"]) == ("ollama (pid 9)", False)
    assert (by_name["llama-server"]["skip_kind"], by_name["llama-server"]["owner"]) == (
        "served",
        None,
    )
    assert (by_name["odd"]["skip_kind"], by_name["odd"]["owner"]) == ("served", None)
    assert sorted(asked) == [3000, 8080, 11434], "no lookup without a port"
    assert report["launch_id"] is True, "this run-all accepts --launch-id"
    for name in ("inference", "api"):
        assert (by_name[name]["skipped"], by_name[name]["skip_kind"]) == ("", "")
        assert (by_name[name]["config_path"], by_name[name]["config_example"]) == ("", "")
    assert "does not exist on this machine" in by_name["inference"]["prereqs"][0]
    assert (by_name["api"]["busy"], by_name["api"]["owner"]) == (True, "node (pid 7)")
    assert by_name["inference"]["busy"] is False
    json.dumps(report)  # what --preflight prints


def test_preflight_names_the_data_dir_config_with_a_data_dir(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    (repo / "agents" / "jira").mkdir(parents=True)
    (repo / "agents" / "jira" / "config.example.yaml").write_text("x: 1\n", encoding="utf-8")
    data = tmp_path / "Zoe Muller" / "App Data" / "Polder"
    monkeypatch.setattr(run_all, "REPO_ROOT", repo)
    monkeypatch.delenv("POLDER_JIRA_CONFIG", raising=False)
    monkeypatch.setenv("POLDER_DATA_DIR", str(data))
    monkeypatch.setattr(run_all, "load_section", lambda name, path=None: {})
    selected = [_spec("jira-agent", 9999, requires_config="agents/jira/config.yaml")]

    report = run_all.preflight_report(selected, "cpu-16gb", listening=lambda a: False)

    [jira] = report["services"]
    target = str(data / "config" / "agents" / "jira" / "config.yaml")
    assert jira["skipped"] == f"{target} does not exist"
    assert (jira["skip_kind"], jira["config_path"]) == ("config", target)
    assert jira["config_example"] == str(repo / "agents" / "jira" / "config.example.yaml")
    assert Path(jira["config_example"]).is_absolute()
    json.dumps(report)


def test_main_preflight_prints_json_and_starts_nothing(tmp_path, monkeypatch, capsys):
    config = tmp_path / "inventory.yaml"
    config.write_text(
        "services:\n  api:\n    type: command\n    argv: [x]\n    port: 3999\n    gateway: true\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(run_all, "run", lambda *a, **k: pytest.fail("must not start"))
    monkeypatch.setattr(run_all, "is_listening", lambda address, timeout_s=1.0: False)
    monkeypatch.delenv("POLDER_PROFILE", raising=False)
    monkeypatch.setattr(
        sys, "argv", ["run-all.py", "--config", str(config), "--no-env-file", "--preflight"]
    )

    assert run_all.main() == 0

    last = capsys.readouterr().out.strip().splitlines()[-1]
    report = json.loads(last)
    assert report["services"][0]["name"] == "api"
    assert report["gateway_url"].endswith(":3999/")
    assert report["launch_id"] is True


def test_main_passes_the_control_options_and_the_configured_grace(tmp_path, monkeypatch):
    config = tmp_path / "inventory.yaml"
    config.write_text(
        "shutdown:\n  grace_s: 7\n  step_s: 2\n"
        "services:\n  api:\n    type: command\n    argv: [x]\n    port: 3999\n    gateway: true\n",
        encoding="utf-8",
    )
    calls: list[tuple[Any, ...]] = []
    monkeypatch.setattr(run_all, "run", lambda *a, **k: calls.append((a, k)) or 0)
    monkeypatch.setattr(run_all, "load_section", lambda name, path=None: {})
    monkeypatch.delenv("POLDER_PROFILE", raising=False)
    argv = ["run-all.py", "--config", str(config), "--no-env-file", "--skip-build"]
    launch_id = "0123456789abcdef" * 2
    monkeypatch.setattr(
        sys, "argv", [*argv, "--detached", "--parent-pid", "4242", "--launch-id", launch_id]
    )

    assert run_all.main() == 0
    _args, kwargs = calls[-1]
    assert kwargs["shutdown_grace_s"] == 7
    control = kwargs["control"]
    assert (control.detached, control.parent_pid, control.step_s) == (True, 4242, 2)
    assert control.gateway_url == "http://127.0.0.1:3999/"
    assert control.launch_id == launch_id

    monkeypatch.setattr(sys, "argv", [*argv, "--no-control", "--shutdown-grace", "3"])
    assert run_all.main() == 0
    _args, kwargs = calls[-1]
    assert kwargs["shutdown_grace_s"] == 3
    assert kwargs["control"] is None


@pytest.mark.parametrize(
    "launch_id", ["not-hex-at-all-not-hex-at-all-xx", "ab" * 15, "AB" * 16, ""], ids=repr
)
def test_an_invalid_launch_id_is_refused(monkeypatch, capsys, launch_id):
    monkeypatch.setattr(run_all, "run", lambda *a, **k: pytest.fail("must not start"))
    monkeypatch.setattr(sys, "argv", ["run-all.py", "--no-env-file", "--launch-id", launch_id])

    with pytest.raises(SystemExit) as refused:
        run_all.main()

    assert refused.value.code == 2
    assert "argument --launch-id: must be 32 to 128 lowercase hex digits" in capsys.readouterr().err


def test_run_file_carries_the_launch_id(children, tmp_path):
    run_file = tmp_path / "run.json"
    control = _control(children, [_spec("api", 3000)], running=("api",))
    control.options.run_file = run_file
    control.options.launch_id = "fe" * 16

    assert control.open() is True
    try:
        written = json.loads(run_file.read_text(encoding="utf-8"))
    finally:
        control.finish(run_all.StopReport())
    assert written["launch_id"] == "fe" * 16
    assert written["pid"] == os.getpid()


def _completed(stdout: str) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], 0, stdout=stdout, stderr="")


def test_port_owner_on_posix_reads_lsof():
    calls: list[list[str]] = []

    def run(cmd, **kwargs):
        calls.append(cmd)
        return _completed("p4242\ncnode\nf23\n")

    owner = run_all.port_owner(3000, windows=False, run=run, which=lambda name: "/usr/sbin/lsof")

    assert owner == "node (pid 4242)"
    assert calls == [["/usr/sbin/lsof", "-nP", "-iTCP:3000", "-sTCP:LISTEN", "-Fpc"]]


def test_port_owner_without_lsof_or_with_a_failure_is_unknown():
    assert run_all.port_owner(3000, windows=False, which=lambda name: None) is None

    def broken(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, 3)

    assert run_all.port_owner(3000, windows=False, run=broken, which=lambda n: "lsof") is None


def test_port_owner_on_windows_reads_netstat_and_tasklist_in_any_language():
    netstat = (
        "\r\nActive Connections\r\n\r\n  Proto  Local Address  Foreign Address  State  PID\r\n"
        "  TCP    127.0.0.1:30000  0.0.0.0:0  ABHÖREN  11\r\n"
        "  TCP    127.0.0.1:3000   127.0.0.1:52000  HERGESTELLT  12\r\n"
        "  TCP    127.0.0.1:3000   0.0.0.0:0  ABHÖREN  4242\r\n"
    )
    tasklist = '"node.exe","4242","Console","1","80.000 K"\r\n'
    calls: list[list[str]] = []

    def run(cmd, **kwargs):
        calls.append(cmd)
        return _completed(netstat if cmd[0] == "netstat" else tasklist)

    assert run_all.port_owner(3000, windows=True, run=run) == "node.exe (pid 4242)"
    assert calls[1] == ["tasklist", "/FI", "PID eq 4242", "/FO", "CSV", "/NH"]


# ---------------------------------------------------------------------------
# Security review follow-ups
# ---------------------------------------------------------------------------


def test_a_finished_index_run_is_forgotten_and_never_signalled(children, monkeypatch):
    monkeypatch.delenv("POLDER_EXAMPLE_API_KEY", raising=False)
    _pipeline(monkeypatch, [])
    started, _events, _honors = children
    control = _control(children, [_spec(AGENT, 7777, index=INDEX)])
    control.index()
    run = control.index_runs[AGENT]
    started[-1].rc = 0  # the pipeline finished; its pid may be reused from now on

    control.tick()

    assert run.proc is None
    assert run not in control.stoppable
    status = control.status()[1]["index"][0]
    assert (status["state"], status["rc"]) == ("done", 0)


@posix_only
def test_only_groups_alive_when_the_stop_began_are_swept(tmp_path, monkeypatch, children):
    _free_ports(monkeypatch)
    started, _events, _honors = children
    swept: list[int] = []
    monkeypatch.setattr(run_all.os, "killpg", lambda pgid, sig: swept.append(pgid))
    run_file = tmp_path / "run.json"

    def stop():
        _wait_for(run_file)
        _wait_for_children(started, 2)  # the run file is there before the first one starts
        crashed = started[0]
        crashed.rc = 1  # crashed earlier: the supervisor loop forgets it
        time.sleep(0.8)
        return _call(json.loads(run_file.read_text(encoding="utf-8")), "POST", "/stop")

    def clean_exit(self):
        os.killpg(self.proc.pid, signal.SIGTERM)
        self.proc.rc = 0

    monkeypatch.setattr(run_all.Service, "request_clean_stop", clean_exit)
    thread, result = _in_background(stop, on_error=_interrupt_run_all)
    run_all.run(
        [_spec("fusion", 8001, restart="no"), _spec("api", 3000)],
        control=run_all.ControlOptions(detached=True, step_s=0.1, run_file=run_file),
    )
    _joined(thread, result)

    fusion, api = started
    # api: its stop signal, then the sweep of its group. fusion: never, its pid was reaped.
    assert swept == [api.pid, api.pid]
    assert fusion.pid not in swept


class _Redirect(http.server.BaseHTTPRequestHandler):
    target = ""

    def do_POST(self):
        self.send_response(307)
        self.send_header("Location", _Redirect.target)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):
        return


class _Collect(http.server.BaseHTTPRequestHandler):
    seen: ClassVar[list[dict[str, str]]] = []

    def do_POST(self):
        _Collect.seen.append(dict(self.headers))
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"{}")

    do_GET = do_POST

    def log_message(self, *args):
        return


@pytest.fixture
def redirect_pair():
    servers = [http.server.ThreadingHTTPServer(("127.0.0.1", 0), h) for h in (_Redirect, _Collect)]
    for server in servers:
        threading.Thread(target=server.serve_forever, daemon=True).start()
    _Collect.seen = []
    _Redirect.target = f"http://127.0.0.1:{servers[1].server_address[1]}/v1/admin/run"
    yield servers[0].server_address[1]
    for server in servers:
        server.shutdown()
        server.server_close()


def test_the_api_key_never_follows_a_redirect(redirect_pair):
    status, _body = run_all._post_loopback(
        f"http://127.0.0.1:{redirect_pair}/v1/admin/run", {"X-API-Key": "k-123"}
    )

    assert status == 307
    assert _Collect.seen == [], "nothing, and so no key, reached the redirect target"


def test_a_detached_console_is_quiet_once_the_daily_log_is_open(tmp_path, capsys):
    run_all.set_detached_console(True)
    try:
        run_all.emit("[run-all] before the log")
        sink = run_all.start_file_log(str(tmp_path), run_all.LoggingConfig(), "banner")
        run_all.emit("[fusion] a service line with document text")
    finally:
        run_all.set_log_sink(None)
        run_all.set_detached_console(False)
        run_all._early_lines = []

    out = capsys.readouterr().out
    assert "before the log" in out
    assert "document text" not in out
    assert sink is not None
    assert "document text" in "".join(p.read_text(encoding="utf-8") for p in tmp_path.glob("*.log"))


def test_a_detached_console_without_a_log_is_capped(capsys, monkeypatch):
    monkeypatch.setattr(run_all, "CONSOLE_CAP_BYTES", 100)
    run_all.set_detached_console(True)
    try:
        for n in range(50):
            run_all.emit(f"[svc] line {n:02d}")
    finally:
        run_all.set_detached_console(False)
        run_all._early_lines = []

    out = capsys.readouterr().out
    assert "line 00" in out
    assert "line 49" not in out
    assert out.count("console output capped") == 1
