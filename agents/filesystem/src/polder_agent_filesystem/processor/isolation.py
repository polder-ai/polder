"""Parse files in child processes with a hard time limit and a memory cap (issue #244).

A parser library that loops or allocates without bound on one bad file must not stall a run or
take down the process that serves ``/search`` and ``/ask``. :class:`ParseProcesses` therefore
runs every task in a child process, started with the ``spawn`` method on every operating system
(no ``fork`` of a process that runs threads), and ends that child when a task runs longer than
``parsers.file_timeout_s``. The task then comes back as :class:`Stopped`, the child is replaced
for the next task, and the other tasks are not affected. A child serves task after task until it
is stopped, so the cost of starting one (importing the parsers, about 0.3 s) is paid once per run
and once per stopped file, not once per file.

The memory cap (``parsers.file_memory_limit_mb``, 0 for none) depends on the operating system:

- **Linux** (and other POSIX systems except macOS): ``RLIMIT_DATA`` in the child. The kernel
  enforces it (since Linux 4.7 also for ``mmap``): an allocation above the cap fails, Python
  raises ``MemoryError`` and the task comes back as stopped for memory. A C library that does not
  handle a failed allocation may end the child instead; that comes back as a crash.
- **macOS**: the kernel does not enforce ``RLIMIT_AS`` or ``RLIMIT_DATA`` for the allocations
  Python and the parser libraries make, so a watchdog thread in the child compares the peak
  resident size (``getrusage``) with the cap every ``_WATCH_INTERVAL_S`` and ends the child above
  it; the child also compares it once more when a task returns, so a task that went over the cap
  between two checks is reported as stopped for memory rather than leaving a child that the
  watchdog ends while it waits for the next task. Best effort: an allocation burst can overshoot by
  what it allocates within one interval, and a C call that holds the GIL delays the check until it
  returns. The time limit is the backstop.
- **Windows**: the child puts itself in a Job object with ``JOB_OBJECT_LIMIT_PROCESS_MEMORY``
  (committed memory); an allocation above it fails as on Linux. The job also ends the child's own
  child processes (LibreOffice, Tesseract) when the child ends. When the job cannot be set up, the
  run logs one warning and only the time limit applies.

On Linux and macOS LibreOffice runs in a session of its own (``polder_sdk.libreoffice.run_tree``),
which a signal to the child's process group does not reach. A child is therefore stopped with
``SIGTERM`` first: it then kills the process group of every conversion it still runs
(``end_live_trees``) and ends; ``SIGKILL`` follows after ``_TERM_WAIT_S`` for a child that does
not get to its handler (a C call that holds the GIL). A process that runs parse children wraps its
work in :func:`children_end_first_on_sigterm`, so a ``SIGTERM`` to it (a project or incognito
job that is cancelled or stopped, ``polder stop`` during a pipeline run) reaches its children
before it ends: on Linux its end would kill them at once (``PR_SET_PDEATHSIG``), before they ended
their conversions. Tesseract stays in the child's process group and runs with its own time limit
(``parsers.ocr.timeout_s``).

Every child gets a private temporary directory, made by the parent (``tempfile.mkdtemp``, so only
this user can read it) and set as ``TMPDIR``/``TEMP``/``TMP`` and ``tempfile.tempdir`` in the
child before any work. Files a parser converts there (LibreOffice output, its profile) are removed
by the parent when the child ends, also when it was killed in the middle of a conversion.

A child whose parent is gone ends itself: on Linux the kernel kills it at once
(``PR_SET_PDEATHSIG``), also while it holds the GIL in a C call; elsewhere the watchdog thread
notices within ``_WATCH_INTERVAL_S`` once it gets the GIL. ``PR_SET_PDEATHSIG`` fires when the
*thread* that started the child ends, so one :class:`ParseProcesses` must be used from one thread
from start to close (a run or an ingest job does: it runs within one call, also when that call is
an ``asyncio.to_thread`` worker, which outlives the call).

The child sends its log records to the parent over the same pipe as its results, so they reach the
agent's log file in order (``logging_config.init_worker_logging``). At most
``_MAX_RECORDS_PER_TASK`` records per task are sent; the rest are counted and reported in one
summary record. The parent reads what a child sends as data from a process that parses hostile
files: log records arrive as plain tuples and are rebuilt here, and every message is unpickled with
a :class:`_RestrictedUnpickler` that refuses every class except the ones the caller allows for its
results. A child that sends anything else is ended and its task fails. The parent reads a bounded
number of messages at a time, so a child that floods the pipe cannot keep it from its deadlines.

A caller that must be able to stop its work early (the agent server's own pipeline run and its
calculations, which run in a thread that no signal reaches) passes a ``stop`` event. Once it is
set, :class:`ParseProcesses` starts no task, ends its busy children as above (``SIGTERM`` first,
so they end their conversions) within ``_STOP_POLL_S`` plus their exit, and raises
:class:`ParseStopped`. A child that ended by a ``SIGTERM`` this module did not send (a stop of the
whole process group) raises it too once the caller's ``stop`` is set within ``_SIGNAL_WAIT_S``:
the task was not at fault, so it gets no outcome. Without a ``stop`` event, or when it stays
unset, such a child counts as crashed. Parse children ignore ``SIGINT`` (and ``SIGBREAK`` on
Windows), which reach the whole process group or console: the parent decides when they end.

Reasons in :class:`Stopped` never name the file: the caller logs them at INFO and up and stores
them as the file's error.
"""

from __future__ import annotations

import contextlib
import io
import logging
import multiprocessing
import os
import pickle
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from multiprocessing.connection import Connection, wait
from multiprocessing.context import SpawnProcess
from typing import Any

from polder_sdk import libreoffice

logger = logging.getLogger("filesystem.parser")

#: Kinds of :class:`Stopped`.
TIMEOUT = "timeout"
MEMORY = "memory"
CRASHED = "crashed"
FAILED = "failed"

#: Exit code of a child that ended itself above the memory cap (the macOS watchdog).
_EXIT_OVER_MEMORY = 86
#: Exit code of a child that ended itself because its parent was gone.
_EXIT_ORPHANED = 87
#: Seconds between two checks of the watchdog thread (parent alive; on macOS also the memory).
_WATCH_INTERVAL_S = 0.1

# Internal timings, not configuration: neither depends on the documents or the hardware profile
# in a way a user would tune, and both only bound how long the agent waits for its own children.
#: Seconds a new child may take to start (import the parsers, apply the cap) before the run fails.
#: Far above a normal start (about 0.3 s); only a broken installation or a cap too low for the
#: interpreter reaches it.
_START_TIMEOUT_S = 120.0
#: Seconds the parent waits for a child to end (asked to, or after a kill) before it moves on.
_EXIT_WAIT_S = 5.0
#: Seconds a child gets after ``SIGTERM`` to end its conversions before it gets ``SIGKILL``. Below
#: ``polder_sdk.libreoffice.TERM_GRACE_S``, the grace the server gives an ingest job.
_TERM_WAIT_S = 1.0
#: Seconds between two looks at a forwarded child (:func:`sigterm_reaches`) while it ends.
_FORWARD_POLL_S = 0.02
#: Seconds at most between two looks at the caller's ``stop`` event while children work.
_STOP_POLL_S = 0.1
#: Seconds a child ended by a ``SIGTERM`` from outside waits for the caller's ``stop`` event,
#: set by the same stop of the server (see :meth:`ParseProcesses._stopping`).
_SIGNAL_WAIT_S = 1.0

#: Log records one task may send to the parent; the rest are dropped and counted (issue #244).
_MAX_RECORDS_PER_TASK = 1000
#: Messages the parent reads from one child before it looks at the deadlines again.
_MAX_MESSAGES_PER_DRAIN = 1000

#: Linux ``prctl`` option: the signal this process gets when the thread that started it ends.
_PR_SET_PDEATHSIG = 1

#: How the memory cap was applied in a child (sent to the parent with "ready").
CAP_OFF = "off"
CAP_RLIMIT = "rlimit_data"
CAP_WATCHDOG = "watchdog"
CAP_JOB = "job_object"
CAP_UNAVAILABLE = "unavailable"


@dataclass(frozen=True)
class ParseLimits:
    """Limits for one task in a child process, and the child's log level."""

    timeout_s: float
    memory_mb: int = 0  # 0 = no memory cap
    log_level: str = "INFO"


@dataclass(frozen=True)
class Stopped:
    """A task that did not finish in its child process.

    ``kind`` is one of ``timeout``, ``memory``, ``crashed`` (the child ended without an answer)
    or ``failed`` (the task raised). ``message`` is a short reason without the file's name or
    content, fit for a log line at INFO and for the file's stored error.
    """

    kind: str
    message: str


class ParseProcessError(RuntimeError):
    """A child process could not be started: no task can run, so the caller's run fails."""


class ParseStopped(ParseProcessError):
    """The work was stopped: the caller's ``stop`` event (also with a ``SIGTERM`` from outside).

    No outcome exists for the tasks that were in progress; their children have ended. A caller
    that catches :class:`ParseProcessError` treats it as a system fault, never as the task's.
    """


def stopped_message(kind: str, limits: ParseLimits, detail: str = "") -> str:
    """The path-free reason for a stopped task of ``kind``."""
    if kind == TIMEOUT:
        return (
            f"parsing took longer than {limits.timeout_s:g} s and was stopped "
            "(parsers.file_timeout_s)"
        )
    if kind == MEMORY:
        if limits.memory_mb > 0:
            return (
                f"parsing needed more than {limits.memory_mb} MB of memory and was stopped "
                "(parsers.file_memory_limit_mb)"
            )
        return "parsing ran out of memory and was stopped"
    if kind == CRASHED:
        hint = (
            "; a file that needs more memory than parsers.file_memory_limit_mb can end it this way"
            if limits.memory_mb > 0
            else ""
        )
        return f"the parse process ended unexpectedly ({detail}){hint}"
    return f"the parser failed: {detail}"


def reraise_memory_error(exc: BaseException) -> None:
    """Raise ``MemoryError`` when ``exc`` is one or was caused by one.

    Parsers wrap what they catch in their own errors; a task calls this first, so the child
    reports a memory stop and is replaced instead of parsing on with a damaged heap.
    """
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        if isinstance(current, MemoryError):
            raise MemoryError("out of memory while parsing") from exc
        seen.add(id(current))
        current = current.__cause__ or current.__context__


# --- In the child --------------------------------------------------------------------------------


class _ChildChannel:
    """The child's end of the pipe: outcomes and log records, one message at a time.

    It is also what the child's ``QueueHandler`` writes to (``put_nowait``). A log record is sent
    as a plain tuple ``(name, levelno, message, created)``, never as a ``LogRecord``. At most
    ``_MAX_RECORDS_PER_TASK`` records go out per task; :meth:`end_task` reports how many were
    dropped. A record logged by a thread that is sending already (while ``conn.send`` pickles,
    for example) is dropped: sending it would wait for the lock that thread holds.
    """

    def __init__(self, conn: Connection) -> None:
        self._conn = conn
        self._lock = threading.Lock()
        self._local = threading.local()
        self._count_lock = threading.Lock()
        self._records = 0
        self._dropped = 0

    def send(self, message: tuple[str, Any]) -> None:
        self._local.sending = True
        try:
            with self._lock:
                self._conn.send(message)
        finally:
            self._local.sending = False

    def put_nowait(self, record: logging.LogRecord) -> None:
        if getattr(self._local, "sending", False):
            return
        with self._count_lock:
            if self._records >= _MAX_RECORDS_PER_TASK:
                self._dropped += 1
                return
            self._records += 1
        # QueueHandler.prepare() already merged the arguments and any traceback into the message.
        self.send(("log", (record.name, record.levelno, record.getMessage(), record.created)))

    def start_task(self) -> None:
        with self._count_lock:
            self._records = self._dropped = 0

    def end_task(self) -> None:
        """Send one summary record when records of this task were dropped."""
        with self._count_lock:
            dropped, self._dropped = self._dropped, 0
        if dropped:
            message = (
                f"{dropped} log record(s) of this parse were dropped "
                f"(at most {_MAX_RECORDS_PER_TASK} per file)"
            )
            self.send(("log", (logger.name, logging.WARNING, message, time.time())))


def apply_memory_limit(memory_mb: int) -> str:
    """Cap this process's memory at ``memory_mb`` (see the module docstring); return how."""
    if memory_mb <= 0:
        return CAP_OFF
    limit = memory_mb * 1024 * 1024
    if sys.platform == "win32":
        return CAP_JOB if _windows_job_limit(limit) else CAP_UNAVAILABLE
    if sys.platform == "darwin":
        return CAP_WATCHDOG
    import resource

    try:
        _soft, hard = resource.getrlimit(resource.RLIMIT_DATA)
        if hard != resource.RLIM_INFINITY:
            limit = min(limit, hard)
        resource.setrlimit(resource.RLIMIT_DATA, (limit, hard))
    except (ValueError, OSError):
        return CAP_UNAVAILABLE
    return CAP_RLIMIT


def _windows_job_limit(limit_bytes: int) -> bool:
    """Put this process in a Job object that caps its memory; False when that fails (Windows).

    Any failure, also of ``ctypes`` itself, means no cap: the parent then logs one warning and
    only the time limit applies.
    """
    try:
        return _assign_windows_job(limit_bytes)
    except Exception as exc:
        logger.debug("The Job object for the memory cap failed (%s)", type(exc).__name__)
        return False


def _assign_windows_job(limit_bytes: int) -> bool:
    """Put this process in a new Job object that caps its committed memory (Windows only).

    The job handle stays open for the life of the process, on purpose: with
    ``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`` the processes this one starts end with it. A job that
    could not be set up is closed again.
    """
    if sys.platform != "win32":
        return False
    import ctypes
    from ctypes import wintypes

    class _BasicLimits(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _IoCounters(ctypes.Structure):
        _fields_ = [
            (name, ctypes.c_uint64)
            for name in (
                "ReadOperationCount",
                "WriteOperationCount",
                "OtherOperationCount",
                "ReadTransferCount",
                "WriteTransferCount",
                "OtherTransferCount",
            )
        ]

    class _ExtendedLimits(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _BasicLimits),
            ("IoInfo", _IoCounters),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    job_object_limit_process_memory = 0x00000100
    job_object_limit_kill_on_job_close = 0x00002000
    job_object_extended_limit_information = 9

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    kernel32.SetInformationJobObject.restype = wintypes.BOOL
    kernel32.GetCurrentProcess.argtypes = []
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    job = kernel32.CreateJobObjectW(None, None)
    if not job:
        return False
    assigned = False
    try:
        info = _ExtendedLimits()
        info.BasicLimitInformation.LimitFlags = (
            job_object_limit_process_memory | job_object_limit_kill_on_job_close
        )
        info.ProcessMemoryLimit = limit_bytes
        if kernel32.SetInformationJobObject(
            job, job_object_extended_limit_information, ctypes.byref(info), ctypes.sizeof(info)
        ):
            assigned = bool(kernel32.AssignProcessToJobObject(job, kernel32.GetCurrentProcess()))
    finally:
        if not assigned:
            kernel32.CloseHandle(job)
    return assigned


def _peak_rss_bytes() -> int:
    """Peak resident size of this process in bytes (POSIX; ``ru_maxrss`` is bytes on macOS)."""
    if sys.platform == "win32":
        return 0
    import resource

    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return int(peak) if sys.platform == "darwin" else int(peak) * 1024


def _die_with_parent() -> None:
    """On Linux, have the kernel kill this child when its parent is gone (module docstring).

    Without it a child that holds the GIL in a long C call outlives its parent: the watchdog
    thread cannot run. Called first thing in the child; a parent that died before this call is
    caught by comparing the parent's process id.
    """
    if not sys.platform.startswith("linux"):
        return
    import ctypes

    try:
        libc = ctypes.CDLL(None, use_errno=True)
        arg = ctypes.c_ulong
        libc.prctl(ctypes.c_int(_PR_SET_PDEATHSIG), arg(signal.SIGKILL), arg(0), arg(0), arg(0))
    except (OSError, AttributeError):
        return  # no prctl: the watchdog thread still ends an orphaned child
    parent = multiprocessing.parent_process()
    if parent is not None and os.getppid() != parent.pid:
        os._exit(_EXIT_ORPHANED)


def _use_temp_dir(path: str) -> None:
    """Send this process's temporary files, and those of the programs it starts, to ``path``."""
    for name in ("TMPDIR", "TEMP", "TMP"):
        os.environ[name] = path
    tempfile.tempdir = path


def _start_watchdog(memory_limit_bytes: int) -> None:
    """End this child when its parent is gone or, with a limit, above the memory cap."""
    parent = multiprocessing.parent_process()

    def watch() -> None:
        while True:
            time.sleep(_WATCH_INTERVAL_S)
            if parent is not None and not parent.is_alive():
                os._exit(_EXIT_ORPHANED)
            if memory_limit_bytes and _peak_rss_bytes() > memory_limit_bytes:
                os._exit(_EXIT_OVER_MEMORY)

    threading.Thread(target=watch, name="parse-watchdog", daemon=True).start()


def _run_task(fn: Callable[[Any], Any], task: Any, watch_limit_bytes: int) -> tuple[str, Any]:
    """Run one task: ``("ok", result)``, ``(MEMORY, None)`` or ``(FAILED, exception type)``.

    With a watchdog limit (macOS), a task whose peak memory went over the cap is stopped for
    memory even when it returned: the watchdog would otherwise end the child while it waits for
    the next task, and that task would fail in its place.
    """
    try:
        result = fn(task)
    except MemoryError:
        return (MEMORY, None)
    except BaseException as exc:  # one task's failure must not end the child
        return (FAILED, type(exc).__name__)
    if watch_limit_bytes and _peak_rss_bytes() > watch_limit_bytes:
        return (MEMORY, None)
    return ("ok", result)


def _end_conversions_on_sigterm() -> None:
    """POSIX: on ``SIGTERM`` kill the conversions this child runs, then end by ``SIGTERM``.

    LibreOffice runs in a session of its own, so the signal that stops this child does not reach
    it, and once this child is gone nothing would end it (module docstring).
    """
    if sys.platform == "win32":
        return  # the job object ends the child's processes with it

    def on_term(signum: int, _frame: object) -> None:
        try:
            libreoffice.end_live_trees()
        finally:  # whatever failed above, this child still ends
            signal.signal(signum, signal.SIG_DFL)
            os.kill(os.getpid(), signum)

    signal.signal(signal.SIGTERM, on_term)


#: Other child processes (not parse children) that a ``SIGTERM`` to this process is passed on to
#: by :func:`children_end_first_on_sigterm`, by process id. Plain dict operations only, so the
#: signal handler can read it at any moment.
_FORWARD_TERM: dict[int, subprocess.Popen[bytes]] = {}


@contextlib.contextmanager
def sigterm_reaches(process: subprocess.Popen[bytes]) -> Iterator[None]:
    """While the block runs, :func:`children_end_first_on_sigterm` passes ``SIGTERM`` on to it.

    For a child that is not a parse child, such as the index rebuild the pipeline command
    starts: a ``SIGTERM`` to the command alone would otherwise leave it running.
    """
    _FORWARD_TERM[process.pid] = process
    try:
        yield
    finally:
        _FORWARD_TERM.pop(process.pid, None)


def _watch_parent(stop: threading.Event, interval_s: float, parent: int) -> None:
    """Send ``SIGTERM`` to this process once its parent is no longer ``parent`` (until ``stop``).

    A parent that ends hands its children to another process (``init``, ``launchd`` or a
    subreaper), so a parent process id other than ``parent`` means it is gone. The first check
    runs at once: a parent that was gone before the watch started is caught too.
    """
    while os.getppid() == parent:
        if stop.wait(interval_s):
            return
    if not stop.is_set():
        os.kill(os.getpid(), signal.SIGTERM)


def _has_ended(process: subprocess.Popen[bytes]) -> bool:
    """True once ``process`` (a child of this one) has ended; it is not reaped here.

    For a ``SIGTERM`` handler: the main thread may be inside ``process.wait()``, which holds the
    lock that ``Popen.wait(timeout)`` and ``Popen.poll()`` need, so they would only report it as
    running. Linux asks the kernel without reaping (``waitid`` with ``WNOWAIT``), so the id cannot
    pass to another process before the ``SIGKILL`` that may follow. Elsewhere ``kill(pid, 0)``
    sees an ended child that was not reaped as running: the grace runs out, and the ``SIGKILL``
    then reaches a child that has ended (no effect).
    """
    if process.returncode is not None:
        return True  # reaped: its id may be another process's now
    try:
        if sys.platform == "linux":
            flags = os.WEXITED | os.WNOHANG | os.WNOWAIT
            return os.waitid(os.P_PID, process.pid, flags) is not None
        os.kill(process.pid, 0)
    except (ChildProcessError, ProcessLookupError, PermissionError):
        return True  # reaped already, gone, or the id is another user's: never signal it
    except OSError:
        return False  # cannot tell: the grace runs out, then SIGKILL as for a running one
    return False


def _end_forwarded(others: tuple[subprocess.Popen[bytes], ...], deadline: float) -> None:
    """Wait until ``deadline`` for ``others`` to end after ``SIGTERM``, then ``SIGKILL`` the rest.

    ``Popen.kill`` sends nothing to a process it has already reaped.
    """
    running = [other for other in others if not _has_ended(other)]
    while running and time.monotonic() < deadline:
        time.sleep(_FORWARD_POLL_S)
        running = [other for other in running if not _has_ended(other)]
    for other in running:
        with contextlib.suppress(OSError):
            other.kill()


@contextlib.contextmanager
def children_end_first_on_sigterm(
    wait_s: float = _TERM_WAIT_S, *, parent: int | None = None
) -> Iterator[None]:
    """POSIX, main thread: on ``SIGTERM`` pass it to the children, wait, then end by it.

    The parse children end their conversions on ``SIGTERM``
    (:func:`_end_conversions_on_sigterm`); the processes registered with :func:`sigterm_reaches`
    get it too. This process waits up to ``wait_s`` for all of them before it ends: on Linux its
    end kills the parse children at once (``PR_SET_PDEATHSIG``), which would leave their
    conversions running. A registered process still running after ``wait_s`` gets ``SIGKILL``.
    With ``parent`` (a process id) this process also sends itself ``SIGTERM`` once its parent is
    not ``parent`` (checked at once, then every ``_WATCH_INTERVAL_S``): a project ingest job runs
    in a process group of its own, which a kill of the server's group does not reach, and the
    server's process id comes from the server, so a server that was gone before this block
    started is noticed too. The previous handler is back when the block ends. Elsewhere
    (Windows, another thread) it changes nothing.
    """
    if sys.platform == "win32" or threading.current_thread() is not threading.main_thread():
        yield
        return

    def on_term(signum: int, _frame: object) -> None:
        try:
            children = multiprocessing.active_children()
            for child in children:
                with contextlib.suppress(OSError, ValueError):
                    child.terminate()
            others = tuple(_FORWARD_TERM.values())
            for other in others:
                with contextlib.suppress(OSError):
                    other.terminate()
            deadline = time.monotonic() + wait_s
            for child in children:
                with contextlib.suppress(OSError, ValueError, AssertionError):
                    child.join(max(0.0, deadline - time.monotonic()))
            _end_forwarded(others, deadline)
        finally:  # whatever failed above, this process still ends
            signal.signal(signum, signal.SIG_DFL)
            os.kill(os.getpid(), signum)

    previous = signal.signal(signal.SIGTERM, on_term)
    stop = threading.Event()
    if parent is not None:
        threading.Thread(
            target=_watch_parent,
            args=(stop, _WATCH_INTERVAL_S, parent),
            name="polder-parent-watch",
            daemon=True,
        ).start()
    try:
        yield
    finally:
        stop.set()
        signal.signal(signal.SIGTERM, previous)


def _child_main(
    conn: Connection, fn: Callable[[Any], Any], limits: ParseLimits, temp_dir: str
) -> None:
    """The child's loop: receive a task, run ``fn``, send the outcome; ``None`` ends it."""
    _die_with_parent()
    # Ctrl+C reaches the whole process group; the parent decides what happens to its children.
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    if sys.platform == "win32":
        # So does run-all's CTRL_BREAK on Windows: without this the child would end at once
        # and its file would count as crashed while the parent stops the work.
        signal.signal(signal.SIGBREAK, signal.SIG_IGN)
    _end_conversions_on_sigterm()
    _use_temp_dir(temp_dir)
    channel = _ChildChannel(conn)

    from polder_agent_filesystem.logging_config import init_worker_logging

    init_worker_logging(channel, limits.log_level)
    cap = apply_memory_limit(limits.memory_mb)
    watch_limit = limits.memory_mb * 1024 * 1024 if cap == CAP_WATCHDOG else 0
    _start_watchdog(watch_limit)
    channel.send(("ready", cap))
    while True:
        try:
            task = conn.recv()
        except (EOFError, OSError):
            return
        if task is None:
            return
        channel.start_task()
        outcome = _run_task(fn, task, watch_limit)
        channel.end_task()
        try:
            channel.send(outcome)
        except MemoryError:
            outcome = (MEMORY, None)
            channel.send(outcome)
        except Exception as exc:  # the result could not be pickled
            channel.send((FAILED, f"its result could not be sent ({type(exc).__name__})"))
        if outcome[0] == MEMORY:
            return  # a fresh process for the next task, not one with an exhausted heap


# --- In the parent -------------------------------------------------------------------------------


class _Refused(Exception):
    """A child sent something other than the plain data this module expects."""


class _RestrictedUnpickler(pickle.Unpickler):
    """Unpickles a child's message; refuses every class except the allowed ones.

    Plain data (``str``, ``bytes``, numbers, ``bool``, ``None``, ``list``, ``tuple``, ``dict``,
    ``set``) needs no class lookup. Anything else goes through :meth:`find_class`, which returns
    only the classes the caller of :class:`ParseProcesses` allowed for its results, so a child
    cannot make this process import or call anything.
    """

    def __init__(self, data: bytes, allowed: dict[tuple[str, str], type]) -> None:
        super().__init__(io.BytesIO(data))
        self._allowed = allowed

    def find_class(self, module: str, name: str) -> Any:
        found = self._allowed.get((module, name))
        if found is None:
            raise _Refused("a class that is not allowed")
        return found


def _decode(data: bytes, allowed: dict[tuple[str, str], type]) -> tuple[str, Any]:
    """One message from a child: ``(kind, payload)``. Raises :class:`_Refused`."""
    try:
        message = _RestrictedUnpickler(data, allowed).load()
    except _Refused:
        raise
    except Exception as exc:  # malformed data: as untrusted as a refused class
        raise _Refused(type(exc).__name__) from None
    if not (isinstance(message, tuple) and len(message) == 2 and isinstance(message[0], str)):
        raise _Refused("not a message")
    return message


def _replay(payload: Any) -> None:
    """Rebuild a child's log record from its plain tuple and hand it to the logger of its name.

    The child already applied its level, so no level check here (``Logger.handle`` does none).
    The message is final: no arguments are merged into it again.
    """
    if not (isinstance(payload, tuple) and len(payload) == 4):
        raise _Refused("not a log record")
    name, levelno, message, created = payload
    if not (
        isinstance(name, str)
        and isinstance(levelno, int)
        and isinstance(message, str)
        and isinstance(created, float)
    ):
        raise _Refused("not a log record")
    record = logging.makeLogRecord(
        {
            "name": name,
            "levelno": levelno,
            "levelname": logging.getLevelName(levelno),
            "msg": message,
            "args": None,
            "created": created,
            "msecs": (created - int(created)) * 1000,
            "processName": "polder-parse",
        }
    )
    logging.getLogger(name).handle(record)


class _Child:
    """One child process, its private temporary directory, and the task it works on."""

    def __init__(self, process: SpawnProcess, conn: Connection, temp_dir: str) -> None:
        self.process = process
        self.conn = conn
        self.temp_dir = temp_dir
        self.started = time.monotonic()
        self.ready = False
        self.index: int | None = None
        self.deadline = 0.0

    @property
    def busy(self) -> bool:
        return self.index is not None


class ParseProcesses[T, R]:
    """Run ``fn`` on tasks in up to ``workers`` child processes; see the module docstring.

    ``fn`` and every task must pickle (``fn`` by reference: a module-level function, or a
    ``functools.partial`` of one). ``fn``'s results must be plain data or instances of the
    classes in ``result_types``; a result with any other class fails its task. Use it as a
    context manager, so its children end, and from one thread only (``PR_SET_PDEATHSIG``).
    ``stop`` may be set from any thread: the work then ends with :class:`ParseStopped`.
    """

    def __init__(
        self,
        fn: Callable[[T], R],
        limits: ParseLimits,
        workers: int = 1,
        result_types: Iterable[type] = (),
        *,
        stop: threading.Event | None = None,
    ) -> None:
        self._ctx = multiprocessing.get_context("spawn")
        self._fn = fn
        self._limits = limits
        self._children: list[_Child | None] = [None] * max(1, workers)
        self._allowed = {(t.__module__, t.__qualname__): t for t in result_types}
        self._warned_cap = False
        self._stop = stop

    def __enter__(self) -> ParseProcesses[T, R]:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    # --- public ---

    def run(self, task: T) -> R | Stopped:
        """Run one task and return its outcome."""
        for outcome in self.map([task]):
            return outcome
        raise AssertionError("map yields one outcome per task")  # pragma: no cover

    def map(self, tasks: Iterable[T]) -> Iterator[R | Stopped]:
        """Yield the outcome of every task, in task order: ``fn``'s result or :class:`Stopped`.

        At most twice as many tasks as children are ahead of the one yielded next, so a slow
        file does not make the finished ones pile up. Raises :class:`ParseProcessError` when a
        child cannot start, and :class:`ParseStopped` once the work is stopped.
        """
        pending = deque(enumerate(tasks))
        total = len(pending)
        done: dict[int, R | Stopped] = {}
        window = 2 * len(self._children)
        next_out = 0
        finished = False
        try:
            while next_out < total:
                while next_out in done:
                    yield done.pop(next_out)
                    next_out += 1
                if next_out >= total:
                    break
                if self._stop is not None and self._stop.is_set():
                    raise ParseStopped("the parse work was stopped")
                self._dispatch(pending, next_out + window)
                self._collect(done)
            finished = True
        finally:
            if not finished:  # the caller stopped early or something raised: end busy children
                busy = [
                    slot
                    for slot, child in enumerate(self._children)
                    if child is not None and child.busy
                ]
                # SIGTERM to all of them first, so they end their conversions at the same time.
                for slot in busy:
                    child = self._children[slot]
                    if child is not None and child.process.is_alive():
                        with contextlib.suppress(OSError):
                            child.process.terminate()
                for slot in busy:
                    self._end(slot, kill=True)

    def close(self) -> None:
        """End every child: idle ones are asked to stop, busy ones are killed."""
        for slot, child in enumerate(self._children):
            if child is None:
                continue
            if not child.busy:
                with contextlib.suppress(OSError):
                    child.conn.send(None)
                child.process.join(_EXIT_WAIT_S)
            self._end(slot, kill=True)

    # --- internals ---

    def _start(self) -> _Child:
        temp_dir = tempfile.mkdtemp(prefix="polder-parse-")
        try:
            parent_conn, child_conn = self._ctx.Pipe(duplex=True)
            try:
                process = self._ctx.Process(
                    target=_child_main,
                    args=(child_conn, self._fn, self._limits, temp_dir),
                    name="polder-parse",
                    daemon=True,
                )
                process.start()
            except BaseException:
                parent_conn.close()
                raise
            finally:
                child_conn.close()
        except BaseException:
            shutil.rmtree(temp_dir, ignore_errors=True)
            raise
        # On Windows Pipe() returns a PipeConnection, which has the same interface.
        conn: Any = parent_conn
        return _Child(process, conn, temp_dir)

    def _end(self, slot: int, *, kill: bool) -> None:
        """End the child in ``slot`` (killed when ``kill`` or when it does not end on its own)."""
        child = self._children[slot]
        if child is None:
            return
        self._children[slot] = None
        if kill and child.process.is_alive():
            # SIGTERM first: the child then ends its conversions (module docstring).
            child.process.terminate()
            child.process.join(_TERM_WAIT_S)
            if child.process.is_alive():
                child.process.kill()
        child.process.join(_EXIT_WAIT_S)
        if child.process.is_alive():
            child.process.kill()
            child.process.join(_EXIT_WAIT_S)
        child.conn.close()
        if child.process.exitcode is not None:
            child.process.close()
        shutil.rmtree(child.temp_dir, ignore_errors=True)

    def _dispatch(self, pending: deque[tuple[int, T]], below: int) -> None:
        """Give the next tasks (index below ``below``) to idle children, starting them as needed."""
        for slot, child in enumerate(self._children):
            if not pending or pending[0][0] >= below:
                return
            if child is not None and child.busy:
                continue
            if child is None or not child.process.is_alive():
                self._end(slot, kill=False)
                child = self._children[slot] = self._start()
            index, task = pending.popleft()
            child = self._hand_over(slot, child, task)
            child.index = index
            # Counted from "ready" for a child that is still starting (see _receive).
            child.deadline = time.monotonic() + self._limits.timeout_s

    def _hand_over(self, slot: int, child: _Child, task: T) -> _Child:
        """Send ``task`` to ``child``; one that ended since the check is replaced, once."""
        try:
            child.conn.send(task)
            return child
        except OSError:  # BrokenPipeError and the like: it ended while it was idle
            logger.debug("Parse process gone before its next task; starting a new one")
            self._end(slot, kill=True)
        child = self._children[slot] = self._start()
        try:
            child.conn.send(task)
        except OSError as exc:
            self._end(slot, kill=True)
            raise ParseProcessError("a new parse process did not accept its task") from exc
        return child

    def _collect(self, done: dict[int, R | Stopped]) -> None:
        """Wait for the next outcome or deadline, then settle every busy child."""
        busy = [c for c in self._children if c is not None and c.busy]
        if not busy:
            return
        now = time.monotonic()
        until = min(c.deadline if c.ready else c.started + _START_TIMEOUT_S for c in busy)
        handles: list[Any] = [c.conn for c in busy] + [c.process.sentinel for c in busy]
        timeout = max(0.0, until - now)
        if self._stop is not None:  # an Event cannot be waited on with the pipes: look often
            timeout = min(timeout, _STOP_POLL_S)
        wait(handles, timeout)
        for slot, child in enumerate(self._children):
            if child is None or not child.busy:
                continue
            ended = not child.process.is_alive()  # before reading: all it sent is in the pipe
            # An ended child sent a finite amount: read all of it. A live one may flood the pipe.
            self._receive(slot, child, done, None if ended else until)
            if not child.busy:
                continue
            if ended:
                self._ended(slot, child, done)
            elif not child.ready and time.monotonic() > child.started + _START_TIMEOUT_S:
                self._end(slot, kill=True)
                raise ParseProcessError(
                    f"the parse process did not start within {_START_TIMEOUT_S:g} s"
                )
            elif child.ready and time.monotonic() >= child.deadline:
                assert child.index is not None
                self._end(slot, kill=True)
                done[child.index] = Stopped(TIMEOUT, stopped_message(TIMEOUT, self._limits))

    def _receive(
        self, slot: int, child: _Child, done: dict[int, R | Stopped], until: float | None
    ) -> None:
        """Read what the child has sent so far.

        With ``until``, stop after ``_MAX_MESSAGES_PER_DRAIN`` messages or once ``until`` (the
        earliest deadline of a busy child) has passed, so that the caller checks the deadlines.
        """
        count = 0
        while True:
            if (
                until is not None
                and count
                and (count >= _MAX_MESSAGES_PER_DRAIN or time.monotonic() >= until)
            ):
                return
            try:
                if not child.conn.poll():
                    return
                data = child.conn.recv_bytes()
            except (EOFError, OSError):
                return  # it ended; the caller sees that through the process
            count += 1
            try:
                if self._handle(slot, child, done, data):
                    return
            except _Refused:
                self._refuse(slot, child, done)
                return

    def _handle(self, slot: int, child: _Child, done: dict[int, R | Stopped], data: bytes) -> bool:
        """Act on one message; True when the child was ended. Raises :class:`_Refused`."""
        kind, payload = _decode(data, self._allowed)
        if kind == "log":
            _replay(payload)
            return False
        if kind == "ready":
            if not isinstance(payload, str):
                raise _Refused("not a cap")
            child.ready = True
            child.deadline = time.monotonic() + self._limits.timeout_s
            self._note_cap(payload)
            return False
        if kind not in ("ok", MEMORY, FAILED):
            raise _Refused("an unknown message")
        index = child.index
        if index is None:
            return False  # nothing outstanding (cannot happen: one task at a time)
        child.index = None
        if kind == "ok":
            done[index] = payload
        elif kind == MEMORY:
            done[index] = Stopped(MEMORY, stopped_message(MEMORY, self._limits))
            self._end(slot, kill=True)  # it ends itself after a MemoryError; make sure of it
            return True
        else:
            detail = str(payload)[:200]
            done[index] = Stopped(FAILED, stopped_message(FAILED, self._limits, detail))
        return False

    def _refuse(self, slot: int, child: _Child, done: dict[int, R | Stopped]) -> None:
        """A child sent data this module does not accept: end it, its task fails."""
        logger.warning("A parse process sent data that is not accepted; it is stopped")
        index, child.index = child.index, None
        self._end(slot, kill=True)
        if index is not None:
            done[index] = Stopped(
                FAILED, stopped_message(FAILED, self._limits, "its result was refused")
            )

    def _ended(self, slot: int, child: _Child, done: dict[int, R | Stopped]) -> None:
        """The child ended while it worked on a task."""
        code = child.process.exitcode
        index = child.index
        assert index is not None
        self._end(slot, kill=False)
        if code == -signal.SIGTERM and self._stopping():
            # Not sent here (a kill here settles the task first): the process group is being
            # stopped (`polder stop`), and the child ended its conversions. Not the file's fault.
            raise ParseStopped("a parse process was stopped from outside")
        if not child.ready:
            raise ParseProcessError(f"the parse process could not start (exit code {code})")
        if code == _EXIT_OVER_MEMORY:
            done[index] = Stopped(MEMORY, stopped_message(MEMORY, self._limits))
        else:
            done[index] = Stopped(
                CRASHED, stopped_message(CRASHED, self._limits, f"exit code {code}")
            )

    def _stopping(self) -> bool:
        """True when the caller's ``stop`` is set, or gets set within ``_SIGNAL_WAIT_S``.

        A ``SIGTERM`` to the server's process group reaches the parse child and the server at
        the same time; the server sets ``stop`` when its own handler runs, which may be just
        after this thread saw the child end. Without a ``stop`` event, or when it stays unset
        (the child alone was ended), the task counts as crashed, as any other ended child.
        """
        return self._stop is not None and self._stop.wait(_SIGNAL_WAIT_S)

    def _note_cap(self, cap: str) -> None:
        if cap == CAP_UNAVAILABLE and not self._warned_cap:
            self._warned_cap = True
            logger.warning(
                "parsers.file_memory_limit_mb could not be applied on this system; "
                "only the time limit applies to a parse"
            )
        else:
            logger.debug("Parse process started (memory cap: %s)", cap[:40])
