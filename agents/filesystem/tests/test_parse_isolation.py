"""Parse processes with a hard time limit and a memory cap (issue #244, processor/isolation.py).

The tasks are small functions in ``fs_parse_fakes`` that hang, allocate, crash, raise or log, so
each test proves one way a parser can go wrong without a real document that triggers it.
"""

from __future__ import annotations

import logging
import os
import pickle
import signal
import sys
import threading
import time
from pathlib import Path

import pytest

from polder_agent_filesystem.processor import isolation
from polder_agent_filesystem.processor.isolation import (
    CRASHED,
    FAILED,
    MEMORY,
    TIMEOUT,
    ParseLimits,
    ParseProcessError,
    ParseProcesses,
    ParseStopped,
    Stopped,
    reraise_memory_error,
)

#: Seconds a stopped task may take beyond its limit (killing and joining a child, a slow CI).
SLACK_S = 10.0

_MEMORY_CAP = sys.platform.startswith("linux") or sys.platform in ("darwin", "win32")


def test_a_hanging_task_is_stopped_at_the_limit_and_the_others_run(parse_fakes):
    limits = ParseLimits(timeout_s=1.0)
    with ParseProcesses(parse_fakes.echo, limits) as pool:
        started = time.monotonic()
        outcomes = list(pool.map(["first", "hang", "last"]))
        elapsed = time.monotonic() - started

    assert outcomes[0] == "first"
    assert outcomes[2] == "last"
    stopped = outcomes[1]
    assert isinstance(stopped, Stopped)
    assert stopped.kind == TIMEOUT
    assert "parsers.file_timeout_s" in stopped.message
    assert elapsed < limits.timeout_s + SLACK_S


def test_with_two_children_the_outcomes_keep_the_task_order(parse_fakes):
    tasks = ["a", "hang", "b", "c", "d"]
    with ParseProcesses(parse_fakes.echo, ParseLimits(timeout_s=1.0), workers=2) as pool:
        outcomes = list(pool.map(tasks))

    assert [o if not isinstance(o, Stopped) else o.kind for o in outcomes] == [
        "a",
        TIMEOUT,
        "b",
        "c",
        "d",
    ]


@pytest.mark.skipif(not _MEMORY_CAP, reason="no memory cap on this operating system")
def test_a_task_over_the_memory_cap_is_stopped_and_the_next_runs(parse_fakes):
    limits = ParseLimits(timeout_s=60.0, memory_mb=256)
    with ParseProcesses(parse_fakes.allocate, limits) as pool:
        stopped, after = pool.map(["big", "next"])

    assert isinstance(stopped, Stopped), f"allocated {stopped} blocks of 16 MB past a 256 MB cap"
    # Linux and Windows raise MemoryError; a C allocation failure may end the child instead.
    assert stopped.kind in (MEMORY, CRASHED)
    if stopped.kind == MEMORY:
        assert "256 MB" in stopped.message
        assert "parsers.file_memory_limit_mb" in stopped.message
    assert after == "next"  # in a fresh child: the old one ended after the MemoryError


def test_a_child_that_dies_is_a_crash_and_is_replaced(parse_fakes):
    with ParseProcesses(parse_fakes.exit_now, ParseLimits(timeout_s=30.0)) as pool:
        outcomes = list(pool.map(["crash", "fine"]))

    assert isinstance(outcomes[0], Stopped)
    assert outcomes[0].kind == CRASHED
    assert "exit code 3" in outcomes[0].message
    assert outcomes[1] == "fine"


def test_a_stop_ends_the_busy_children_and_starts_no_task(parse_fakes):
    """The server's shutdown: hanging tasks end at once, not at their limit."""
    stop = threading.Event()
    limits = ParseLimits(timeout_s=600.0)
    with ParseProcesses(parse_fakes.echo, limits, workers=2, stop=stop) as pool:
        stopper = threading.Timer(1.0, stop.set)
        stopper.start()
        started = time.monotonic()
        with pytest.raises(ParseStopped):
            list(pool.map(["hang", "hang", "never"]))
        assert time.monotonic() - started < 1.0 + SLACK_S
        assert pool._children == [None, None], "a busy child outlived the stop"
        with pytest.raises(ParseStopped):
            pool.run("next")  # once stopped, no child starts again
        assert pool._children == [None, None]
        stopper.join()


@pytest.mark.skipif(sys.platform == "win32", reason="os.kill there is TerminateProcess")
def test_a_child_stopped_from_outside_gives_no_outcome(parse_fakes):
    """A SIGTERM to the server's process group: the file is not to blame, so it is no crash.

    The server's own handler sets the stop event just after the child got the signal.
    """
    stop = threading.Event()
    limits = ParseLimits(timeout_s=600.0)
    with ParseProcesses(parse_fakes.record_pid_then_hang, limits, stop=stop) as pool:
        outcomes = pool.map(["spin"])
        killer = threading.Thread(
            target=_terminate_reported_child, args=(parse_fakes,), kwargs={"then": stop.set}
        )
        killer.start()
        with pytest.raises(ParseStopped):
            next(outcomes)
        killer.join()


@pytest.mark.skipif(sys.platform == "win32", reason="os.kill there is TerminateProcess")
@pytest.mark.parametrize("with_stop_event", [False, True])
def test_a_child_ended_by_sigterm_alone_is_a_crash(parse_fakes, with_stop_event):
    """No stop of the caller goes with the signal: the task crashed, as before (rc.1 review L1)."""
    stop = threading.Event() if with_stop_event else None
    limits = ParseLimits(timeout_s=600.0)
    with ParseProcesses(parse_fakes.record_pid_then_hang, limits, stop=stop) as pool:
        outcomes = pool.map(["spin"])
        killer = threading.Thread(target=_terminate_reported_child, args=(parse_fakes,))
        killer.start()
        outcome = next(outcomes)
        killer.join()
    assert isinstance(outcome, Stopped)
    assert outcome.kind == CRASHED


def _terminate_reported_child(parse_fakes, then=None) -> None:
    deadline = time.monotonic() + 60
    while not parse_fakes.calls(parse_fakes.log):
        assert time.monotonic() < deadline, "the child did not report its process id"
        time.sleep(0.05)
    os.kill(int(parse_fakes.calls(parse_fakes.log)[0]), signal.SIGTERM)
    if then is not None:
        time.sleep(0.2)  # the server's handler runs a moment after the child got the signal
        then()


def test_a_task_that_raises_reports_only_the_exception_type(parse_fakes):
    with ParseProcesses(parse_fakes.raise_value_error, ParseLimits(timeout_s=30.0)) as pool:
        outcome = pool.run("/srv/share/secret plans.docx")

    assert isinstance(outcome, Stopped)
    assert outcome.kind == FAILED
    assert outcome.message == "the parser failed: ValueError"


def test_child_log_records_reach_the_loggers_of_this_process(parse_fakes, caplog):
    caplog.set_level(logging.INFO, logger="filesystem.parser")
    with ParseProcesses(parse_fakes.log_and_echo, ParseLimits(timeout_s=30.0)) as pool:
        assert pool.run("hello") == "hello"

    assert "child says hello" in [r.getMessage() for r in caplog.records]


def test_no_child_starts_without_tasks(parse_fakes, monkeypatch):
    def refuse(self):
        raise AssertionError("a child was started")

    monkeypatch.setattr(ParseProcesses, "_start", refuse)
    with ParseProcesses(parse_fakes.echo, ParseLimits(timeout_s=1.0)) as pool:
        assert list(pool.map([])) == []


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="RLIMIT_DATA is Linux-only")
def test_a_child_that_cannot_start_fails_the_run_instead_of_every_file(parse_fakes):
    """A cap far too low for the interpreter would otherwise mark every file as failed."""
    with (
        ParseProcesses(parse_fakes.echo, ParseLimits(timeout_s=30.0, memory_mb=1)) as pool,
        pytest.raises(ParseProcessError),
    ):
        pool.run("anything")


def test_a_memory_error_wrapped_by_a_parser_is_raised_again():
    try:
        try:
            raise MemoryError
        except MemoryError as inner:
            raise RuntimeError("parser gave up") from inner
    except RuntimeError as wrapped:
        with pytest.raises(MemoryError):
            reraise_memory_error(wrapped)

    reraise_memory_error(ValueError("not memory"))  # anything else passes


def test_no_memory_cap_is_applied_for_zero():
    assert isolation.apply_memory_limit(0) == isolation.CAP_OFF


def test_stopped_reasons_name_the_limit_and_no_file():
    limits = ParseLimits(timeout_s=600.0, memory_mb=2048)

    assert isolation.stopped_message(TIMEOUT, limits) == (
        "parsing took longer than 600 s and was stopped (parsers.file_timeout_s)"
    )
    assert isolation.stopped_message(MEMORY, limits) == (
        "parsing needed more than 2048 MB of memory and was stopped (parsers.file_memory_limit_mb)"
    )
    assert isolation.stopped_message(MEMORY, ParseLimits(timeout_s=1.0)) == (
        "parsing ran out of memory and was stopped"
    )


# --- Hardening after the security review (#244) ------------------------------------------------


def test_a_child_that_logs_without_end_is_stopped_at_the_limit(parse_fakes, caplog):
    """A flood of log records must neither keep the parent from its deadlines nor fill the log."""
    caplog.set_level(logging.WARNING, logger="filesystem.parser")
    limits = ParseLimits(timeout_s=2.0)
    with ParseProcesses(parse_fakes.log_forever, limits) as pool:
        started = time.monotonic()
        outcome = pool.run("spam")
        elapsed = time.monotonic() - started

    assert isinstance(outcome, Stopped)
    assert outcome.kind == TIMEOUT
    assert elapsed < limits.timeout_s + SLACK_S
    flood = [r for r in caplog.records if r.getMessage() == "still going"]
    assert len(flood) <= isolation._MAX_RECORDS_PER_TASK


def test_records_over_the_per_task_limit_are_dropped_and_counted(parse_fakes, caplog):
    caplog.set_level(logging.INFO, logger="filesystem.parser")
    extra = 25
    with ParseProcesses(parse_fakes.log_many, ParseLimits(timeout_s=30.0)) as pool:
        assert pool.run(isolation._MAX_RECORDS_PER_TASK + extra) == (
            isolation._MAX_RECORDS_PER_TASK + extra
        )
        caplog.clear()
        assert pool.run(3) == 3  # the next task starts with a fresh allowance

    messages = [r.getMessage() for r in caplog.records]
    assert messages == ["record 0", "record 1", "record 2"]


def test_the_summary_of_dropped_records_reaches_the_parent(parse_fakes, caplog):
    caplog.set_level(logging.INFO, logger="filesystem.parser")
    with ParseProcesses(parse_fakes.log_many, ParseLimits(timeout_s=30.0)) as pool:
        pool.run(isolation._MAX_RECORDS_PER_TASK + 25)

    records = [r for r in caplog.records if r.getMessage().startswith("record ")]
    assert len(records) == isolation._MAX_RECORDS_PER_TASK
    summary = [r for r in caplog.records if "dropped" in r.getMessage()]
    assert [r.getMessage() for r in summary] == [
        f"25 log record(s) of this parse were dropped "
        f"(at most {isolation._MAX_RECORDS_PER_TASK} per file)"
    ]
    assert summary[0].levelno == logging.WARNING


class _FloodingConn:
    """Stands in for a child's pipe that always has another log record."""

    def __init__(self) -> None:
        self.reads = 0

    def poll(self) -> bool:
        return True

    def recv_bytes(self) -> bytes:
        self.reads += 1
        if self.reads > 10 * isolation._MAX_MESSAGES_PER_DRAIN:
            raise AssertionError("the parent reads without a bound")
        record = ("filesystem.test.flood", logging.DEBUG, "flood", time.time())
        return pickle.dumps(("log", record))


@pytest.mark.parametrize("deadline_passed", [False, True])
def test_the_parent_reads_a_bounded_number_of_messages(parse_fakes, deadline_passed):
    conn = _FloodingConn()
    pool: ParseProcesses = ParseProcesses(parse_fakes.echo, ParseLimits(timeout_s=1.0))
    child = isolation._Child(None, conn, "")  # type: ignore[arg-type]
    child.index, child.ready = 0, True
    until = time.monotonic() + (-1.0 if deadline_passed else 3600.0)

    pool._receive(0, child, {}, until)

    assert conn.reads == (1 if deadline_passed else isolation._MAX_MESSAGES_PER_DRAIN)
    assert child.busy


def test_a_result_of_a_class_that_is_not_allowed_is_refused(parse_fakes, caplog):
    with ParseProcesses(parse_fakes.fraction, ParseLimits(timeout_s=30.0)) as pool:
        outcome = pool.run("anything")

    assert isinstance(outcome, Stopped)
    assert outcome.kind == FAILED
    assert outcome.message == "the parser failed: its result was refused"
    assert "not accepted" in caplog.text


def test_an_allowed_result_class_comes_through_and_only_when_allowed(parse_fakes):
    from polder_agent_filesystem.storage.models import MediaCounters

    with ParseProcesses(
        parse_fakes.media_counters, ParseLimits(timeout_s=30.0), result_types=(MediaCounters,)
    ) as pool:
        counters = pool.run("anything")
    with ParseProcesses(parse_fakes.media_counters, ParseLimits(timeout_s=30.0)) as pool:
        refused = pool.run("anything")

    assert counters == MediaCounters(harvested=2, dropped={"min_bytes": 1})
    assert isinstance(refused, Stopped)
    assert refused.kind == FAILED


def test_the_unpickler_refuses_a_global_it_was_not_given():
    import os

    with pytest.raises(isolation._Refused):
        isolation._decode(pickle.dumps(("ok", os.system)), {})
    with pytest.raises(isolation._Refused):
        isolation._decode(pickle.dumps(["not", "a", "message"]), {})
    assert isolation._decode(pickle.dumps(("ok", {"text": ["a", 1, 2.0, None]})), {}) == (
        "ok",
        {"text": ["a", 1, 2.0, None]},
    )


def test_a_record_logged_while_the_result_is_sent_does_not_deadlock(parse_fakes):
    """The record is dropped; before, the child waited for its own send lock until killed."""
    with ParseProcesses(
        parse_fakes.result_that_logs_when_pickled, ParseLimits(timeout_s=10.0)
    ) as pool:
        outcome = pool.run("anything")

    assert isinstance(outcome, Stopped)
    assert outcome.kind == FAILED  # refused (a call of builtins.str), not a timeout


class _BrokenSend:
    """A pipe to a child that ended while it was idle."""

    def __init__(self, conn) -> None:
        self._conn = conn

    def send(self, obj) -> None:
        raise BrokenPipeError

    def __getattr__(self, name):
        return getattr(self._conn, name)


def test_a_child_that_ended_while_idle_is_replaced_for_the_next_task(parse_fakes):
    with ParseProcesses(parse_fakes.echo, ParseLimits(timeout_s=30.0)) as pool:
        assert pool.run("first") == "first"
        child = pool._children[0]
        assert child is not None
        first_pid = child.process.pid
        child.conn = _BrokenSend(child.conn)  # type: ignore[assignment]

        assert pool.run("second") == "second"
        replacement = pool._children[0]
        assert replacement is not None
        assert replacement.process.pid != first_pid


def test_a_task_over_the_watchdog_cap_is_a_memory_stop_even_when_it_returns(monkeypatch):
    """macOS: the watchdog may not have looked yet; the child reports it for this task."""
    mb = 1024 * 1024
    monkeypatch.setattr(isolation, "_peak_rss_bytes", lambda: 300 * mb)

    assert isolation._run_task(str.upper, "x", 256 * mb) == (MEMORY, None)
    assert isolation._run_task(str.upper, "x", 512 * mb) == ("ok", "X")
    assert isolation._run_task(str.upper, "x", 0) == ("ok", "X")  # no watchdog: no check


def test_a_stopped_childs_temporary_files_are_removed(parse_fakes):
    with ParseProcesses(parse_fakes.temp_file_then_hang, ParseLimits(timeout_s=2.0)) as pool:
        outcome = pool.run("convert")

        assert isinstance(outcome, Stopped)
        assert outcome.kind == TIMEOUT
        (written,) = parse_fakes.calls(parse_fakes.log)
        path = Path(written)
        assert path.parent.name.startswith("polder-parse-")
        assert not path.exists()
        assert not path.parent.exists()


def _gone(pid: int) -> bool:
    """True when ``pid`` no longer runs (a zombie nobody reaped counts as gone)."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except OSError:
        return True
    return stat.rsplit(")", 1)[1].split()[0] in ("Z", "X")


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="PR_SET_PDEATHSIG is Linux-only")
def test_a_child_that_holds_the_gil_ends_with_its_parent(parse_fakes, tmp_path):
    """The watchdog thread cannot run while the child holds the GIL; the kernel ends it."""
    import os
    import shutil
    import signal
    import subprocess

    script = tmp_path / "parent.py"
    lines = [
        "import fs_parse_fakes",
        "from polder_agent_filesystem.processor.isolation import ParseLimits, ParseProcesses",
        "if __name__ == '__main__':",
        "    pool = ParseProcesses(fs_parse_fakes.report_pid_and_spin, ParseLimits(600.0))",
        "    pool.run('spin')",
    ]
    script.write_text("\n".join(lines) + "\n", encoding="utf-8")
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        [str(Path(parse_fakes.__file__).parent), env.get("PYTHONPATH", "")]
    )
    parent = subprocess.Popen([sys.executable, str(script)], env=env)
    pid = None
    recorded: list[str] = []
    try:
        deadline = time.monotonic() + 60
        while len(recorded) < 2 and time.monotonic() < deadline:
            time.sleep(0.05)
            recorded = parse_fakes.calls(parse_fakes.log)
        pid = int(recorded[0]) if recorded else None
        assert pid is not None, "the child never started its task"
        time.sleep(0.3)  # well inside the C loop

        parent.kill()
        parent.wait(30)
        deadline = time.monotonic() + 10
        while not _gone(pid) and time.monotonic() < deadline:
            time.sleep(0.05)

        assert _gone(pid)
    finally:
        if parent.poll() is None:
            parent.kill()
        if pid is not None and not _gone(pid):
            os.kill(pid, signal.SIGKILL)
        if len(recorded) > 1:  # the parent that would remove it was killed
            shutil.rmtree(recorded[1], ignore_errors=True)
