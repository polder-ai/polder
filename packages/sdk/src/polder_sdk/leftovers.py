"""What a supervisor that was killed left behind, and how to stop it (macOS, Linux; ADR 0016).

``polder start`` runs ``tools/run-all.py`` in a session of its own, and run-all starts every
service in a process group of its own inside that session (ADR 0015). Whatever a service starts
stays in the session, also when it moves to a group of its own. When run-all is killed (``kill
-9``, a crash, Force Quit), its services keep running and keep their ports, and ``run.json`` is
the only record of the run. On Windows the job object ends them instead; there this module does
nothing.

A process is a leftover only when all of this holds:

- the run file says run-all led its own session (``session``) and names service groups
  (``groups``), and the supervisor's pid no longer runs;
- the process belongs to the current user, and its session id is the supervisor's pid;
- at least one process of that session is in a group the run file names (the anchor). A session
  id alone is a number; a recorded group inside it is what makes it that run.

Then every process group of the session is stopped: the recorded ones gateway first (the reverse
of the inventory, as the stop protocol does), then the others (index runs, setup jobs, a restart
run-all had not recorded yet) by id. Never a pid, group, or session id of 1 or lower, nor the
caller's own pid, group, session, or parent, nor a group that holds one of them.

:func:`stop_leftovers` sends SIGTERM to each group, waits up to the grace period for the session
to empty, then sends SIGKILL to the groups still in it, and checks membership again before
every signal. Standard library only; the process table, the signals, the clock, and the sleep
are injectable (:class:`System`) for tests.
"""

from __future__ import annotations

import math
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path

from polder_sdk.runfile import RunInfo, pid_alive

SIGTERM = int(signal.SIGTERM)
#: Not defined on Windows, where nothing is signalled; the number is POSIX's.
SIGKILL = int(getattr(signal, "SIGKILL", 9))
#: The grace period between SIGTERM and SIGKILL, from the run file, clamped to this range.
MIN_GRACE_S, MAX_GRACE_S, DEFAULT_GRACE_S = 1.0, 120.0, 20.0
#: How often the process table is read while waiting.
POLL_S = 0.25
#: How long to wait for the processes to end after SIGKILL before naming the survivors.
KILL_WAIT_S = 5.0
#: macOS (and any POSIX system without /proc): ``ps`` by absolute path, never from ``PATH``.
PS = "/bin/ps"
PS_TIMEOUT_S = 10.0
PROC = Path("/proc")
#: Process states of a process that has ended but is not reaped yet: it cannot be signalled.
_ENDED_STATES = ("Z", "X")


class LeftoverCheckError(OSError):
    """The process table could not be read: what an earlier run left behind is unknown."""


@dataclass(frozen=True)
class Process:
    """One entry of the process table."""

    pid: int
    uid: int
    pgid: int
    sid: int


@dataclass(frozen=True)
class LeftoverGroup:
    """A process group to stop, with the service run.json names for it ("" when none)."""

    pgid: int
    name: str = ""

    @property
    def label(self) -> str:
        return self.name or f"process group {self.pgid}"


@dataclass(frozen=True)
class Leftovers:
    """The groups of a dead supervisor's session, in the order they are stopped."""

    session: int = 0
    groups: tuple[LeftoverGroup, ...] = ()

    def __bool__(self) -> bool:
        return bool(self.groups)

    @property
    def names(self) -> list[str]:
        return [group.label for group in self.groups]


@dataclass
class StopOutcome:
    """Which groups ended on SIGTERM, which needed SIGKILL, and which still run."""

    clean: list[str] = field(default_factory=list)
    killed: list[str] = field(default_factory=list)
    survived: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class System:
    """Everything the cleanup asks of the operating system; tests pass their own."""

    processes: Callable[[], Iterable[Process]]
    killpg: Callable[[int, int], None]
    alive: Callable[[int], bool]
    uid: int
    #: The caller's own pid, process group, session, and parent: never signalled.
    own: frozenset[int]
    clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep


# ---------------------------------------------------------------------------
# The process table
# ---------------------------------------------------------------------------


def parse_proc_stat(text: str) -> tuple[str, int, int] | None:
    """(state, process group, session) from a Linux ``/proc/<pid>/stat``; None if malformed.

    The command name in parentheses may hold spaces and ``)``; the fields after it never do, so
    they are read after the last ``)``: state, parent, process group, session.
    """
    _name, closing, rest = text.rpartition(")")
    fields = rest.split()
    if not closing or len(fields) < 4:
        return None
    try:
        return fields[0], int(fields[2]), int(fields[3])
    except ValueError:
        return None


def proc_table(root: Path = PROC) -> list[Process]:
    """Every process in ``/proc`` (Linux) that has not ended; the owner is the folder's.

    A process that ends while the table is read is left out.

    Raises:
        LeftoverCheckError: ``root`` cannot be listed.
    """
    try:
        entries = list(os.scandir(root))
    except OSError as exc:
        raise LeftoverCheckError(f"cannot read {root} ({exc})") from exc
    table: list[Process] = []
    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            uid = entry.stat().st_uid
            raw = (Path(entry.path) / "stat").read_bytes()
        except OSError:
            continue
        parsed = parse_proc_stat(raw.decode("utf-8", errors="replace"))
        if parsed is None or parsed[0] in _ENDED_STATES:
            continue
        table.append(Process(int(entry.name), uid, parsed[1], parsed[2]))
    return table


def parse_ps(text: str) -> list[tuple[int, int, str]]:
    """(pid, uid, state) from ``ps -o pid= -o uid= -o stat=``; lines that do not parse are left
    out."""
    rows: list[tuple[int, int, str]] = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        try:
            pid, uid = int(parts[0]), int(parts[1])
        except ValueError:
            continue
        if pid > 0 and uid >= 0:
            rows.append((pid, uid, parts[2] if len(parts) > 2 else ""))
    return rows


def ps_table(
    uid: int,
    *,
    run: Callable[..., subprocess.CompletedProcess[str]],
    getsid: Callable[[int], int],
    getpgid: Callable[[int], int],
) -> list[Process]:
    """The processes of ``uid`` that have not ended, from ``/bin/ps`` (macOS).

    No shell, a fixed locale, and a timeout. ``ps`` on macOS does not show session ids, so each
    process is asked for its session and group; one that ended meanwhile is left out.

    Raises:
        LeftoverCheckError: ``ps`` could not be run or failed.
    """
    try:
        done = run(
            [PS, "-A", "-o", "pid=", "-o", "uid=", "-o", "stat="],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env={"LC_ALL": "C"},
            timeout=PS_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise LeftoverCheckError(f"{PS} could not be run ({type(exc).__name__})") from exc
    if done.returncode != 0:
        raise LeftoverCheckError(f"{PS} failed (exit code {done.returncode})")
    table: list[Process] = []
    for pid, owner, state in parse_ps(done.stdout or ""):
        if owner != uid or state.startswith(_ENDED_STATES):
            continue
        try:
            sid, pgid = getsid(pid), getpgid(pid)
        except OSError:
            continue
        table.append(Process(pid, owner, pgid, sid))
    return table


def posix_system() -> System:
    """This computer's process table and signals (macOS, Linux).

    Raises:
        OSError: on Windows.
    """
    if sys.platform == "win32":
        raise OSError("process groups and sessions are POSIX only")
    uid = os.getuid()
    own = frozenset({os.getpid(), os.getpgid(0), os.getsid(0), os.getppid()})

    def processes() -> list[Process]:
        if sys.platform.startswith("linux"):
            return proc_table()
        return ps_table(uid, run=subprocess.run, getsid=os.getsid, getpgid=os.getpgid)

    return System(processes=processes, killpg=os.killpg, alive=pid_alive, uid=uid, own=own)


# ---------------------------------------------------------------------------
# Finding and stopping
# ---------------------------------------------------------------------------


def _session_groups(system: System, sid: int) -> list[int]:
    """The process groups of session ``sid`` that may be signalled, by id.

    Only the user's own processes count. Never group 1 or lower, a group of the caller, or a
    group that holds the caller's own pid or parent.
    """
    members = [p for p in system.processes() if p.uid == system.uid and p.sid == sid]
    banned = set(system.own) | {p.pgid for p in members if p.pid in system.own}
    return sorted({p.pgid for p in members if p.pgid > 1 and p.pgid not in banned})


def find_leftovers(
    info: RunInfo, system: System | None = None, *, windows: bool | None = None
) -> Leftovers:
    """The process groups the dead supervisor of ``info`` left running (see the module notes).

    Nothing (and the process table is not read) while the supervisor runs, without ``session``
    or ``groups``, for a session id of 1 or lower or the caller's own, and on Windows.

    Raises:
        LeftoverCheckError: the process table could not be read.
    """
    if system is None:
        if sys.platform == "win32" if windows is None else windows:
            return Leftovers()
        system = posix_system()
    sid = info.pid
    if not info.session or not info.groups or sid <= 1 or sid in system.own:
        return Leftovers()
    if system.alive(sid):
        return Leftovers()
    present = set(_session_groups(system, sid))
    recorded = [group for group in reversed(info.groups) if group.pgid in present]
    if not recorded:
        return Leftovers()
    known = {group.pgid for group in recorded}
    ordered = [LeftoverGroup(group.pgid, group.name) for group in recorded]
    ordered += [LeftoverGroup(pgid) for pgid in sorted(present - known)]
    return Leftovers(sid, tuple(ordered))


def clamped_grace(grace_s: float) -> float:
    """The grace period between SIGTERM and SIGKILL: ``grace_s`` clamped to 1 to 120 seconds (20
    when it is not a finite number)."""
    if not math.isfinite(grace_s):
        return DEFAULT_GRACE_S
    return min(max(grace_s, MIN_GRACE_S), MAX_GRACE_S)


def _signal(system: System, pgid: int, sig: int) -> bool:
    """Send ``sig`` to the group; False when it is gone or may not be signalled."""
    try:
        system.killpg(pgid, sig)
    except (ProcessLookupError, PermissionError):
        return False
    return True


def _wait_for_empty(system: System, sid: int, until: float) -> list[int]:
    """Read the session's groups until none is left or ``until`` passes; the last reading."""
    live = _session_groups(system, sid)
    while live and system.clock() < until:
        system.sleep(POLL_S)
        live = _session_groups(system, sid)
    return live


def stop_leftovers(
    found: Leftovers, grace_s: float = DEFAULT_GRACE_S, system: System | None = None
) -> StopOutcome:
    """Stop what :func:`find_leftovers` found: SIGTERM, the grace period, then SIGKILL.

    Each group of ``found`` gets SIGTERM in order, only while it is still in the session. Then
    up to ``grace_s`` seconds (clamped to 1 to 120) for the session to empty; polling stops as soon
    as it is. Every group still in the session then gets SIGKILL, a group that turned up
    meanwhile too. Groups not in the session at the time of a signal are never signalled.
    """
    outcome = StopOutcome()
    if not found:
        return outcome
    if system is None:
        system = posix_system()
    sid = found.session
    labels = {group.pgid: group.label for group in found.groups}
    for group in found.groups:
        if group.pgid in _session_groups(system, sid):  # checked again before each signal
            _signal(system, group.pgid, SIGTERM)
    live = _wait_for_empty(system, sid, system.clock() + clamped_grace(grace_s))
    # The groups found first, then any that turned up while waiting.
    order = [pgid for pgid in labels if pgid in live] + [p for p in live if p not in labels]
    killed = [
        pgid
        for pgid in order
        if pgid in _session_groups(system, sid) and _signal(system, pgid, SIGKILL)
    ]
    survivors = _wait_for_empty(system, sid, system.clock() + KILL_WAIT_S) if order else []
    extra = [p for p in order if p not in labels]
    extra += [p for p in survivors if p not in labels and p not in extra]
    for pgid in [*labels, *extra]:
        label = labels.get(pgid) or LeftoverGroup(pgid).label
        if pgid in survivors:
            outcome.survived.append(label)
        elif pgid in killed:
            outcome.killed.append(label)
        elif pgid in labels:
            outcome.clean.append(label)
    return outcome
