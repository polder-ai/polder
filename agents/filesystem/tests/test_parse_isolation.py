"""Parse processes with a hard time limit and a memory cap (issue #244, processor/isolation.py).

The tasks are small functions in ``fs_parse_fakes`` that hang, allocate, crash, raise or log, so
each test proves one way a parser can go wrong without a real document that triggers it.
"""

from __future__ import annotations

import logging
import sys
import time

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
