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
- the run file is from this start of the computer and, on Linux, this pid namespace (``boot``,
  see :func:`boot_id`): after a restart, or read from a container or another computer that
  shares the folder, the same pids belong to other processes;
- the process belongs to the current user, and its session id is the supervisor's pid;
- at least one process of that session is in a group the run file names (the anchor). A session
  id alone is a number; a recorded group inside it is what makes it that run.

Then every process group of the session is stopped: the recorded ones gateway first (the reverse
of the inventory, as the stop protocol does), then at most :data:`MAX_EXTRA_GROUPS` others
(index runs, setup jobs, a restart run-all had not recorded yet) by id. Never a pid, group, or
session id of 1 or lower, nor the caller's own pid, group, session, or parent, nor a group that
holds one of them.

:func:`stop_leftovers` sends SIGTERM to each group, waits up to the grace period for the session
to empty, then sends SIGKILL to the groups still in it. The process table is read once per pass;
right before each signal, a member of the group is asked again for its group and session. Each
group is shown with the command name of its leader (hostile text: cleaned and cut short), so a
wrong match is visible. Standard library only; the process table, the signals, the boot
identifier, the clock, and the sleep are injectable (:class:`System`) for tests.
"""

from __future__ import annotations

import functools
import math
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path

from polder_sdk.runfile import RunInfo, pid_alive, valid_boot

SIGTERM = int(signal.SIGTERM)
#: Not defined on Windows, where nothing is signalled; the number is POSIX's.
SIGKILL = int(getattr(signal, "SIGKILL", 9))
#: The grace period between SIGTERM and SIGKILL, from the run file, clamped to this range.
MIN_GRACE_S, MAX_GRACE_S, DEFAULT_GRACE_S = 1.0, 120.0, 20.0
#: How often the process table is read while waiting.
POLL_S = 0.25
#: How long to wait for the processes to end after SIGKILL before naming the survivors.
KILL_WAIT_S = 5.0
#: At most this many groups of the session that the run file does not name are stopped.
MAX_EXTRA_GROUPS = 64
#: How many members of a group are asked, right before a signal, whether it is still there.
_MEMBER_CHECKS = 8
#: A command name is shown with at most this many characters.
MAX_COMMAND = 32
#: macOS (and any POSIX system without /proc): ``ps`` by absolute path, never from ``PATH``.
PS = "/bin/ps"
PS_TIMEOUT_S = 10.0
#: macOS: the boot session's UUID, by absolute path.
SYSCTL = "/usr/sbin/sysctl"
SYSCTL_TIMEOUT_S = 5.0
PROC = Path("/proc")
#: Process states of a process that has ended but is not reaped yet: it cannot be signalled.
_ENDED_STATES = ("Z", "X")

#: Why nothing is looked up (Leftovers.skipped).
SKIP_UNKNOWN_BOOT = "Polder cannot tell which start of this computer this is"
SKIP_NO_BOOT = "the run file does not say which start of this computer it is from"
SKIP_OTHER_BOOT = (
    "the run file is from an earlier start of this computer, or from another system that shares "
    "the folder"
)


class LeftoverCheckError(OSError):
    """The process table could not be read: what an earlier run left behind is unknown."""


@dataclass(frozen=True)
class Process:
    """One entry of the process table."""

    pid: int
    uid: int
    pgid: int
    sid: int
    #: The command name, cleaned (see :func:`clean_command`).
    command: str = ""


@dataclass(frozen=True)
class LeftoverGroup:
    """A process group to stop, with the service run.json names for it ("" when none) and the
    command name of its leader (or of its first member when the leader is gone)."""

    pgid: int
    name: str = ""
    command: str = ""

    @property
    def label(self) -> str:
        return self.name or f"process group {self.pgid}"

    @property
    def shown(self) -> str:
        """The label with the command name: ``api (node)``."""
        return f"{self.label} ({self.command})" if self.command else self.label


@dataclass(frozen=True)
class Leftovers:
    """The groups of a dead supervisor's session, in the order they are stopped.

    ``skipped`` says why nothing was looked up when the run file could have had leftovers but
    is not from this start of the computer ("" otherwise).
    """

    session: int = 0
    groups: tuple[LeftoverGroup, ...] = ()
    skipped: str = ""

    def __bool__(self) -> bool:
        return bool(self.groups)

    @property
    def names(self) -> list[str]:
        return [group.label for group in self.groups]

    @property
    def shown(self) -> list[str]:
        return [group.shown for group in self.groups]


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
    #: (process group, session) of one pid now; None when it is gone.
    member_of: Callable[[int], tuple[int, int] | None]
    uid: int
    #: The caller's own pid, process group, session, and parent: never signalled.
    own: frozenset[int]
    #: This start of the computer (:func:`boot_id`); "" when unknown.
    boot: str
    clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep


# ---------------------------------------------------------------------------
# Which start of the computer this is
# ---------------------------------------------------------------------------


def boot_id(
    platform: str = sys.platform,
    *,
    proc: Path = PROC,
    run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> str:
    """This start of the computer, as run.json records it; "" when it cannot be told.

    Linux: ``linux:<boot_id>:<inode of /proc/self/ns/pid>``, so a run file read in another pid
    namespace (a container that mounts the folder) does not match. macOS:
    ``darwin:<kern.bootsessionuuid>`` from ``/usr/sbin/sysctl`` (no shell, fixed locale, a
    timeout). Anything else, or a value of another shape, is "".
    """
    if platform.startswith("linux"):
        try:
            boot = (proc / "sys" / "kernel" / "random" / "boot_id").read_text(
                encoding="ascii", errors="replace"
            )
            namespace = os.stat(proc / "self" / "ns" / "pid").st_ino
        except OSError:
            return ""
        value = f"linux:{boot.strip()}:{namespace}"
    elif platform == "darwin":
        try:
            done = run(
                [SYSCTL, "-n", "kern.bootsessionuuid"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env={"LC_ALL": "C"},
                timeout=SYSCTL_TIMEOUT_S,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return ""
        if done.returncode != 0:
            return ""
        value = f"darwin:{(done.stdout or '').strip()}"
    else:
        return ""
    return value if valid_boot(value) else ""


@functools.cache
def current_boot() -> str:
    """:func:`boot_id` of this computer, asked once per process."""
    return boot_id()


def _boot_problem(recorded: str, current: str) -> str:
    if not current:
        return SKIP_UNKNOWN_BOOT
    if not recorded:
        return SKIP_NO_BOOT
    return "" if recorded == current else SKIP_OTHER_BOOT


# ---------------------------------------------------------------------------
# The process table
# ---------------------------------------------------------------------------


def clean_command(text: str) -> str:
    """A command name fit to show: printable characters only, at most :data:`MAX_COMMAND`."""
    return "".join(c for c in text if c.isprintable()).strip()[:MAX_COMMAND]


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


def proc_command(text: str) -> str:
    """The command name in a ``/proc/<pid>/stat`` line (between the first ``(`` and the last
    ``)``), cleaned."""
    start, end = text.find("("), text.rfind(")")
    return clean_command(text[start + 1 : end]) if 0 <= start < end else ""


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
        text = raw.decode("utf-8", errors="replace")
        parsed = parse_proc_stat(text)
        if parsed is None or parsed[0] in _ENDED_STATES:
            continue
        table.append(Process(int(entry.name), uid, parsed[1], parsed[2], proc_command(text)))
    return table


def parse_ps(text: str) -> list[tuple[int, int, str, str]]:
    """(pid, uid, state, command) from ``ps -o pid= -o uid= -o stat= -o comm=``; lines that do not
    parse are left out. The command is the last column and may hold spaces; on macOS it is a
    path, of which the last part is kept."""
    rows: list[tuple[int, int, str, str]] = []
    for line in text.splitlines():
        parts = line.split(None, 3)
        if len(parts) < 2:
            continue
        try:
            pid, uid = int(parts[0]), int(parts[1])
        except ValueError:
            continue
        if pid > 0 and uid >= 0:
            state = parts[2] if len(parts) > 2 else ""
            command = parts[3].strip().rsplit("/", 1)[-1] if len(parts) > 3 else ""
            rows.append((pid, uid, state, clean_command(command)))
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
            [PS, "-A", "-ww", "-o", "pid=", "-o", "uid=", "-o", "stat=", "-o", "comm="],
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
    for pid, owner, state, command in parse_ps(done.stdout or ""):
        if owner != uid or state.startswith(_ENDED_STATES):
            continue
        try:
            sid, pgid = getsid(pid), getpgid(pid)
        except OSError:
            continue
        table.append(Process(pid, owner, pgid, sid, command))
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

    def member_of(pid: int) -> tuple[int, int] | None:
        try:
            return os.getpgid(pid), os.getsid(pid)
        except OSError:
            return None

    return System(
        processes=processes,
        killpg=os.killpg,
        alive=pid_alive,
        member_of=member_of,
        uid=uid,
        own=own,
        boot=current_boot(),
    )


# ---------------------------------------------------------------------------
# Finding and stopping
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Group:
    """One process group of the session in one reading: its members (the leader first) and the
    leader's command name."""

    members: tuple[int, ...]
    command: str


def _session_groups(system: System, sid: int) -> dict[int, _Group]:
    """The process groups of session ``sid`` that may be signalled, by id (one table read).

    Only the user's own processes count. Never group 1 or lower, a group of the caller, or a
    group that holds the caller's own pid or parent.
    """
    members = [p for p in system.processes() if p.uid == system.uid and p.sid == sid]
    banned = set(system.own) | {p.pgid for p in members if p.pid in system.own}
    by_group: dict[int, list[Process]] = {}
    for p in sorted(members, key=lambda p: (p.pid != p.pgid, p.pid)):  # leaders first, then by pid
        if p.pgid > 1 and p.pgid not in banned:
            by_group.setdefault(p.pgid, []).append(p)
    return {
        pgid: _Group(tuple(p.pid for p in inside), inside[0].command)
        for pgid, inside in sorted(by_group.items())
    }


def _still_in(system: System, pgid: int, sid: int, group: _Group | None) -> bool:
    """True when a member of the group is, right now, still in group ``pgid`` of session
    ``sid``: checked right before each signal."""
    if group is None:
        return False
    return any(system.member_of(pid) == (pgid, sid) for pid in group.members[:_MEMBER_CHECKS])


def find_leftovers(
    info: RunInfo, system: System | None = None, *, windows: bool | None = None
) -> Leftovers:
    """The process groups the dead supervisor of ``info`` left running (see the module notes).

    Nothing (and the process table is not read) while the supervisor runs, without ``session``
    or ``groups``, for a session id of 1 or lower or the caller's own, and on Windows. Nothing
    either for a run file from another start of the computer or another pid namespace; then
    ``skipped`` says so.

    Raises:
        LeftoverCheckError: the process table could not be read, or the run file names its boot
            and the current one cannot be read.
    """
    if system is None:
        if sys.platform == "win32" if windows is None else windows:
            return Leftovers()
        system = posix_system()
    sid = info.pid
    if not info.session or not info.groups or sid <= 1 or sid in system.own:
        return Leftovers()
    skipped = _boot_problem(info.boot, system.boot)
    if skipped == SKIP_UNKNOWN_BOOT and info.boot:
        # The run file names its boot, but this one cannot be read now (a failing sysctl): that is
        # a failed check, not "another boot", so the caller keeps the run file for a retry.
        raise LeftoverCheckError(SKIP_UNKNOWN_BOOT)
    if skipped:
        return Leftovers(skipped=skipped)
    if system.alive(sid):
        return Leftovers()
    present = _session_groups(system, sid)
    names: dict[int, str] = {}
    for group in reversed(info.groups):
        if group.pgid in present:
            names.setdefault(group.pgid, group.name)
    if not names:
        return Leftovers()
    extras = [pgid for pgid in present if pgid not in names][:MAX_EXTRA_GROUPS]
    ordered = [LeftoverGroup(pgid, name, present[pgid].command) for pgid, name in names.items()]
    ordered += [LeftoverGroup(pgid, "", present[pgid].command) for pgid in extras]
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


def _wait_for_empty(system: System, sid: int, until: float) -> dict[int, _Group]:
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
    up to ``grace_s`` seconds (clamped to 1 to 120) for the session to empty; polling stops as
    soon as it is. Every group still in the session then gets SIGKILL, up to
    :data:`MAX_EXTRA_GROUPS` that turned up meanwhile too. Groups not in the session at the time
    of a signal are never signalled, nor is a session of 1 or lower or the caller's own.

    Raises:
        LeftoverCheckError: the process table could not be read (the stop may be partial).
    """
    outcome = StopOutcome()
    sid = found.session
    if not found or sid <= 1:
        return outcome
    if system is None:
        system = posix_system()
    if sid in system.own:
        return outcome
    labels = {group.pgid: group.label for group in found.groups}
    snapshot = _session_groups(system, sid)
    for pgid in labels:
        if _still_in(system, pgid, sid, snapshot.get(pgid)):
            _signal(system, pgid, SIGTERM)
    live = _wait_for_empty(system, sid, system.clock() + clamped_grace(grace_s))
    # The groups found first, then any that turned up while waiting.
    extras = [pgid for pgid in live if pgid not in labels][:MAX_EXTRA_GROUPS]
    order = [pgid for pgid in labels if pgid in live] + extras
    killed = [
        pgid
        for pgid in order
        if _still_in(system, pgid, sid, live.get(pgid)) and _signal(system, pgid, SIGKILL)
    ]
    survivors = _wait_for_empty(system, sid, system.clock() + KILL_WAIT_S) if order else {}
    late = [p for p in survivors if p not in labels and p not in extras]
    for pgid in [*labels, *extras, *late][: len(labels) + MAX_EXTRA_GROUPS]:
        label = labels.get(pgid) or LeftoverGroup(pgid).label
        if pgid in survivors:
            outcome.survived.append(label)
        elif pgid in killed:
            outcome.killed.append(label)
        elif pgid in labels:
            outcome.clean.append(label)
    return outcome
