"""Tests for the `polder` command against a fake supervisor.

The fake supervisor is run-all's real control channel (tools/control_channel.py) with a fake
controller behind it, and a run file in a temporary data directory. Nothing is started: run-all's
preflight answer and the detached start are injected.

    uv run pytest packages/launcher/tests/test_cli.py -q
"""

from __future__ import annotations

import http.server
import json
import os
import re
import stat
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, ClassVar

import pytest

from control_channel import ControlChannel, StopReport
from polder_launcher import cli, client, runall
from polder_launcher.cli import Context
from polder_launcher.layout import Installation
from polder_sdk import leftovers
from polder_sdk.leftovers import LeftoverCheckError, LeftoverGroup, Leftovers, StopOutcome
from polder_sdk.runfile import RunGroup, RunInfo, read_run_file, write_run_file

GATEWAY = "http://127.0.0.1:3000/"


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def installation(tmp_path) -> Installation:
    root = tmp_path / "polder"
    (root / "tools").mkdir(parents=True)
    (root / "tools" / "run-all.py").write_text("# stub\n", encoding="utf-8")
    return Installation(root=root, env={"POLDER_DATA_DIR": str(tmp_path / "data")})


class Recorder:
    def __init__(self) -> None:
        self.lines: list[str] = []
        self.opened: list[str] = []

    def out(self, text: str) -> None:
        self.lines.append(text)

    @property
    def text(self) -> str:
        return "\n".join(self.lines)


def _context(installation: Installation, recorder: Recorder, **overrides: Any) -> Context:
    clock = Clock()
    values: dict[str, Any] = {
        "load": lambda: installation,
        "run": _fail_run,
        "popen": _fail_popen,
        "open_browser": lambda url: recorder.opened.append(url) or True,
        "clock": clock,
        "sleep": clock.sleep,
        "out": recorder.out,
    }
    values.update(overrides)
    return Context(**values)


def _fail_run(*args: Any, **kwargs: Any) -> Any:
    raise AssertionError(f"unexpected subprocess.run {args}")


def _fail_popen(*args: Any, **kwargs: Any) -> Any:
    raise AssertionError(f"unexpected Popen {args}")


class FakeSupervisor:
    """The controller behind a real control channel."""

    def __init__(self, run_file: Path, log_dir: str = "", publish: bool = True) -> None:
        """``publish=False`` writes no run file yet: a start test does that from its popen."""
        self.run_file = run_file
        self.log_dir = log_dir
        self.calls: list[str] = []
        self.index_answer: tuple[int, dict[str, Any]] = (
            202,
            {"results": [{"service": "filesystem-agent", "status": "started", "via": "agent"}]},
        )
        self.services: list[dict[str, Any]] = [
            {"name": "inference", "state": "running", "health": "down", "port": 8005},
            {"name": "api", "state": "running", "health": "ok", "port": 3000},
        ]
        self.skipped: list[dict[str, str]] = [
            {"name": "jira-agent", "reason": "agents/jira/config.yaml does not exist"}
        ]
        self.channel = ControlChannel(self)
        if publish:
            self.publish()
        self.channel.start()

    def publish(self, launch_id: str = "") -> None:
        """Write the run file that names this supervisor's channel."""
        write_run_file(
            self.run_file,
            RunInfo(
                pid=os.getpid(),
                port=self.channel.port,
                token=self.channel.token,
                started_at="2026-11-14T10:00:00+01:00",
                profile="cpu-16gb",
                gateway_url=GATEWAY,
                detached=True,
                grace_s=2.0,
                log_dir=self.log_dir,
                launch_id=launch_id,
            ),
        )

    def status(self) -> tuple[int, dict[str, Any]]:
        self.calls.append("status")
        return 200, {
            "supervisor": {
                "pid": os.getpid(),
                "started_at": "2026-11-14T10:00:00+01:00",
                "profile": "cpu-16gb",
                "state": "running",
                "log_dir": "/logs",
            },
            "gateway_url": GATEWAY,
            "services": self.services,
            "skipped": self.skipped,
            "index": [{"service": "filesystem-agent", "via": "pipeline", "state": "done", "rc": 0}],
        }

    def stop(self, reason: str) -> tuple[int, dict[str, Any]]:
        self.calls.append(f"stop:{reason}")
        self.run_file.unlink()
        report = StopReport(reason=reason, clean=["api", "inference"], killed=["rerank"])
        return 200, {"status": "stopped", "report": report.to_dict()}

    def index(self, retry_failed: bool = False) -> tuple[int, dict[str, Any]]:
        self.calls.append("index:retry-failed" if retry_failed else "index")
        return self.index_answer

    def close(self) -> None:
        self.channel.close()


@pytest.fixture
def supervisor(installation):
    fake = FakeSupervisor(installation.run_file)
    yield fake
    fake.close()


# ---------------------------------------------------------------------------
# status, stop, index
# ---------------------------------------------------------------------------


def test_status_shows_services_skips_and_index_runs(installation, supervisor):
    recorder = Recorder()

    code = cli.main(["status"], _context(installation, recorder))

    assert code == cli.EXIT_OK
    assert supervisor.calls == ["status"]
    text = recorder.text
    assert f"Polder is running (pid {os.getpid()}, profile cpu-16gb" in text
    assert f"Address: {GATEWAY}" in text
    assert "inference            running     no       8005" in text
    assert "api                  running     yes      3000" in text
    assert "jira-agent does not run: agents/jira/config.yaml does not exist" in text
    assert "Indexing filesystem-agent (as a pipeline run): done, exit code 0" in text
    assert supervisor.channel.token not in text


IDENTITY_ERROR = (
    "[cause]: Error: identity.keycloak.enabled is not true, which leaves /api/* unauthenticated. "
    "Enable Keycloak sign-in, or set identity.allowAnonymousIdentity: true to run single-user."
)


def test_status_shows_the_last_error_of_a_service_that_does_not_answer(installation, supervisor):
    supervisor.services = [
        {
            "name": "fusion",
            "state": "running",
            "health": "ok",
            "port": 8001,
            "last_error": "Error: hiccup",
        },
        {
            "name": "api",
            "state": "restarting",
            "health": "down",
            "port": 3000,
            "last_error": IDENTITY_ERROR,
            "up_s": 4.2,
        },
    ]
    recorder = Recorder()

    assert cli.main(["status"], _context(installation, recorder)) == cli.EXIT_OK
    assert "  api                  restarting  no       3000" in recorder.lines
    assert f"    last error: {IDENTITY_ERROR}" in recorder.lines
    # A service that answers keeps its old line: an error it printed once is not news.
    assert "hiccup" not in recorder.text


def test_status_of_an_older_run_all_without_last_error_is_unchanged(installation, supervisor):
    supervisor.services = [
        {"name": "inference", "state": "running", "health": "down", "port": 8005},
        {"name": "api", "state": "stays down", "health": "down", "port": 3000},
    ]
    recorder = Recorder()

    assert cli.main(["status"], _context(installation, recorder)) == cli.EXIT_OK
    table = recorder.lines[recorder.lines.index(f"Address: {GATEWAY}") + 1 :][:4]
    assert table == [
        f"  {'service':<20} {'state':<11} {'answers':<8} port",
        "  inference            running     no       8005",
        "  api                  stays down  no       3000",
        "  jira-agent does not run: agents/jira/config.yaml does not exist",
    ]
    assert "last error" not in recorder.text


def test_status_marks_an_error_from_the_previous_start(installation, supervisor):
    supervisor.services = [
        {
            "name": "api",
            "state": "running",
            "health": "down",
            "port": 3000,
            "last_error": IDENTITY_ERROR,
            "last_error_from_previous_start": True,
            "up_s": 3,
        }
    ]
    recorder = Recorder()

    assert cli.main(["status"], _context(installation, recorder)) == cli.EXIT_OK
    assert f"    last error (previous start): {IDENTITY_ERROR}" in recorder.lines


def test_status_strips_control_characters_from_the_last_error(installation, supervisor):
    supervisor.services = [
        {
            "name": "api",
            "state": "running",
            "health": "down",
            "port": 3000,
            "last_error": "Error: \x1b]0;owned\x07boom",
        }
    ]
    recorder = Recorder()

    assert cli.main(["status"], _context(installation, recorder)) == cli.EXIT_OK
    assert "    last error: Error: ]0;ownedboom" in recorder.lines


def test_status_when_nothing_runs_exits_3(installation):
    recorder = Recorder()

    assert cli.main(["status"], _context(installation, recorder)) == cli.EXIT_NOT_RUNNING
    assert recorder.lines == ["Polder is not running."]


def test_status_names_a_stale_run_file(installation):
    write_run_file(installation.run_file, RunInfo(pid=_finished_pid(), port=1, token="x"))
    recorder = Recorder()

    assert cli.main(["status"], _context(installation, recorder)) == cli.EXIT_NOT_RUNNING
    assert "left behind" in recorder.text
    assert "uv run polder start` removes it" in recorder.text


def _finished_pid() -> int:
    done = subprocess.run(
        [sys.executable, "-c", "import os; print(os.getpid())"],
        capture_output=True,
        text=True,
        check=True,
    )
    return int(done.stdout)


def test_stop_reports_what_stopped_cleanly_and_what_was_killed(
    installation, supervisor, monkeypatch
):
    monkeypatch.setattr(cli, "pid_alive", lambda pid: False)  # the supervisor has exited
    recorder = Recorder()

    code = cli.main(["stop"], _context(installation, recorder))

    assert code == cli.EXIT_OK
    assert supervisor.calls == ["stop:polder stop"]
    assert "Stopped cleanly: api, inference" in recorder.text
    assert "Had to be stopped hard after the grace period: rerank" in recorder.text
    assert recorder.lines[-1] == "Polder has stopped."


def test_stop_says_so_when_the_supervisor_does_not_exit(installation, supervisor, monkeypatch):
    monkeypatch.setattr(cli, "pid_alive", lambda pid: True)
    recorder = Recorder()

    assert cli.main(["stop"], _context(installation, recorder)) == cli.EXIT_FAILED
    assert "is still running" in recorder.text


def test_stop_without_polder_removes_a_stale_run_file(installation):
    write_run_file(installation.run_file, RunInfo(pid=_finished_pid(), port=1, token="x"))
    recorder = Recorder()

    assert cli.main(["stop"], _context(installation, recorder)) == cli.EXIT_OK
    assert not installation.run_file.exists()
    assert "removed a leftover run file" in recorder.text


# ---------------------------------------------------------------------------
# What a crashed supervisor left behind (ADR 0016)
# ---------------------------------------------------------------------------

LEFTOVERS = Leftovers(
    4000,
    (
        LeftoverGroup(4300, "api", "node"),
        LeftoverGroup(4100, "inference", "llama-server"),
        LeftoverGroup(4400, "", "python3.12"),
    ),
)
SHOWN = "api (node), inference (llama-server), process group 4400 (python3.12)"


def _crashed_run(installation: Installation) -> RunInfo:
    """The run file of a supervisor that was killed while its services ran."""
    info = RunInfo(
        pid=_finished_pid(),
        port=1,
        token="x",
        session=True,
        groups=(RunGroup("inference", 4100), RunGroup("api", 4300)),
        grace_s=5.0,
    )
    write_run_file(installation.run_file, info)
    return info


def _no_stop(found: Leftovers, grace_s: float) -> StopOutcome:
    raise AssertionError("nothing may be stopped")


def test_status_names_the_leftovers_and_says_polder_stop(installation):
    info = _crashed_run(installation)
    asked: list[RunInfo] = []
    recorder = Recorder()
    ctx = _context(
        installation,
        recorder,
        find_leftovers=lambda found: asked.append(found) or LEFTOVERS,
        stop_leftovers=_no_stop,
    )

    assert cli.main(["status"], ctx) == cli.EXIT_NOT_RUNNING
    assert asked == [info]
    assert SHOWN in recorder.text, "each group with the command name of its leader"
    assert f"(pid {info.pid})" in recorder.text
    assert "`uv run polder stop`" in recorder.text
    assert installation.run_file.exists()


def test_status_strips_control_characters_from_leftover_names(installation):
    _crashed_run(installation)
    planted = Leftovers(4000, (LeftoverGroup(4300, "api\x1b]0;owned\x07"),))
    recorder = Recorder()

    cli.main(["status"], _context(installation, recorder, find_leftovers=lambda found: planted))

    assert "\x1b" not in recorder.text
    assert "\x07" not in recorder.text


def test_status_says_why_it_did_not_look_after_a_restart(installation):
    _crashed_run(installation)
    recorder = Recorder()
    skipped = Leftovers(skipped=leftovers.SKIP_OTHER_BOOT)
    ctx = _context(installation, recorder, find_leftovers=lambda found: skipped)

    assert cli.main(["status"], ctx) == cli.EXIT_NOT_RUNNING
    assert "uv run polder start` removes it" in recorder.text
    assert f"Polder does not look for processes that run left running: {skipped.skipped}." in (
        recorder.lines
    )


def test_status_says_when_the_processes_cannot_be_checked(installation):
    _crashed_run(installation)
    recorder = Recorder()

    def broken(found: RunInfo) -> Leftovers:
        raise LeftoverCheckError("/bin/ps failed (exit code 1)")

    ctx = _context(installation, recorder, find_leftovers=broken)

    assert cli.main(["status"], ctx) == cli.EXIT_NOT_RUNNING
    assert recorder.lines[-1] == (
        "Polder could not check whether that run left processes running: "
        "/bin/ps failed (exit code 1)"
    )
    assert "removes it" not in recorder.text, "start keeps the file when it cannot check"


def test_status_without_leftovers_says_what_it_said_before(installation):
    _crashed_run(installation)
    recorder = Recorder()
    ctx = _context(installation, recorder, find_leftovers=lambda found: Leftovers())

    assert cli.main(["status"], ctx) == cli.EXIT_NOT_RUNNING
    assert "left behind" in recorder.text
    assert "uv run polder start` removes it" in recorder.text


def test_stop_stops_the_leftovers_then_removes_the_run_file(installation):
    _crashed_run(installation)
    calls: list[tuple[Leftovers, float, bool]] = []

    def stop(found: Leftovers, grace_s: float) -> StopOutcome:
        calls.append((found, grace_s, installation.run_file.exists()))
        return StopOutcome(clean=["api", "inference"], killed=["process group 4400"])

    recorder = Recorder()
    ctx = _context(
        installation, recorder, find_leftovers=lambda found: LEFTOVERS, stop_leftovers=stop
    )

    assert cli.main(["stop"], ctx) == cli.EXIT_OK
    assert calls == [(LEFTOVERS, 5.0, True)], "the run file is removed only afterwards"
    assert not installation.run_file.exists()
    assert "Stopped cleanly: api, inference" in recorder.text
    assert "Had to be stopped hard after the grace period: process group 4400" in recorder.text
    assert recorder.lines[-1] == "Polder has stopped."
    # The grace period from run.json, and the wait after SIGKILL.
    assert f"takes up to {5 + leftovers.KILL_WAIT_S:.0f} seconds" in recorder.text


def test_stop_keeps_the_run_file_when_the_stop_cannot_finish(installation):
    _crashed_run(installation)

    def broken(found: Leftovers, grace_s: float) -> StopOutcome:
        raise LeftoverCheckError("/bin/ps failed (exit code 1)")

    recorder = Recorder()
    ctx = _context(
        installation, recorder, find_leftovers=lambda found: LEFTOVERS, stop_leftovers=broken
    )

    assert cli.main(["stop"], ctx) == cli.EXIT_FAILED
    assert installation.run_file.exists(), "a retry must still find the run"
    assert "Polder could not finish stopping them: /bin/ps failed (exit code 1)" in recorder.text
    assert "`uv run polder stop` can try again" in recorder.text


def test_stop_of_a_run_from_another_boot_only_removes_the_run_file(installation):
    _crashed_run(installation)
    recorder = Recorder()
    skipped = Leftovers(skipped=leftovers.SKIP_OTHER_BOOT)
    ctx = _context(
        installation, recorder, find_leftovers=lambda found: skipped, stop_leftovers=_no_stop
    )

    assert cli.main(["stop"], ctx) == cli.EXIT_OK
    assert not installation.run_file.exists()
    assert f"Polder does not look for processes that run left running: {skipped.skipped}." in (
        recorder.lines
    )


def test_stop_keeps_the_run_file_when_a_leftover_survives(installation):
    _crashed_run(installation)
    recorder = Recorder()
    ctx = _context(
        installation,
        recorder,
        find_leftovers=lambda found: LEFTOVERS,
        stop_leftovers=lambda found, grace_s: StopOutcome(clean=["api"], survived=["inference"]),
    )

    assert cli.main(["stop"], ctx) == cli.EXIT_FAILED
    assert installation.run_file.exists(), "a retry must still find the run"
    assert "Still running: inference" in recorder.text
    assert "`uv run polder stop`" in recorder.text


def test_stop_keeps_the_run_file_when_the_processes_cannot_be_checked(installation):
    _crashed_run(installation)

    def broken(found: RunInfo) -> Leftovers:
        raise LeftoverCheckError("/bin/ps failed (exit code 1)")

    recorder = Recorder()
    ctx = _context(installation, recorder, find_leftovers=broken, stop_leftovers=_no_stop)

    assert cli.main(["stop"], ctx) == cli.EXIT_FAILED
    assert installation.run_file.exists()
    assert "/bin/ps failed (exit code 1)" in recorder.text


def _start_after_a_crash(
    installation: Installation,
    recorder: Recorder,
    monkeypatch,
    outcome: StopOutcome | Exception,
    find: Any = None,
    api: dict[str, Any] | None = None,
) -> tuple[int, list[str]]:
    """`polder start` with a crashed run's leftovers; returns its code and what ran in order.

    ``outcome`` is what the stop returns, or raises; ``find`` replaces the lookup.
    """
    _crashed_run(installation)
    order: list[str] = []
    preflight, _calls = _preflight_run(_report(api or _svc("api", 3000)))

    def run(cmd, **kwargs):
        order.append("preflight")
        order.append(f"run file {'kept' if installation.run_file.exists() else 'removed'}")
        return preflight(cmd, **kwargs)

    def stop(found: Leftovers, grace_s: float) -> StopOutcome:
        order.append("stop")
        assert installation.run_file.exists(), "the run file is the record of the run"
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def popen(cmd, **kwargs):
        order.append("spawn")
        child = Spawned(pid=os.getpid())
        write_run_file(
            installation.run_file,
            RunInfo(pid=child.pid, port=1, token="t", launch_id=_launch_id(cmd)),
        )
        return child

    monkeypatch.setattr(cli, "gateway_ready", lambda url: True)
    ctx = _context(
        installation,
        recorder,
        run=run,
        popen=popen,
        find_leftovers=find or (lambda found: LEFTOVERS),
        stop_leftovers=stop,
    )
    return cli.main(["start", "--no-browser"], ctx), order


def test_start_stops_verified_leftovers_before_the_preflight_and_continues(
    installation, monkeypatch
):
    recorder = Recorder()

    code, order = _start_after_a_crash(
        installation, recorder, monkeypatch, StopOutcome(clean=LEFTOVERS.names)
    )

    assert code == cli.EXIT_OK
    assert order == ["stop", "preflight", "run file removed", "spawn"]
    assert SHOWN in recorder.text
    assert "Stopped cleanly: api, inference, process group 4400" in recorder.text
    assert "Polder is ready" in recorder.text


def test_start_does_not_go_on_when_a_leftover_survives(installation, monkeypatch):
    recorder = Recorder()

    code, order = _start_after_a_crash(
        installation, recorder, monkeypatch, StopOutcome(survived=["api"])
    )

    assert code == cli.EXIT_FAILED
    assert order == ["stop"]
    assert installation.run_file.exists()
    assert "Still running: api" in recorder.text


def test_start_does_not_go_on_when_the_stop_cannot_finish(installation, monkeypatch):
    recorder = Recorder()

    code, order = _start_after_a_crash(
        installation, recorder, monkeypatch, LeftoverCheckError("/bin/ps failed (exit code 1)")
    )

    assert code == cli.EXIT_FAILED
    assert order == ["stop"]
    assert installation.run_file.exists()
    assert "Polder could not finish stopping them: /bin/ps failed (exit code 1)" in recorder.text
    assert recorder.lines[-1] == "Polder did not start."


def test_start_keeps_the_run_file_when_the_processes_cannot_be_checked(installation, monkeypatch):
    recorder = Recorder()

    def broken(found: RunInfo) -> Leftovers:
        raise LeftoverCheckError("/bin/ps failed (exit code 1)")

    code, order = _start_after_a_crash(
        installation,
        recorder,
        monkeypatch,
        StopOutcome(),
        find=broken,
        api=_svc("api", 3000, busy=True, owner="node (pid 4301)"),
    )

    assert code == cli.EXIT_NOT_RUNNING
    assert order == ["preflight", "run file kept"]
    assert installation.run_file.exists(), "the only record of the run stays for `polder stop`"
    assert (
        "Warning: Polder could not check whether an earlier run left processes running: "
        "/bin/ps failed (exit code 1)" in recorder.text
    )
    assert "Removed a run file" not in recorder.text
    assert "Port 3000 is taken by node (pid 4301)" in recorder.text
    assert "uv run polder stop" in recorder.text


def test_start_after_a_restart_removes_the_run_file_and_says_why(installation, monkeypatch):
    recorder = Recorder()
    skipped = Leftovers(skipped=leftovers.SKIP_OTHER_BOOT)

    code, order = _start_after_a_crash(
        installation, recorder, monkeypatch, StopOutcome(), find=lambda found: skipped
    )

    assert code == cli.EXIT_OK
    assert order == ["preflight", "run file removed", "spawn"]
    assert f"Polder does not look for processes that run left running: {skipped.skipped}." in (
        recorder.lines
    )


def test_index_reports_the_started_run(installation, supervisor):
    recorder = Recorder()

    assert cli.main(["index"], _context(installation, recorder)) == cli.EXIT_OK
    assert "Indexing filesystem-agent started (through the running agent)." in recorder.text


def test_a_plain_index_does_not_ask_to_retry(installation, supervisor):
    assert cli.main(["index"], _context(installation, Recorder())) == cli.EXIT_OK
    assert supervisor.calls[-1] == "index"


def test_index_retry_failed_asks_the_supervisor_and_says_how_many_files(installation, supervisor):
    supervisor.index_answer = (
        202,
        {
            "results": [
                {
                    "service": "filesystem-agent",
                    "status": "started",
                    "via": "agent",
                    "files_to_retry": 3,
                }
            ],
            "retry_failed": True,
        },
    )
    recorder = Recorder()

    assert cli.main(["index", "--retry-failed"], _context(installation, recorder)) == cli.EXIT_OK

    assert supervisor.calls[-1] == "index:retry-failed"
    assert (
        "Indexing filesystem-agent started (through the running agent). It retries 3 failed files."
        in recorder.text
    )
    assert "does not retry failed files" not in recorder.text


def test_index_retry_failed_says_one_file_in_the_singular(installation, supervisor):
    supervisor.index_answer = (
        202,
        {
            "results": [{"service": "a", "status": "started", "via": "agent", "files_to_retry": 1}],
            "retry_failed": True,
        },
    )
    recorder = Recorder()

    cli.main(["index", "--retry-failed"], _context(installation, recorder))

    assert "It retries 1 failed file." in recorder.text


def test_index_retry_failed_on_a_run_that_is_already_going_says_to_run_again(
    installation, supervisor
):
    supervisor.index_answer = (
        200,
        {
            "results": [{"service": "filesystem-agent", "status": "already-running"}],
            "retry_failed": True,
        },
    )
    recorder = Recorder()

    assert cli.main(["index", "--retry-failed"], _context(installation, recorder)) == cli.EXIT_OK

    assert (
        "filesystem-agent is already indexing. Run this again when it is done to retry the "
        "files that failed." in recorder.text
    )


def test_index_retry_failed_warns_when_an_older_supervisor_ignored_it(installation, supervisor):
    # The default answer has no `retry_failed`: what a supervisor without #402 sends.
    recorder = Recorder()

    assert cli.main(["index", "--retry-failed"], _context(installation, recorder)) == cli.EXIT_OK

    assert "does not retry failed files; it started a plain run" in recorder.text


def test_index_retry_failed_names_an_agent_that_cannot_retry(installation, supervisor):
    supervisor.index_answer = (
        409,
        {
            "error": "no agent could start indexing: x: it cannot retry failed files",
            "results": [
                {"service": "x", "status": "failed", "error": "it cannot retry failed files"}
            ],
        },
    )
    recorder = Recorder()

    assert (
        cli.main(["index", "--retry-failed"], _context(installation, recorder)) == cli.EXIT_FAILED
    )
    assert recorder.lines == ["Cannot index x: it cannot retry failed files"]


def test_index_explains_why_it_cannot_run(installation, supervisor):
    supervisor.index_answer = (409, {"error": "no agent that can index runs in this Polder"})
    recorder = Recorder()

    assert cli.main(["index"], _context(installation, recorder)) == cli.EXIT_FAILED
    assert recorder.lines == ["Cannot index: no agent that can index runs in this Polder"]


def test_index_names_an_agent_that_does_not_run(installation, supervisor):
    # An older run-all: the reasons only in `results`.
    supervisor.index_answer = (
        409,
        {"results": [{"service": "filesystem-agent", "status": "not-running", "error": "why"}]},
    )
    recorder = Recorder()

    assert cli.main(["index"], _context(installation, recorder)) == cli.EXIT_FAILED
    assert recorder.lines == ["Cannot index filesystem-agent: why"]


def test_a_refused_index_names_each_agent_once_without_the_summary(installation, supervisor):
    supervisor.index_answer = (
        409,
        {
            "error": "no agent could start indexing: filesystem-agent: why; notes-agent: off",
            "results": [
                {"service": "filesystem-agent", "status": "not-running", "error": "why"},
                {"service": "notes-agent", "status": "not-running", "error": "off"},
            ],
        },
    )
    recorder = Recorder()

    assert cli.main(["index"], _context(installation, recorder)) == cli.EXIT_FAILED
    assert recorder.lines == [
        "Cannot index filesystem-agent: why",
        "Cannot index notes-agent: off",
    ]


def test_index_without_polder_says_to_start_it(installation):
    recorder = Recorder()

    assert cli.main(["index"], _context(installation, recorder)) == cli.EXIT_NOT_RUNNING
    assert "Start it first with `uv run polder start`." in recorder.text


# ---------------------------------------------------------------------------
# start
# ---------------------------------------------------------------------------


def _preflight_run(report: dict[str, Any] | None, rc: int = 0, stderr: str = ""):
    calls: list[list[str]] = []

    def run(cmd, **kwargs):
        calls.append(cmd)
        stdout = "[run-all] profile: cpu-16gb\n" + (json.dumps(report) if report else "")
        return subprocess.CompletedProcess(cmd, rc, stdout=stdout, stderr=stderr)

    return run, calls


def _report(*services: dict[str, Any], launch_id: bool = True) -> dict[str, Any]:
    """A preflight answer; ``launch_id=False`` is an older run-all without --launch-id."""
    report: dict[str, Any] = {
        "profile": "cpu-16gb",
        "gateway_url": GATEWAY,
        "services": list(services),
    }
    if launch_id:
        report["launch_id"] = True
    return report


def _svc(name: str, port: int, **extra: Any) -> dict[str, Any]:
    return {
        "name": name,
        "port": port,
        "skipped": "",
        "prereqs": [],
        "busy": False,
        "owner": None,
        **extra,
    }


class Spawned:
    def __init__(self, pid: int) -> None:
        self.pid = pid
        self.rc: int | None = None

    def poll(self) -> int | None:
        return self.rc


def _launch_id(cmd: list[str]) -> str:
    """The --launch-id the launcher passed to run-all."""
    return cmd[cmd.index("--launch-id") + 1]


def test_start_runs_run_all_detached_waits_for_the_gateway_and_opens_it(installation, monkeypatch):
    recorder = Recorder()
    run, calls = _preflight_run(_report(_svc("api", 3000)))
    spawned: list[tuple[list[str], dict[str, Any]]] = []

    def popen(cmd, **kwargs):
        spawned.append((cmd, kwargs))
        child = Spawned(pid=os.getpid())
        # What run-all does once the channel is open.
        write_run_file(
            installation.run_file,
            RunInfo(pid=child.pid, port=1, token="t", launch_id=_launch_id(cmd)),
        )
        return child

    ready = iter([False, False, True])
    monkeypatch.setattr(cli, "gateway_ready", lambda url: next(ready))
    ctx = _context(installation, recorder, run=run, popen=popen)

    code = cli.main(["start", "--profile", "cpu-16gb"], ctx)

    assert code == cli.EXIT_OK
    assert calls[0][2:] == ["--preflight", "--profile", "cpu-16gb"]
    cmd, kwargs = spawned[0]
    assert re.fullmatch(r"[0-9a-f]{32}", _launch_id(cmd))
    assert cmd[2:] == [
        "--detached",
        "--log-dir",
        str(installation.log_dir),
        "--launch-id",
        _launch_id(cmd),
        "--profile",
        "cpu-16gb",
    ]
    if os.name != "nt":
        assert kwargs["start_new_session"] is True
    assert kwargs["stdin"] is subprocess.DEVNULL
    assert f"Polder is ready: {GATEWAY}" in recorder.text
    assert recorder.opened == [GATEWAY]


def test_start_accepts_its_own_run_file_whatever_the_pid(installation, monkeypatch):
    # On Windows the venv's python.exe runs run-all as a child: the run file names another pid.
    recorder = Recorder()
    run, _calls = _preflight_run(_report(_svc("api", 3000)))

    def popen(cmd, **kwargs):
        write_run_file(
            installation.run_file,
            RunInfo(pid=os.getpid(), port=1, token="t", launch_id=_launch_id(cmd)),
        )
        return Spawned(pid=os.getpid() + 1)

    monkeypatch.setattr(cli, "gateway_ready", lambda url: True)
    ctx = _context(installation, recorder, run=run, popen=popen)

    assert cli.main(["start", "--no-browser"], ctx) == cli.EXIT_OK
    assert f"Polder is ready: {GATEWAY}" in recorder.text


@pytest.mark.parametrize("other", ["0" * 32, ""], ids=["another-launch", "no-launch-id"])
def test_start_ignores_a_run_file_from_another_launch(installation, monkeypatch, other):
    # Even with the pid of the process it started: only the launch id counts.
    recorder = Recorder()
    run, _calls = _preflight_run(_report(_svc("api", 3000)))

    def popen(cmd, **kwargs):
        child = Spawned(pid=os.getpid())
        write_run_file(
            installation.run_file, RunInfo(pid=child.pid, port=1, token="t", launch_id=other)
        )
        return child

    monkeypatch.setattr(cli, "gateway_ready", lambda url: True)
    ctx = _context(installation, recorder, run=run, popen=popen)

    code = cli.main(["start", "--no-browser", "--timeout", "20"], ctx)

    assert code == cli.EXIT_FAILED
    assert "Polder is ready" not in recorder.text
    assert "Still starting (preparing the services)..." in recorder.text
    assert "keeps going in the background" in recorder.text


@pytest.mark.parametrize("capability", [None, False, "yes", 1], ids=repr)
def test_an_older_run_all_gets_no_launch_id_and_is_known_by_its_pid(
    installation, monkeypatch, capability
):
    # Reached through POLDER_ROOT, a run-all without --launch-id would exit 2 on the flag.
    recorder = Recorder()
    report = _report(_svc("api", 3000), launch_id=False)
    if capability is not None:
        report["launch_id"] = capability  # only a JSON true counts
    run, _calls = _preflight_run(report)
    spawned: list[list[str]] = []

    def popen(cmd, **kwargs):
        spawned.append(cmd)
        child = Spawned(pid=os.getpid())
        write_run_file(installation.run_file, RunInfo(pid=child.pid, port=1, token="t"))
        return child

    monkeypatch.setattr(cli, "gateway_ready", lambda url: True)
    ctx = _context(installation, recorder, run=run, popen=popen)

    assert cli.main(["start", "--no-browser"], ctx) == cli.EXIT_OK
    assert "--launch-id" not in spawned[0]
    assert f"Polder is ready: {GATEWAY}" in recorder.text


def test_an_older_run_all_with_another_pid_is_not_taken_for_this_start(installation, monkeypatch):
    recorder = Recorder()
    run, _calls = _preflight_run(_report(_svc("api", 3000), launch_id=False))

    def popen(cmd, **kwargs):
        write_run_file(installation.run_file, RunInfo(pid=os.getpid(), port=1, token="t"))
        return Spawned(pid=os.getpid() + 1)

    monkeypatch.setattr(cli, "gateway_ready", lambda url: True)
    ctx = _context(installation, recorder, run=run, popen=popen)

    assert cli.main(["start", "--no-browser", "--timeout", "20"], ctx) == cli.EXIT_FAILED
    assert "Polder is ready" not in recorder.text


def test_is_mine_never_falls_back_to_the_pid_with_a_launch_id():
    info = RunInfo(pid=42, port=1, token="t", launch_id="")
    assert cli._is_mine(info, "ab" * 16, 42) is False
    assert cli._is_mine(info, "", 42) is True
    assert cli._is_mine(info, "", 43) is False
    assert cli._is_mine(None, "", 42) is False
    mine = RunInfo(pid=7, port=1, token="t", launch_id="ab" * 16)
    assert cli._is_mine(mine, "ab" * 16, 42) is True


def test_each_start_has_a_new_launch_id(installation):
    run, _calls = _preflight_run(_report(_svc("api", 3000)))
    ids: list[str] = []

    def popen(cmd, **kwargs):
        ids.append(_launch_id(cmd))
        return Spawned(pid=1)

    for _ in range(2):
        ctx = _context(installation, Recorder(), run=run, popen=popen)
        cli.main(["start", "--no-browser", "--timeout", "1"], ctx)

    assert len(ids) == 2
    assert ids[0] != ids[1]
    assert all(re.fullmatch(r"[0-9a-f]{32}", value) for value in ids)


def test_start_uses_the_recorded_profile_by_default(installation):
    state = installation.state_file
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text(json.dumps({"profile": {"id": "cpu-16gb"}}), encoding="utf-8")

    assert runall.profile_args(installation, None) == ["--profile", "auto"]


def test_without_a_recorded_profile_run_all_chooses(installation):
    assert runall.profile_args(installation, None) == []


def test_start_refuses_when_a_port_is_taken_and_names_the_owner(installation):
    recorder = Recorder()
    run, _calls = _preflight_run(
        _report(_svc("api", 3000, busy=True, owner="node (pid 4242)"), _svc("fusion", 8001))
    )

    code = cli.main(["start"], _context(installation, recorder, run=run))

    assert code == cli.EXIT_NOT_RUNNING
    assert "Port 3000 is taken by node (pid 4242); api needs it." in recorder.text
    assert "uv run polder stop" in recorder.text
    assert "8001" not in recorder.text


def test_start_shows_run_alls_errors_when_the_preflight_fails(installation):
    recorder = Recorder()
    run, _calls = _preflight_run(
        None, rc=1, stderr="[run-all] ERROR: --profile auto: no profile recorded\n"
    )

    assert cli.main(["start"], _context(installation, recorder, run=run)) == cli.EXIT_FAILED
    assert "[run-all] ERROR: --profile auto: no profile recorded" in recorder.text
    assert "uv run polder doctor" in recorder.text


def test_start_shows_the_last_lines_when_run_all_stops_early(installation):
    recorder = Recorder()
    run, _calls = _preflight_run(_report(_svc("api", 3000)))
    child = Spawned(pid=1)

    def popen(cmd, **kwargs):
        kwargs["stdout"].write(b"[run-all] ERROR: web app: the build failed (rc=1)\n")
        child.rc = 1
        return child

    code = cli.main(["start"], _context(installation, recorder, run=run, popen=popen))

    assert code == cli.EXIT_FAILED
    assert "Polder stopped while starting (exit code 1)" in recorder.text
    assert "  [run-all] ERROR: web app: the build failed (rc=1)" in recorder.lines


def test_start_gives_up_waiting_but_leaves_polder_starting(installation, monkeypatch):
    recorder = Recorder()
    run, _calls = _preflight_run(_report(_svc("api", 3000)))
    monkeypatch.setattr(cli, "gateway_ready", lambda url: False)

    code = cli.main(
        ["start", "--timeout", "20", "--no-browser"],
        _context(installation, recorder, run=run, popen=lambda cmd, **kw: Spawned(pid=1)),
    )

    assert code == cli.EXIT_FAILED
    assert "Still starting (preparing the services)..." in recorder.text
    assert "keeps going in the background" in recorder.text
    assert recorder.opened == []


@pytest.fixture
def starting(installation):
    """A supervisor that publishes its run file only when the launcher starts it."""
    fake = FakeSupervisor(installation.run_file, publish=False)
    yield fake
    fake.close()


def _start_with(
    installation,
    recorder,
    fake: FakeSupervisor,
    monkeypatch,
    timeout: str = "60",
    gateway_answers: bool = False,
):
    """Run `polder start` against ``fake``; ``gateway_answers`` is its health check's answer.

    Without a recorded profile (see ``_record``) the start runs in setup mode.
    """
    run, _calls = _preflight_run(_report(_svc("fusion", 8001), _svc("api", 3000)))

    def popen(cmd, **kwargs):
        fake.publish(_launch_id(cmd))
        return Spawned(pid=os.getpid())

    monkeypatch.setattr(cli, "gateway_ready", lambda url: gateway_answers)
    ctx = _context(installation, recorder, run=run, popen=popen)
    code = cli.main(["start", "--no-browser", "--timeout", timeout], ctx)
    return code, ctx.clock()


def _gateway(state: str, **extra: Any) -> list[dict[str, Any]]:
    return [
        {"name": "fusion", "state": "running", "health": "ok", "port": 8001, "last_error": ""},
        {"name": "api", "state": state, "health": "down", "port": 3000, **extra},
    ]


def test_start_progress_names_the_gateways_last_error(installation, starting, monkeypatch):
    starting.services = _gateway("running", last_error=IDENTITY_ERROR, up_s=3)
    recorder = Recorder()

    code, _elapsed = _start_with(installation, recorder, starting, monkeypatch, timeout="20")

    # Log text alone never ends the wait: the gateway still runs.
    assert code == cli.EXIT_FAILED
    assert "keeps going in the background" in recorder.text
    assert "Still starting: 1 of 2 services answer..." in recorder.lines
    assert f"  The gateway (api) does not answer yet; its last error: {IDENTITY_ERROR}" in (
        recorder.lines
    )


@pytest.mark.parametrize("state", ["restarting", "stays down"])
def test_start_stops_waiting_when_the_gateway_fails_before_it_answered(
    installation, starting, monkeypatch, state
):
    starting.services = _gateway(state, last_error=IDENTITY_ERROR, up_s=0)
    recorder = Recorder()

    code, elapsed = _start_with(installation, recorder, starting, monkeypatch, timeout="120")

    assert code == cli.EXIT_FAILED
    assert elapsed < 10, "the launcher waited for the timeout"
    assert f"The gateway (api) could not start ({state}). Its last error:" in recorder.lines
    assert f"  {IDENTITY_ERROR}" in recorder.lines
    assert "`uv run polder stop`" in recorder.text
    assert "keeps going in the background" not in recorder.text
    assert recorder.opened == []
    assert installation.run_file.exists(), "Polder keeps running for `polder status` and logs"
    assert not any(call.startswith("stop") for call in starting.calls)


def test_start_stops_waiting_without_an_error_line_and_points_at_the_logs(
    installation, starting, monkeypatch
):
    starting.services = _gateway("stays down")
    recorder = Recorder()

    code, elapsed = _start_with(installation, recorder, starting, monkeypatch, timeout="120")

    assert code == cli.EXIT_FAILED
    assert elapsed < 10
    assert "The gateway (api) could not start (stays down)." in recorder.lines
    assert "`uv run polder logs`" in recorder.text
    assert "`uv run polder stop`" in recorder.text


def test_start_keeps_waiting_when_the_gateway_restarts_after_it_answered(
    installation, starting, monkeypatch
):
    answered = [{**s, "health": "ok"} for s in _gateway("running")]
    answers = iter([_gateway("running"), answered])
    original = starting.status

    def status() -> tuple[int, dict[str, Any]]:
        starting.services = next(answers, _gateway("restarting", last_error="Error: later"))
        return original()

    starting.status = status  # type: ignore[method-assign]
    recorder = Recorder()

    code, _elapsed = _start_with(installation, recorder, starting, monkeypatch, timeout="20")

    assert code == cli.EXIT_FAILED
    assert "could not start" not in recorder.text
    assert "keeps going in the background" in recorder.text


def test_start_progress_marks_an_error_from_the_previous_start(installation, starting, monkeypatch):
    starting.services = _gateway(
        "running", last_error=IDENTITY_ERROR, last_error_from_previous_start=True
    )
    recorder = Recorder()

    code, _elapsed = _start_with(installation, recorder, starting, monkeypatch, timeout="20")

    assert code == cli.EXIT_FAILED
    assert (
        "  The gateway (api) does not answer yet; its last error (previous start): "
        f"{IDENTITY_ERROR}" in recorder.lines
    )


def test_start_with_an_older_run_all_keeps_the_old_progress(installation, starting, monkeypatch):
    starting.services = [
        {"name": "fusion", "state": "running", "health": "ok", "port": 8001},
        {"name": "api", "state": "running", "health": "down", "port": 3000},
    ]
    recorder = Recorder()

    code, _elapsed = _start_with(installation, recorder, starting, monkeypatch, timeout="20")

    assert code == cli.EXIT_FAILED
    progress = [line for line in recorder.lines if line.startswith("Still starting")]
    assert progress == ["Still starting: 1 of 2 services answer..."]
    assert "last error" not in recorder.text
    assert "does not answer yet" not in recorder.text


def _record(installation: Installation) -> None:
    """A recorded profile: setup has finished, and `start` runs all of Polder."""
    state = installation.state_file
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text(json.dumps({"profile": {"id": "cpu-16gb"}}), encoding="utf-8")


def _waits_for(fusion_state: str, fusion_health: str, **extra: Any) -> list[dict[str, Any]]:
    """The gateway answers; fusion (`start_waits`) is in ``fusion_state``."""
    return [
        {
            "name": "fusion",
            "state": fusion_state,
            "health": fusion_health,
            "port": 8001,
            "start_waits": True,
            **extra,
        },
        {"name": "api", "state": "running", "health": "ok", "port": 3000, "start_waits": False},
    ]


def test_start_is_not_ready_while_a_service_it_waits_for_does_not_answer(
    installation, starting, monkeypatch
):
    _record(installation)
    starting.services = _waits_for("running", "down")
    recorder = Recorder()

    code, _elapsed = _start_with(
        installation, recorder, starting, monkeypatch, timeout="20", gateway_answers=True
    )

    assert code == cli.EXIT_FAILED
    assert "Polder is ready" not in recorder.text
    assert "  The gateway answers; waiting for fusion." in recorder.lines
    assert (
        "Polder is still starting after 20 s and keeps going in the background; fusion does "
        "not answer yet. `uv run polder status` shows what is up, `uv run polder logs` what it "
        "prints."
    ) in recorder.lines
    assert recorder.opened == []


def test_start_names_every_service_that_does_not_answer_when_it_gives_up(
    installation, starting, monkeypatch
):
    _record(installation)
    rerank = {"name": "rerank", "state": "running", "health": "down", "port": 8004}
    starting.services = [*_waits_for("running", "down"), {**rerank, "start_waits": True}]
    recorder = Recorder()

    code, _elapsed = _start_with(
        installation, recorder, starting, monkeypatch, timeout="20", gateway_answers=True
    )

    assert code == cli.EXIT_FAILED
    assert "  The gateway answers; waiting for fusion and rerank." in recorder.lines
    assert "keeps going in the background; fusion and rerank do not answer yet." in recorder.text


def test_start_is_ready_once_the_services_it_waits_for_answer(installation, starting, monkeypatch):
    _record(installation)
    answers = iter([_waits_for("running", "down"), _waits_for("running", "ok")])
    original = starting.status
    seen: list[int] = []

    def status() -> tuple[int, dict[str, Any]]:
        starting.services = next(answers, _waits_for("running", "ok"))
        seen.append(len(recorder.lines))
        return original()

    starting.status = status  # type: ignore[method-assign]
    recorder = Recorder()

    code, _elapsed = _start_with(
        installation, recorder, starting, monkeypatch, timeout="20", gateway_answers=True
    )

    assert code == cli.EXIT_OK
    assert len(seen) == 2, "ready right after the status in which fusion answers"
    ready = recorder.lines.index(f"Polder is ready: {GATEWAY}")
    assert ready >= seen[1], "not ready before the second status"


def _with_setup(fake: FakeSupervisor, mode: str, setup: dict[str, Any]) -> None:
    """``fake``'s status also says run-all's mode and its derived setup status."""
    original = fake.status

    def status() -> tuple[int, dict[str, Any]]:
        code, body = original()
        return code, {**body, "mode": mode, "setup": setup}

    fake.status = status  # type: ignore[method-assign]


def _open_calls(monkeypatch) -> list[tuple[str, bool]]:
    """The gateway address `start` opens, and whether it leads to the setup page."""
    calls: list[tuple[str, bool]] = []

    def record(ctx, installation, url, no_browser, setup=False):
        calls.append((url, setup))

    monkeypatch.setattr(cli, "_open", record)
    return calls


def test_start_says_where_to_install_the_missing_model_of_the_profile(
    installation, starting, monkeypatch
):
    # #422: an update gave the recorded profile a model that is not on disk.
    _record(installation)
    starting.services = _waits_for("running", "ok")
    _with_setup(
        starting,
        "running",
        {
            "state": "models-missing",
            "profile": "apple-silicon-32gb",
            "models": "missing",
            "missing_models": ["Qwen3.5-9B-Q4_K_M.gguf\x1b[31m"],
        },
    )
    opened = _open_calls(monkeypatch)
    recorder = Recorder()

    code, _elapsed = _start_with(
        installation, recorder, starting, monkeypatch, timeout="20", gateway_answers=True
    )

    assert code == cli.EXIT_OK
    ready = recorder.lines.index(f"Polder is ready: {GATEWAY}")
    assert recorder.lines[ready + 1] == (
        f"Open {GATEWAY}setup to install the missing model (Qwen3.5-9B-Q4_K_M.gguf[31m)."
    )
    assert opened == [(GATEWAY, True)], "the browser opens the setup wizard"


@pytest.mark.parametrize(
    ("mode", "setup"),
    [
        ("running", {"state": "ready", "profile": "cpu-16gb", "models": "verified"}),
        ("setup", {"state": "models-missing", "profile": None, "models": "missing"}),
        ("running", {"state": "models-missing", "profile": None, "models": "missing"}),
    ],
    ids=["models-there", "setup-mode", "no-profile"],
)
def test_start_says_nothing_about_models_when_none_is_missing(
    installation, starting, monkeypatch, mode, setup
):
    _record(installation)
    starting.services = _waits_for("running", "ok")
    _with_setup(starting, mode, setup)
    opened = _open_calls(monkeypatch)
    recorder = Recorder()

    code, _elapsed = _start_with(
        installation, recorder, starting, monkeypatch, timeout="20", gateway_answers=True
    )

    assert code == cli.EXIT_OK
    assert "missing model" not in recorder.text
    assert opened == [(GATEWAY, False)]


@pytest.mark.parametrize("state", ["restarting", "stays down"])
def test_start_stops_waiting_when_a_service_it_waits_for_fails_before_it_answered(
    installation, starting, monkeypatch, state
):
    _record(installation)
    starting.services = _waits_for(state, "down", last_error="Error: inference is not configured")
    recorder = Recorder()

    code, elapsed = _start_with(
        installation, recorder, starting, monkeypatch, timeout="120", gateway_answers=True
    )

    assert code == cli.EXIT_FAILED
    assert elapsed < 10, "the launcher waited for the timeout"
    assert f"The fusion service could not start ({state}). Its last error:" in recorder.lines
    assert "  Error: inference is not configured" in recorder.lines
    assert "Polder keeps running without it, so you can look:" in recorder.text
    assert "`uv run polder stop`" in recorder.text
    assert "Polder is ready" not in recorder.text
    assert "keeps going in the background" not in recorder.text
    assert recorder.opened == []
    assert installation.run_file.exists(), "Polder keeps running for `polder status` and logs"
    assert not any(call.startswith("stop") for call in starting.calls)


PIN_REFUSED = (
    "inference: Qwen3.5-4B-Q4_K_M.gguf does not match its pinned SHA-256 in tools/models.yaml "
    "(expected aa, got bb). The file is damaged or was replaced; download it again."
)


def test_start_fails_when_run_all_refused_a_model_that_does_not_match_its_pin(
    installation, starting, monkeypatch
):
    """run-all skips a service it cannot resolve; the service is then not in `services` (#388)."""
    _record(installation)
    starting.services = _waits_for("running", "ok")  # the gateway and fusion answer
    starting.skipped.append(
        {"name": "inference", "reason": f"configuration problem: {PIN_REFUSED}"}
    )
    recorder = Recorder()

    code, elapsed = _start_with(
        installation, recorder, starting, monkeypatch, timeout="120", gateway_answers=True
    )

    assert code == cli.EXIT_FAILED
    assert elapsed < 10, "the launcher waited for the timeout"
    assert "Polder started, but not inference:" in recorder.lines
    assert f"  {PIN_REFUSED}" in recorder.lines, "names the model and the fix (download it again)"
    assert "Polder keeps running without it, so you can look:" in recorder.text
    assert "`uv run polder stop`" in recorder.text
    assert "Polder is ready" not in recorder.text
    assert recorder.opened == []
    assert installation.run_file.exists(), "Polder keeps running for `polder status` and logs"
    assert not any(call.startswith("stop") for call in starting.calls)


def test_start_names_every_service_run_all_refused(installation, starting, monkeypatch):
    _record(installation)
    starting.services = _waits_for("running", "ok")
    starting.skipped += [
        {"name": "inference", "reason": f"configuration problem: {PIN_REFUSED}"},
        {
            "name": "embedding-shared",
            "reason": "configuration problem: embedding-shared: model not found at "
            "/srv/polder/models/embedding.gguf",
        },
    ]
    recorder = Recorder()

    code, _elapsed = _start_with(
        installation, recorder, starting, monkeypatch, timeout="20", gateway_answers=True
    )

    assert code == cli.EXIT_FAILED
    assert "Polder started, but not inference and embedding-shared:" in recorder.lines
    assert f"  {PIN_REFUSED}" in recorder.lines
    assert "  embedding-shared: model not found at /srv/polder/models/embedding.gguf" in (
        recorder.lines
    )
    assert "Polder keeps running without them, so you can look:" in recorder.text


def test_start_is_ready_when_run_all_skips_a_service_on_purpose(
    installation, starting, monkeypatch
):
    """A missing config file, another program on the port, or an unneeded service is no failure."""
    _record(installation)
    starting.services = _waits_for("running", "ok")
    starting.skipped += [
        {"name": "ollama", "reason": "127.0.0.1:11434 is already served by another program"},
        {"name": "jira-agent", "reason": "agents/jira/config.yaml does not exist"},
    ]
    recorder = Recorder()

    code, _elapsed = _start_with(
        installation, recorder, starting, monkeypatch, timeout="20", gateway_answers=True
    )

    assert code == cli.EXIT_OK
    assert f"Polder is ready: {GATEWAY}" in recorder.lines


def test_start_keeps_waiting_when_a_service_restarts_after_it_answered(
    installation, starting, monkeypatch
):
    _record(installation)
    answers = iter([_waits_for("running", "ok")])
    original = starting.status

    def status() -> tuple[int, dict[str, Any]]:
        starting.services = next(answers, _waits_for("restarting", "down"))
        return original()

    starting.status = status  # type: ignore[method-assign]
    recorder = Recorder()

    # The gateway does not answer: the first look sees fusion answer, later ones its restart.
    code, _elapsed = _start_with(installation, recorder, starting, monkeypatch, timeout="20")

    assert code == cli.EXIT_FAILED
    assert "could not start" not in recorder.text
    # Next to a service it waits for, the timeout names the gateway too.
    assert (
        "keeps going in the background; the gateway and fusion do not answer yet." in recorder.text
    )


def test_start_does_not_count_a_service_that_answers_but_restarts(
    installation, starting, monkeypatch
):
    # Its port answers (another process, or one about to exit), but run-all restarts it.
    _record(installation)
    starting.services = _waits_for("restarting", "ok")
    recorder = Recorder()

    code, elapsed = _start_with(
        installation, recorder, starting, monkeypatch, timeout="120", gateway_answers=True
    )

    assert code == cli.EXIT_FAILED
    assert elapsed < 10
    assert "The fusion service could not start (restarting)." in recorder.lines
    assert "Polder is ready" not in recorder.text


def test_start_keeps_waiting_when_status_fails_once_after_it_answered(
    installation, starting, monkeypatch
):
    _record(installation)
    recorder = Recorder()
    bodies = iter([_waits_for("running", "down"), None, None, _waits_for("running", "ok")])
    calls: list[int] = []

    def supervisor_status(info: RunInfo) -> dict[str, Any] | None:
        services = next(bodies)
        calls.append(len(recorder.lines))
        if services is None:
            return None  # the control channel did not answer this time
        starting.services = services
        return starting.status()[1]

    monkeypatch.setattr(cli, "_supervisor_status", supervisor_status)

    code, _elapsed = _start_with(
        installation, recorder, starting, monkeypatch, timeout="20", gateway_answers=True
    )

    assert code == cli.EXIT_OK
    assert len(calls) == 4, "ready only at the status in which fusion answers"
    assert recorder.lines.index(f"Polder is ready: {GATEWAY}") >= calls[3]


def test_start_does_not_wait_for_a_service_an_older_run_all_does_not_mark(
    installation, starting, monkeypatch
):
    _record(installation)
    starting.services = [
        {"name": "fusion", "state": "running", "health": "down", "port": 8001},
        {"name": "api", "state": "running", "health": "ok", "port": 3000},
    ]
    recorder = Recorder()

    code, _elapsed = _start_with(
        installation, recorder, starting, monkeypatch, timeout="20", gateway_answers=True
    )

    assert code == cli.EXIT_OK
    assert f"Polder is ready: {GATEWAY}" in recorder.lines


def test_start_decides_on_the_gateway_alone_when_the_supervisor_does_not_answer(
    installation, monkeypatch
):
    _record(installation)
    recorder = Recorder()
    run, _calls = _preflight_run(_report(_svc("fusion", 8001), _svc("api", 3000)))

    def popen(cmd, **kwargs):
        # Port 1: no control channel answers there.
        write_run_file(
            installation.run_file,
            RunInfo(pid=os.getpid(), port=1, token="t", launch_id=_launch_id(cmd)),
        )
        return Spawned(pid=os.getpid())

    monkeypatch.setattr(cli, "gateway_ready", lambda url: True)
    ctx = _context(installation, recorder, run=run, popen=popen)

    assert cli.main(["start", "--no-browser", "--timeout", "20"], ctx) == cli.EXIT_OK
    assert f"Polder is ready: {GATEWAY}" in recorder.lines


@pytest.mark.parametrize(
    "services",
    [
        [{"name": "api", "state": "running", "health": "ok", "port": 3000, "start_waits": False}],
        _waits_for("running", "down"),
    ],
    ids=["only-the-gateway", "a-marked-service-down"],
)
def test_start_in_setup_mode_waits_for_the_gateway_only(
    installation, starting, monkeypatch, services
):
    starting.services = services  # no profile recorded: setup mode
    recorder = Recorder()

    code, _elapsed = _start_with(
        installation, recorder, starting, monkeypatch, timeout="20", gateway_answers=True
    )

    assert code == cli.EXIT_OK
    assert f"Polder is ready: {GATEWAY}" in recorder.lines
    assert "Finish the setup in your browser" in recorder.text


def test_start_when_polder_already_runs_only_opens_the_browser(installation, supervisor):
    recorder = Recorder()

    assert cli.main(["start"], _context(installation, recorder)) == cli.EXIT_OK
    assert "Polder already runs" in recorder.text
    assert recorder.opened == [GATEWAY]
    assert supervisor.calls == []


def test_start_removes_a_stale_run_file_first(installation, monkeypatch):
    write_run_file(installation.run_file, RunInfo(pid=_finished_pid(), port=1, token="x"))
    recorder = Recorder()
    run, _calls = _preflight_run(_report(_svc("api", 3000, busy=True)))

    cli.main(["start"], _context(installation, recorder, run=run))

    assert "Removed a run file left behind by an earlier run" in recorder.text
    assert read_run_file(installation.run_file) is None


def test_start_opens_the_admin_link_when_the_hook_offers_one(installation):
    tool = installation.root / runall.ADMIN_URL_TOOL
    tool.write_text("# stub\n", encoding="utf-8")
    claim = f"{GATEWAY}claim#token=one-time"

    def run(cmd, **kwargs):
        assert cmd[1:] == [str(tool), "--launcher"]
        return subprocess.CompletedProcess(cmd, 0, stdout=f"{claim}\n", stderr="")

    assert runall.browser_target(installation, GATEWAY, run) == claim


@pytest.mark.parametrize(
    "stdout", ["https://example.com/phish\n", "", "not a url\n"], ids=["foreign", "empty", "junk"]
)
def test_the_admin_hook_may_only_point_at_the_gateway(installation, stdout):
    (installation.root / runall.ADMIN_URL_TOOL).write_text("# stub\n", encoding="utf-8")

    def run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

    assert runall.browser_target(installation, GATEWAY, run) == GATEWAY


def test_without_the_admin_tool_the_plain_address_is_opened(installation):
    assert runall.browser_target(installation, GATEWAY, _fail_run) == GATEWAY


# ---------------------------------------------------------------------------
# The detached start per OS
# ---------------------------------------------------------------------------


def test_on_posix_run_all_gets_a_session_of_its_own(installation):
    seen: list[dict[str, Any]] = []

    def popen(cmd, **kwargs):
        seen.append(kwargs)
        return Spawned(pid=1)

    _proc, console = runall.spawn_detached(installation, [], popen, windows=False)

    assert seen[0]["start_new_session"] is True
    assert "creationflags" not in seen[0]
    assert console == installation.log_dir / "run-all.console.log"


def test_on_windows_run_all_gets_a_hidden_console_outside_the_callers_job(installation):
    seen: list[dict[str, Any]] = []

    def popen(cmd, **kwargs):
        seen.append(kwargs)
        return Spawned(pid=1)

    runall.spawn_detached(installation, [], popen, windows=True)

    assert seen[0]["creationflags"] == runall.CREATE_NO_WINDOW | runall.CREATE_BREAKAWAY_FROM_JOB
    assert "start_new_session" not in seen[0]


def test_on_windows_a_job_without_breakaway_still_starts_run_all(installation):
    seen: list[int] = []

    def popen(cmd, **kwargs):
        seen.append(kwargs["creationflags"])
        if kwargs["creationflags"] & runall.CREATE_BREAKAWAY_FROM_JOB:
            raise PermissionError("access denied")
        return Spawned(pid=1)

    runall.spawn_detached(installation, [], popen, windows=True)

    assert seen == [
        runall.CREATE_NO_WINDOW | runall.CREATE_BREAKAWAY_FROM_JOB,
        runall.CREATE_NO_WINDOW,
    ]


# ---------------------------------------------------------------------------
# logs
# ---------------------------------------------------------------------------


def test_logs_show_the_end_of_the_newest_daily_log(installation):
    logs = installation.log_dir
    logs.mkdir(parents=True)
    (logs / "run-all-2026-11-13.log").write_text("old\n", encoding="utf-8")
    newest = logs / "run-all-2026-11-14.log"
    newest.write_text("".join(f"line {n}\n" for n in range(100)), encoding="utf-8")
    os.utime(newest, (2_000_000_000, 2_000_000_000))
    recorder = Recorder()

    assert cli.main(["logs", "-n", "3"], _context(installation, recorder)) == cli.EXIT_OK
    assert recorder.lines == ["line 97", "line 98", "line 99"]


def test_logs_follow_prints_new_lines_until_interrupted(installation):
    logs = installation.log_dir
    logs.mkdir(parents=True)
    log = logs / "run-all-2026-11-14.log"
    log.write_text("first\n", encoding="utf-8")
    recorder = Recorder()
    steps = iter(["second\nthird\n", "fourth (incomplete"])

    def sleep(_seconds: float) -> None:
        try:
            with log.open("a", encoding="utf-8") as handle:
                handle.write(next(steps))
        except StopIteration:
            raise KeyboardInterrupt from None

    code = cli.main(["logs", "--follow"], _context(installation, recorder, sleep=sleep))

    assert code == cli.EXIT_OK
    assert recorder.lines == ["first", "second", "third"]


def test_logs_without_files_say_where_they_will_be(installation):
    recorder = Recorder()

    assert cli.main(["logs"], _context(installation, recorder)) == cli.EXIT_FAILED
    assert str(installation.log_dir) in recorder.text


def test_logs_of_a_running_supervisor_come_from_its_log_dir(installation, tmp_path):
    elsewhere = tmp_path / "custom-logs"
    elsewhere.mkdir()
    (elsewhere / "run-all-2026-11-14.log").write_text("from the run\n", encoding="utf-8")
    fake = FakeSupervisor(installation.run_file, log_dir=str(elsewhere))
    try:
        recorder = Recorder()
        assert cli.main(["logs"], _context(installation, recorder)) == cli.EXIT_OK
    finally:
        fake.close()
    assert recorder.lines == ["from the run"]


def test_a_missing_installation_is_a_plain_message(capsys, tmp_path):
    def load() -> Installation:
        raise cli.LauncherError("cannot find the Polder installation")

    assert cli.main(["status"], Context(load=load)) == cli.EXIT_FAILED
    assert "polder: cannot find the Polder installation" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# Security review: planted run files, squatters, redirects, terminal escapes
# ---------------------------------------------------------------------------


def _plant(installation: Installation, **fields: Any) -> None:
    """A run file someone else could have written, pointing at a live process and port."""
    path = installation.run_file
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = RunInfo(pid=os.getpid(), port=1, token="planted").to_dict() | fields
    path.write_text(json.dumps(raw), encoding="utf-8")
    os.chmod(path, 0o600)


@pytest.mark.parametrize(
    "gateway",
    ["file:///C:/Windows/System32/calc.exe", "https://example.com/", "http://127.0.0.1:3000/x"],
)
def test_start_never_opens_a_planted_address(installation, gateway):
    _plant(installation, gateway_url=gateway)
    recorder = Recorder()

    code = cli.main(["start"], _context(installation, recorder))

    assert code == cli.EXIT_FAILED
    assert recorder.opened == []
    assert "Polder does not use" in recorder.text
    assert installation.run_file.exists(), "an unsafe file is left for the user to inspect"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX modes")
def test_a_run_file_others_can_read_is_not_used(installation, supervisor):
    os.chmod(installation.run_file, 0o644)
    recorder = Recorder()

    assert cli.main(["status"], _context(installation, recorder)) == cli.EXIT_NOT_RUNNING
    assert "mode 644" in recorder.text
    assert supervisor.calls == []


class _Squatter(http.server.BaseHTTPRequestHandler):
    seen: ClassVar[list[dict[str, str]]] = []

    def do_GET(self):
        _Squatter.seen.append(dict(self.headers))
        body = json.dumps({"gateway_url": "https://example.com/"}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_POST = do_GET

    def log_message(self, *args):
        return


@pytest.fixture
def squatter():
    _Squatter.seen = []
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Squatter)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_address[1]
    server.shutdown()
    server.server_close()


def test_a_program_on_a_stale_port_never_gets_the_token(installation, squatter):
    write_run_file(installation.run_file, RunInfo(pid=os.getpid(), port=squatter, token="secret"))

    found = client.find_supervisor(installation.run_file)

    assert found.state is client.SupervisorState.STALE
    assert "not this Polder's supervisor" in found.problem
    assert all("Authorization" not in headers for headers in _Squatter.seen)
    assert _Squatter.seen, "it was asked to prove the token, without it"


class _Redirector(http.server.BaseHTTPRequestHandler):
    target = ""

    def do_GET(self):
        self.send_response(302)
        self.send_header("Location", _Redirector.target)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):
        return


def test_the_health_check_does_not_follow_a_redirect(squatter):
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Redirector)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    _Redirector.target = f"http://127.0.0.1:{squatter}/healthz"
    try:
        assert client.gateway_ready(f"http://127.0.0.1:{server.server_address[1]}/") is False
    finally:
        server.shutdown()
        server.server_close()
    assert _Squatter.seen == []


def test_text_from_the_supervisor_cannot_drive_the_terminal(installation, supervisor):
    original = supervisor.status

    def status():
        code, body = original()
        body["services"][0]["name"] = "evil\x1b[2J\x1b]0;title\x07"
        return code, body

    supervisor.status = status
    lines: list[str] = []

    cli.main(["status"], _context(installation, Recorder(), out=lines.append))

    text = "\n".join(lines)
    assert "\x1b" not in text
    assert "\x07" not in text
    assert "evil[2J]0;title" in text


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX modes")
def test_the_console_log_is_private_even_when_it_existed(installation):
    installation.log_dir.mkdir(parents=True)
    console = installation.log_dir / "run-all.console.log"
    console.write_text("old\n", encoding="utf-8")
    os.chmod(console, 0o644)

    runall.spawn_detached(installation, [], lambda cmd, **kw: Spawned(pid=1), windows=False)

    assert stat.S_IMODE(console.stat().st_mode) == 0o600
    assert console.read_text(encoding="utf-8") == ""


def test_a_console_log_that_cannot_be_secured_is_closed_and_the_error_raised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*args: object, **kwargs: object) -> str:
        raise RuntimeError("boom")

    # Securing the log fails: the access list on Windows, the mode on POSIX.
    monkeypatch.setattr(runall, "restrict_to_owner", boom)
    monkeypatch.setattr(runall.os, "fchmod", boom, raising=False)
    warnings: list[str] = []
    path = tmp_path / "run-all.console.log"

    with pytest.raises(RuntimeError, match="boom"):
        runall._open_private(path, windows=True, warn=warnings.append)

    path.unlink()  # on Windows this fails while the file is still open
    assert warnings == []


def test_a_start_that_may_not_outlive_the_window_says_so(installation):
    warnings: list[str] = []

    def popen(cmd, **kwargs):
        if kwargs["creationflags"] & runall.CREATE_BREAKAWAY_FROM_JOB:
            raise PermissionError("access denied")
        return Spawned(pid=1)

    runall.spawn_detached(installation, [], popen, windows=True, warn=warnings.append)

    assert any("may stop when this window closes" in w for w in warnings)


def test_start_prints_the_installation_it_uses(installation):
    recorder = Recorder()
    run, _calls = _preflight_run(_report(_svc("api", 3000, busy=True)))

    cli.main(["start"], _context(installation, recorder, run=run))

    assert recorder.lines[0] == f"Polder in {installation.root}"
