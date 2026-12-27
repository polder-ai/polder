"""Tests for finding and stopping what a crashed supervisor left behind (ADR 0016).

Everywhere but the last test, the process table, the signals, the clock, and the sleep are
injected: no process is started or signalled. The last test (POSIX only) starts real sleepers in
a session of their own and stops them.

    uv run pytest packages/sdk/tests/test_leftovers.py -q
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from polder_sdk import leftovers
from polder_sdk.leftovers import LeftoverGroup, Leftovers, Process, System
from polder_sdk.runfile import RunGroup, RunInfo

ME, SOMEONE = 501, 502
#: The crashed supervisor's pid: the id of its session.
SID = 4000
#: The launcher's own pid, process group, session, and parent.
LAUNCHER = frozenset({9000, 9001, 9002, 9003})
TERM, KILL = leftovers.SIGTERM, leftovers.SIGKILL
#: This start of the computer, and the one the run file names unless a test says otherwise.
BOOT = "linux:7d2f3c1e-0b1a-4c5d-9e8f-123456789abc:4026531836"

INVENTORY = (
    RunGroup("inference", 4100),
    RunGroup("fusion", 4200),
    RunGroup("api", 4300),
)


def _info(**overrides: object) -> RunInfo:
    values: dict[str, object] = {
        "pid": SID,
        "port": 40123,
        "token": "t" * 43,
        "session": True,
        "groups": INVENTORY,
        "grace_s": 20.0,
        "boot": BOOT,
    }
    values.update(overrides)
    return RunInfo(**values)  # type: ignore[arg-type]


class FakeOS:
    """A process table that answers signals: a group listed in ``stubborn`` ignores SIGTERM."""

    def __init__(self, processes: list[Process], alive: set[int] | None = None) -> None:
        self.boot = BOOT
        self.processes = list(processes)
        self.alive_pids = alive or set()
        self.stubborn: set[int] = set()
        self.signals: list[tuple[int, int]] = []
        self.reads = 0
        self.now = 0.0
        self.sleeps: list[float] = []

    def table(self) -> list[Process]:
        self.reads += 1
        return list(self.processes)

    def killpg(self, pgid: int, sig: int) -> None:
        self.signals.append((pgid, sig))
        members = [p for p in self.processes if p.pgid == pgid]
        if not members:
            raise ProcessLookupError(pgid)
        if sig == KILL or pgid not in self.stubborn:
            self.processes = [p for p in self.processes if p.pgid != pgid]

    def member_of(self, pid: int) -> tuple[int, int] | None:
        """What getpgid and getsid answer right now, without a table read."""
        for process in self.processes:
            if process.pid == pid:
                return process.pgid, process.sid
        return None

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds

    def system(self) -> System:
        return System(
            processes=self.table,
            killpg=self.killpg,
            alive=lambda pid: pid in self.alive_pids,
            member_of=self.member_of,
            uid=ME,
            own=LAUNCHER,
            boot=self.boot,
            clock=lambda: self.now,
            sleep=self.sleep,
        )


def _proc(pid: int, pgid: int, sid: int = SID, uid: int = ME, command: str = "") -> Process:
    return Process(pid=pid, uid=uid, pgid=pgid, sid=sid, command=command)


def _crashed_run() -> list[Process]:
    """Eight leftovers of a crashed run, as `polder start` leaves them on macOS."""
    return [
        _proc(4100, 4100, command="llama-server"),  # inference
        _proc(4200, 4200, command="uv"),  # fusion
        _proc(4201, 4200, command="python3.12"),  # its Python
        _proc(4300, 4300, command="node"),  # api: pnpm's node
        _proc(4301, 4300, command="node"),  # a grandchild
        _proc(4400, 4400, command="python3.12"),  # an index run: not in run.json
        _proc(4500, 4500),  # a restarted service run-all did not record yet
        _proc(7000, 7000, sid=7000),  # something else entirely
    ]


# ---------------------------------------------------------------------------
# What is a leftover
# ---------------------------------------------------------------------------


def test_an_anchored_session_is_found_gateway_first_with_its_unrecorded_groups():
    fake = FakeOS(_crashed_run())

    found = leftovers.find_leftovers(_info(), fake.system())

    assert found.session == SID
    assert [g.pgid for g in found.groups] == [4300, 4200, 4100, 4400, 4500]
    assert found.names == ["api", "fusion", "inference", "process group 4400", "process group 4500"]
    assert found.shown == [
        "api (node)",
        "fusion (uv)",
        "inference (llama-server)",
        "process group 4400 (python3.12)",
        "process group 4500",
    ]
    assert bool(found)
    assert found.skipped == ""


def test_the_command_shown_is_the_leaders_or_else_the_first_members():
    fake = FakeOS(
        [
            _proc(4301, 4300, command="node"),
            _proc(4302, 4300, command="esbuild"),
            _proc(4100, 4100, command="llama-server"),
            _proc(4101, 4100, command="helper"),
        ]
    )

    found = leftovers.find_leftovers(_info(), fake.system())

    assert found.shown == ["api (node)", "inference (llama-server)"]


@pytest.mark.parametrize(
    ("recorded", "current", "skipped"),
    [
        ("linux:aaaa-bbbb:4026531836", BOOT, leftovers.SKIP_OTHER_BOOT),
        ("linux:7d2f3c1e-0b1a-4c5d-9e8f-123456789abc:4026532999", BOOT, leftovers.SKIP_OTHER_BOOT),
        ("", BOOT, leftovers.SKIP_NO_BOOT),
        ("", "", leftovers.SKIP_UNKNOWN_BOOT),
    ],
    ids=["other-boot", "other-pid-namespace", "missing", "both-unknown"],
)
def test_a_run_file_from_another_boot_or_namespace_is_left_alone(recorded, current, skipped):
    # After a restart (or in a container), the same pids belong to other processes.
    fake = FakeOS(_crashed_run())
    fake.boot = current

    found = leftovers.find_leftovers(_info(boot=recorded), fake.system())

    assert not found
    assert found.skipped == skipped
    assert fake.reads == 0
    assert fake.signals == []


def test_a_recorded_boot_that_cannot_be_compared_now_is_a_check_error():
    # sysctl failing once must not cost the only record: the caller keeps run.json.
    fake = FakeOS(_crashed_run())
    fake.boot = ""

    with pytest.raises(leftovers.LeftoverCheckError, match="cannot tell which start"):
        leftovers.find_leftovers(_info(boot=BOOT), fake.system())
    assert fake.reads == 0
    assert fake.signals == []


def test_an_old_run_file_without_session_says_nothing_about_the_boot():
    fake = FakeOS(_crashed_run())

    found = leftovers.find_leftovers(_info(session=False, groups=(), boot=""), fake.system())

    assert (bool(found), found.skipped) == (False, "")


def test_at_most_64_unrecorded_groups_are_targets():
    extra = [_proc(5000 + n, 5000 + n) for n in range(70)]
    fake = FakeOS([_proc(4300, 4300), *extra])

    found = leftovers.find_leftovers(_info(), fake.system())

    assert len(found.groups) == 1 + leftovers.MAX_EXTRA_GROUPS
    assert [g.pgid for g in found.groups[1:]] == list(range(5000, 5064))


def test_a_recorded_service_that_is_gone_is_not_a_target():
    fake = FakeOS([p for p in _crashed_run() if p.pgid != 4200])

    found = leftovers.find_leftovers(_info(), fake.system())

    assert [g.name for g in found.groups if g.name] == ["api", "inference"]


def test_a_session_without_a_recorded_group_is_left_alone():
    # The session id alone is not enough: no member is in a group run.json names.
    fake = FakeOS([_proc(4400, 4400), _proc(4500, 4500)])

    found = leftovers.find_leftovers(_info(), fake.system())

    assert not found
    assert found.groups == ()


def test_a_recorded_group_in_another_session_anchors_nothing():
    # The recorded group ids now belong to processes of another session (ids reused).
    fake = FakeOS([_proc(4100, 4100, sid=7000), _proc(4300, 4300, sid=7000), _proc(4400, 4400)])

    found = leftovers.find_leftovers(_info(), fake.system())

    assert not found
    assert fake.signals == []


def test_processes_of_another_user_are_never_targets():
    fake = FakeOS(
        [
            _proc(4100, 4100, uid=SOMEONE),
            _proc(4300, 4300),
            _proc(4600, 4600, uid=SOMEONE),
        ]
    )

    found = leftovers.find_leftovers(_info(), fake.system())

    assert [g.pgid for g in found.groups] == [4300]

    only_theirs = FakeOS([_proc(4100, 4100, uid=SOMEONE), _proc(4300, 4300, uid=SOMEONE)])
    assert not leftovers.find_leftovers(_info(), only_theirs.system())


def test_nothing_is_looked_up_while_the_supervisor_runs():
    fake = FakeOS(_crashed_run(), alive={SID})

    found = leftovers.find_leftovers(_info(), fake.system())

    assert not found
    assert fake.reads == 0


@pytest.mark.parametrize(
    "overrides",
    [{"session": False}, {"groups": ()}, {"session": False, "groups": ()}],
    ids=["no-session", "no-groups", "neither"],
)
def test_without_a_session_or_groups_nothing_is_looked_up(overrides):
    fake = FakeOS(_crashed_run())

    assert not leftovers.find_leftovers(_info(**overrides), fake.system())
    assert fake.reads == 0


@pytest.mark.parametrize("pid", [1, *sorted(LAUNCHER)])
def test_a_tampered_session_id_is_never_used(pid):
    # run.json names init or the launcher's own ids as the supervisor.
    fake = FakeOS([_proc(4100, 4100, sid=pid), _proc(4300, 4300, sid=pid)])

    found = leftovers.find_leftovers(_info(pid=pid), fake.system())

    assert not found
    assert fake.reads == 0


def test_groups_of_init_or_of_the_launcher_are_never_targets():
    pgids = [0, 1, *sorted(LAUNCHER)]
    processes = [_proc(4100, 4100), *(_proc(5000 + n, pgid) for n, pgid in enumerate(pgids))]
    groups = (RunGroup("inference", 4100), *(RunGroup(f"g{p}", max(p, 2)) for p in pgids))
    fake = FakeOS(processes)

    found = leftovers.find_leftovers(_info(groups=groups), fake.system())

    assert [g.pgid for g in found.groups] == [4100]


def test_a_group_that_holds_the_launchers_parent_is_never_a_target():
    # The launcher's parent (pid 9003) sits in group 4300 of that session.
    fake = FakeOS([_proc(4100, 4100), _proc(4300, 4300), _proc(9003, 4300)])

    found = leftovers.find_leftovers(_info(), fake.system())

    assert [g.pgid for g in found.groups] == [4100]


def test_on_windows_nothing_is_looked_up():
    assert leftovers.find_leftovers(_info(), windows=True) == Leftovers()


# ---------------------------------------------------------------------------
# Stopping them
# ---------------------------------------------------------------------------


def _found(fake: FakeOS, **overrides: object) -> Leftovers:
    return leftovers.find_leftovers(_info(**overrides), fake.system())


def test_each_group_gets_one_sigterm_in_order_and_no_sigkill_when_all_go():
    fake = FakeOS(_crashed_run())
    found = _found(fake)

    outcome = leftovers.stop_leftovers(found, 20.0, fake.system())

    assert fake.signals == [(4300, TERM), (4200, TERM), (4100, TERM), (4400, TERM), (4500, TERM)]
    assert fake.reads == 3, "one read to find, one before the SIGTERMs, one to see them gone"
    assert outcome.clean == found.names
    assert (outcome.killed, outcome.survived) == ([], [])
    assert [p.pid for p in fake.processes] == [7000], "the other session is untouched"
    assert sum(fake.sleeps) < 1.0, "no waiting once the session is empty"


def test_what_ignores_sigterm_is_killed_after_the_grace_period():
    fake = FakeOS(_crashed_run())
    fake.stubborn = {4200, 4400}
    found = _found(fake)

    outcome = leftovers.stop_leftovers(found, 3.0, fake.system())

    kills = [pgid for pgid, sig in fake.signals if sig == KILL]
    assert kills == [4200, 4400]
    assert outcome.killed == ["fusion", "process group 4400"]
    assert outcome.clean == ["api", "inference", "process group 4500"]
    assert outcome.survived == []
    assert 3.0 <= fake.now < 3.0 + 2 * leftovers.POLL_S


def test_sigkill_goes_only_to_groups_still_in_the_session():
    fake = FakeOS(_crashed_run())
    fake.stubborn = {4200, 4300}
    found = _found(fake)

    def reused_then_poll(seconds: float) -> None:
        # While waiting, group 4300 ends and its id turns up in another session.
        FakeOS.sleep(fake, seconds)
        if any(p.pgid == 4300 and p.sid == SID for p in fake.processes):
            fake.processes = [p for p in fake.processes if p.pgid != 4300]
            fake.processes.append(_proc(4300, 4300, sid=8000))

    fake.sleep = reused_then_poll  # type: ignore[method-assign]

    outcome = leftovers.stop_leftovers(found, 2.0, fake.system())

    assert [pgid for pgid, sig in fake.signals if sig == KILL] == [4200]
    assert "api" in outcome.clean
    assert any(p.pgid == 4300 and p.sid == 8000 for p in fake.processes)


def test_membership_is_checked_again_before_every_signal():
    fake = FakeOS(_crashed_run())
    found = _found(fake)
    original = fake.killpg

    def killpg(pgid: int, sig: int) -> None:
        original(pgid, sig)
        if pgid == 4300:  # while api stops, fusion's group id moves to another session
            fake.processes = [p for p in fake.processes if p.pgid != 4200]
            fake.processes.append(_proc(4200, 4200, sid=8000))

    fake.killpg = killpg  # type: ignore[method-assign]

    outcome = leftovers.stop_leftovers(found, 20.0, fake.system())

    assert (4200, TERM) not in fake.signals
    assert "fusion" in outcome.clean
    assert any(p.pgid == 4200 and p.sid == 8000 for p in fake.processes)


def test_polling_stops_as_soon_as_the_session_is_empty():
    fake = FakeOS(_crashed_run())
    fake.stubborn = {4100}
    found = _found(fake)
    original = fake.sleep

    def sleep(seconds: float) -> None:
        original(seconds)
        if len(fake.sleeps) == 3:  # inference finishes its shutdown late
            fake.processes = [p for p in fake.processes if p.pgid != 4100]

    fake.sleep = sleep  # type: ignore[method-assign]

    outcome = leftovers.stop_leftovers(found, 20.0, fake.system())

    assert len(fake.sleeps) == 3
    assert [sig for _pgid, sig in fake.signals].count(KILL) == 0
    assert "inference" in outcome.clean


def test_a_group_that_even_sigkill_does_not_end_is_reported():
    fake = FakeOS(_crashed_run())
    found = _found(fake)

    def killpg(pgid: int, sig: int) -> None:
        fake.signals.append((pgid, sig))
        if pgid != 4200:
            fake.processes = [p for p in fake.processes if p.pgid != pgid]

    fake.killpg = killpg  # type: ignore[method-assign]

    outcome = leftovers.stop_leftovers(found, 1.0, fake.system())

    assert outcome.survived == ["fusion"]
    assert "fusion" not in outcome.killed
    assert fake.now <= 1.0 + leftovers.KILL_WAIT_S + 2 * leftovers.POLL_S


def test_a_group_that_appears_during_the_stop_is_killed_too():
    fake = FakeOS([_proc(4100, 4100), _proc(4300, 4300)])
    fake.stubborn = {4300}
    found = _found(fake)
    original = fake.sleep

    def sleep(seconds: float) -> None:
        original(seconds)
        if len(fake.sleeps) == 1:  # a service moves a child into a group of its own
            fake.processes.append(_proc(4310, 4310))
            fake.stubborn.add(4310)

    fake.sleep = sleep  # type: ignore[method-assign]

    outcome = leftovers.stop_leftovers(found, 1.0, fake.system())

    assert [pgid for pgid, sig in fake.signals if sig == KILL] == [4300, 4310]
    assert outcome.killed == ["api", "process group 4310"]


@pytest.mark.parametrize(
    ("grace", "waited"),
    [(0.0, 1.0), (-5.0, 1.0), (float("nan"), 20.0), (float("inf"), 20.0), (10_000.0, 120.0)],
    ids=["zero", "negative", "nan", "inf", "huge"],
)
def test_the_grace_period_is_clamped(grace, waited):
    fake = FakeOS([_proc(4300, 4300)])
    fake.stubborn = {4300}
    found = _found(fake)

    leftovers.stop_leftovers(found, grace, fake.system())

    first_kill = fake.signals.index((4300, KILL))
    assert first_kill == 1
    assert waited <= fake.now < waited + 2 * leftovers.POLL_S


@pytest.mark.parametrize("session", [0, 1, *sorted(LAUNCHER)])
def test_a_tampered_session_is_never_stopped(session):
    fake = FakeOS([_proc(4300, 4300, sid=session)])
    tampered = Leftovers(session, (LeftoverGroup(4300, "api"),))

    outcome = leftovers.stop_leftovers(tampered, 1.0, fake.system())

    assert fake.signals == []
    assert fake.reads == 0
    assert (outcome.clean, outcome.killed, outcome.survived) == ([], [], [])


def test_a_table_that_cannot_be_read_during_the_stop_is_an_error():
    fake = FakeOS(_crashed_run())
    found = _found(fake)

    def broken() -> list[Process]:
        raise leftovers.LeftoverCheckError("/bin/ps failed (exit code 1)")

    fake.table = broken  # type: ignore[method-assign]

    with pytest.raises(leftovers.LeftoverCheckError):
        leftovers.stop_leftovers(found, 1.0, fake.system())


def test_nothing_found_means_nothing_signalled():
    fake = FakeOS(_crashed_run())

    outcome = leftovers.stop_leftovers(Leftovers(), 20.0, fake.system())

    assert (outcome.clean, outcome.killed, outcome.survived) == ([], [], [])
    assert fake.signals == []
    assert fake.reads == 0


def test_a_group_of_init_is_never_signalled_even_when_passed_in():
    fake = FakeOS(
        [_proc(4300, 4300), _proc(5000, 1), *(_proc(9100 + n, p) for n, p in enumerate(LAUNCHER))]
    )
    tampered = Leftovers(
        SID, (LeftoverGroup(1), *(LeftoverGroup(p) for p in sorted(LAUNCHER)), LeftoverGroup(4300))
    )

    leftovers.stop_leftovers(tampered, 1.0, fake.system())

    assert {pgid for pgid, _sig in fake.signals} == {4300}


# ---------------------------------------------------------------------------
# Reading the process table
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("4301 (node) S 4300 4300 4000 0 -1 4194560 1 0 0 0", ("S", 4300, 4000)),
        ("4301 (a b) c) R 1 4300 4000 0", ("R", 4300, 4000)),
        ("4301 (x) 1 2 3) S 4300 4310 4000 0 -1", ("S", 4310, 4000)),
        ("4301 ()) Z 1 4300 4000", ("Z", 4300, 4000)),
    ],
    ids=["plain", "space-and-paren", "fake-fields", "only-paren"],
)
def test_proc_stat_is_read_after_the_last_parenthesis(text, expected):
    assert leftovers.parse_proc_stat(text) == expected


@pytest.mark.parametrize(
    "text", ["", "4301 node S 1 2 3", "4301 (node) S 1", "4301 (node) S 1 x 3"], ids=repr
)
def test_a_proc_stat_line_that_does_not_parse_is_none(text):
    assert leftovers.parse_proc_stat(text) is None


def test_the_proc_table_skips_zombies_vanished_and_foreign_entries(tmp_path):
    def entry(pid: str, stat: str | None) -> None:
        folder = tmp_path / pid
        folder.mkdir()
        if stat is not None:
            (folder / "stat").write_text(stat, encoding="utf-8")

    entry("4300", "4300 (pnpm) S 1 4300 4000 0")
    entry("4301", "4301 (node (v22)) S 4300 4300 4000 0")
    entry("4302", "4302 (sh) Z 4300 4300 4000 0")
    entry("4303", None)  # ended between the listing and the read
    entry("self", "1 (pytest) S 1 1 1 0")
    entry("4304", "garbage")
    uid = (tmp_path / "4300").stat().st_uid

    table = leftovers.proc_table(tmp_path)

    assert sorted(table, key=lambda p: p.pid) == [
        Process(4300, uid, 4300, 4000, "pnpm"),
        Process(4301, uid, 4300, 4000, "node (v22)"),
    ]


def test_a_missing_proc_folder_is_an_error(tmp_path):
    with pytest.raises(leftovers.LeftoverCheckError):
        leftovers.proc_table(tmp_path / "missing")


def test_ps_output_with_junk_lines_is_parsed():
    text = (
        "  PID   UID STAT\n"
        "    1     0 Ss   /sbin/launchd\n"
        " 4300   501 S    /usr/bin/node\n"
        "\n"
        " 4301   501 Z    sh\n"
        "garbage here\n"
        " 4302 -1 S\n"
        " 4303   501\n"
        " -5   501 S\n"
        "\x1b[2J 4304 501 S\n"
        " 4305   501 S    /tmp/evil\x1b]0;owned\x07" + "x" * 100 + "\n"
    )

    assert leftovers.parse_ps(text) == [
        (1, 0, "Ss", "launchd"),
        (4300, 501, "S", "node"),
        (4301, 501, "Z", "sh"),
        (4303, 501, "", ""),
        (4305, 501, "S", ("evil]0;owned" + "x" * 100)[: leftovers.MAX_COMMAND]),
    ]


def test_a_hostile_command_name_in_proc_stat_is_cleaned_and_cut():
    stat = "4301 (\x1b[31mred) x)" + "y" * 40 + ") S 1 4300 4000 0"

    command = leftovers.proc_command(stat)

    assert "\x1b" not in command
    assert command == ("[31mred) x)" + "y" * 40)[: leftovers.MAX_COMMAND]
    assert leftovers.parse_proc_stat(stat) == ("S", 4300, 4000)


# ---------------------------------------------------------------------------
# Which start of the computer this is
# ---------------------------------------------------------------------------


def _fake_proc(root: Path, boot: str) -> Path:
    (root / "sys" / "kernel" / "random").mkdir(parents=True)
    (root / "sys" / "kernel" / "random" / "boot_id").write_text(boot + "\n", encoding="ascii")
    (root / "self" / "ns").mkdir(parents=True)
    (root / "self" / "ns" / "pid").write_text("", encoding="ascii")
    return root


def test_on_linux_the_boot_names_the_boot_id_and_the_pid_namespace(tmp_path):
    proc = _fake_proc(tmp_path, "7d2f3c1e-0b1a-4c5d-9e8f-123456789abc")
    namespace = os.stat(proc / "self" / "ns" / "pid").st_ino

    value = leftovers.boot_id("linux", proc=proc)

    assert value == f"linux:7d2f3c1e-0b1a-4c5d-9e8f-123456789abc:{namespace}"


def test_on_linux_without_proc_the_boot_is_unknown(tmp_path):
    assert leftovers.boot_id("linux", proc=tmp_path / "missing") == ""


def test_a_boot_id_of_another_shape_is_unknown(tmp_path):
    proc = _fake_proc(tmp_path, "not a boot id; rm -rf ~")

    assert leftovers.boot_id("linux", proc=proc) == ""


def test_on_macos_the_boot_is_the_boot_session_uuid_from_sysctl():
    calls: list[tuple[list[str], dict[str, object]]] = []

    def run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return subprocess.CompletedProcess(cmd, 0, stdout="0F8A1B2C-3D4E-5F60-7182-93A4B5C6D7E8\n")

    assert leftovers.boot_id("darwin", run=run) == "darwin:0F8A1B2C-3D4E-5F60-7182-93A4B5C6D7E8"
    cmd, kwargs = calls[0]
    assert cmd == ["/usr/sbin/sysctl", "-n", "kern.bootsessionuuid"]
    assert kwargs.get("shell", False) is False
    assert kwargs["env"] == {"LC_ALL": "C"}
    assert kwargs["timeout"] > 0


@pytest.mark.parametrize("failure", ["oserror", "timeout", "exit-code", "empty"])
def test_on_macos_a_failing_sysctl_leaves_the_boot_unknown(failure):
    def run(cmd, **kwargs):
        if failure == "oserror":
            raise FileNotFoundError(cmd[0])
        if failure == "timeout":
            raise subprocess.TimeoutExpired(cmd, 5)
        return subprocess.CompletedProcess(cmd, 1 if failure == "exit-code" else 0, stdout="")

    assert leftovers.boot_id("darwin", run=run) == ""


def test_elsewhere_the_boot_is_unknown():
    assert leftovers.boot_id("win32") == ""
    assert leftovers.boot_id("freebsd14") == ""


def test_the_ps_table_runs_bin_ps_without_a_shell_and_asks_for_sessions():
    calls: list[tuple[list[str], dict[str, object]]] = []
    sessions = {4300: (4000, 4300), 4301: (4000, 4300)}

    def run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout=(
                " 4300 501 S    /opt/homebrew/bin/node\n"
                " 4301 501 S    /Applications/My Tools/llama server\n"
                " 4302 501 Z    sh\n 4303 502 S    zsh\n 4305 501 S    gone\n"
            ),
        )

    def lookup(index: int):
        def get(pid: int) -> int:
            if pid not in sessions:
                raise ProcessLookupError(pid)
            return sessions[pid][index]

        return get

    table = leftovers.ps_table(501, run=run, getsid=lookup(0), getpgid=lookup(1))

    assert table == [
        Process(4300, 501, 4300, 4000, "node"),
        Process(4301, 501, 4300, 4000, "llama server"),
    ]
    cmd, kwargs = calls[0]
    assert cmd[0] == "/bin/ps"
    assert "-A" in cmd
    assert kwargs.get("shell", False) is False
    assert kwargs["env"]["LC_ALL"] == "C"
    assert kwargs["timeout"] > 0


@pytest.mark.parametrize("failure", ["oserror", "timeout", "exit-code"])
def test_a_ps_that_fails_is_an_error(failure):
    def run(cmd, **kwargs):
        if failure == "oserror":
            raise FileNotFoundError(cmd[0])
        if failure == "timeout":
            raise subprocess.TimeoutExpired(cmd, 10)
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="ps: boom")

    with pytest.raises(leftovers.LeftoverCheckError):
        leftovers.ps_table(501, run=run, getsid=lambda pid: 0, getpgid=lambda pid: 0)


# ---------------------------------------------------------------------------
# For real (POSIX): a supervisor that died without stopping its services
# ---------------------------------------------------------------------------

SLEEPER = [sys.executable, "-c", "import time; time.sleep(60)"]

#: The stand-in for run-all under `polder start`: the leader of a session of its own. It starts a
#: service in a group of its own and an escapee in a second group, writes their pids, and dies
#: without stopping them, as a SIGKILLed supervisor does.
HELPER = """
import json, os, subprocess, sys
quiet = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
sleeper = json.loads(sys.argv[2])
service = subprocess.Popen(sleeper, process_group=0, **quiet)
escapee = subprocess.Popen(sleeper, process_group=0, **quiet)
target = sys.argv[1]
with open(target + ".tmp", "w", encoding="utf-8") as out:
    json.dump({"session": os.getpid(), "service": service.pid, "escapee": escapee.pid}, out)
os.replace(target + ".tmp", target)
os._exit(0)
"""


def _poll(condition, timeout_s: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.05)
    return condition()


def _gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    # A process that ended but is not reaped yet (its new parent, init, reaps it shortly).
    if sys.platform.startswith("linux"):
        try:
            stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        except OSError:
            return True
        return (leftovers.parse_proc_stat(stat) or ("",))[0] in ("Z", "X")
    return False


@pytest.fixture
def spawned() -> Iterator[list[int]]:
    """Process groups the test starts; every one is SIGKILLed at the end, whatever happened."""
    groups: list[int] = []
    yield groups
    for pgid in groups:
        with contextlib.suppress(OSError):
            os.killpg(pgid, signal.SIGKILL)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX sessions and process groups")
def test_leftovers_of_a_killed_supervisor_are_stopped_and_nothing_else(tmp_path, spawned):
    decoy = subprocess.Popen(
        SLEEPER,
        start_new_session=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    spawned.append(decoy.pid)
    pids_file = tmp_path / "pids.json"
    helper = subprocess.Popen(
        [sys.executable, "-c", HELPER, str(pids_file), json.dumps(SLEEPER)],
        start_new_session=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        helper.wait(timeout=10)  # reaped: its pid no longer counts as alive
    finally:
        if pids_file.exists():
            pids = json.loads(pids_file.read_text(encoding="utf-8"))
            spawned.extend([pids["service"], pids["escapee"]])
    pids = json.loads(pids_file.read_text(encoding="utf-8"))
    info = RunInfo(
        pid=pids["session"],
        port=40123,
        token="t" * 43,
        session=True,
        # The decoy's group is listed too, but lives in another session: never a target.
        groups=(RunGroup("service", pids["service"]), RunGroup("decoy", decoy.pid)),
        grace_s=5.0,
        boot=leftovers.current_boot(),
    )

    found = leftovers.find_leftovers(info)

    assert [g.pgid for g in found.groups] == [pids["service"], pids["escapee"]]
    assert found.names == ["service", f"process group {pids['escapee']}"]

    outcome = leftovers.stop_leftovers(found, info.grace_s)

    assert outcome.clean == found.names
    assert (outcome.killed, outcome.survived) == ([], [])
    assert _poll(lambda: _gone(pids["service"]) and _gone(pids["escapee"]))
    assert decoy.poll() is None, "the decoy in another session must survive"
    assert not leftovers.find_leftovers(info)
    decoy.kill()
    decoy.wait(timeout=10)


#: run-all under `polder start` again, whose service converts a document with a fake soffice (a
#: shell with a child, as soffice has soffice.bin); run-all is killed during the conversion.
CONVERSION_SERVICE = """
import sys
from polder_sdk import libreoffice
soffice = 'sleep 60 & echo $! > "$1/child"; echo $$ > "$1/leader"; wait'
libreoffice.run_tree(["/bin/sh", "-c", soffice, "soffice", sys.argv[1]], cwd=sys.argv[1],
                     env=libreoffice.conversion_env(), timeout_s=60)
"""
CONVERSION_SUPERVISOR = """
import subprocess, sys, time
service = subprocess.Popen([sys.executable, "-c", sys.argv[1], sys.argv[2]], process_group=0)
with open(sys.argv[2] + "/service", "w", encoding="utf-8") as out:
    out.write(f"{service.pid}\\n")
time.sleep(60)
"""


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX sessions and process groups")
def test_libreoffice_is_found_and_stopped_after_run_all_is_killed(tmp_path, spawned):
    """It has a group of its own, inside run-all's session (#459)."""
    supervisor = subprocess.Popen(
        [sys.executable, "-c", CONVERSION_SUPERVISOR, CONVERSION_SERVICE, str(tmp_path)],
        start_new_session=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    spawned.append(supervisor.pid)

    def pid(name: str) -> int:
        file = tmp_path / name
        text = file.read_text(encoding="utf-8") if file.exists() else ""
        return int(text) if text.endswith("\n") else 0

    started = _poll(lambda: all(pid(name) for name in ("service", "leader", "child")), 30.0)
    spawned.extend(p for p in (pid("service"), pid("leader")) if p)
    assert started, "the conversion did not start"
    supervisor.kill()
    supervisor.wait(timeout=10)
    info = RunInfo(
        pid=supervisor.pid,
        port=40123,
        token="t" * 43,
        session=True,
        groups=(RunGroup("filesystem", pid("service")),),
        grace_s=5.0,
        boot=leftovers.current_boot(),
    )

    found = leftovers.find_leftovers(info)
    assert {g.pgid for g in found.groups} == {pid("service"), pid("leader")}
    outcome = leftovers.stop_leftovers(found, info.grace_s)

    assert outcome.survived == []
    assert _poll(lambda: _gone(pid("leader")) and _gone(pid("child")))
