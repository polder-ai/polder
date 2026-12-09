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
  it. Best effort: an allocation burst can overshoot by what it allocates within one interval, and
  a C call that holds the GIL delays the check until it returns. The time limit is the backstop.
- **Windows**: the child puts itself in a Job object with ``JOB_OBJECT_LIMIT_PROCESS_MEMORY``
  (committed memory); an allocation above it fails as on Linux. The job also ends the child's own
  child processes (LibreOffice, Tesseract) when the child ends. When the job cannot be set up, the
  run logs one warning and only the time limit applies.

On Linux and macOS a stopped child's own child processes are not ended with it: LibreOffice and
Tesseract run with their own time limits (120 s and ``parsers.ocr.timeout_s``).

The child sends its log records to the parent over the same pipe as its results, so they reach the
agent's log file in order (``logging_config.init_worker_logging``). A child whose parent is gone
ends itself. Reasons in :class:`Stopped` never name the file: the caller logs them at INFO and up
and stores them as the file's error.
"""

from __future__ import annotations

import contextlib
import logging
import multiprocessing
import os
import signal
import sys
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from multiprocessing.connection import Connection, wait
from multiprocessing.context import SpawnProcess
from typing import Any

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
#: Seconds a new child may take to start (import the parsers, apply the cap) before the run fails.
_START_TIMEOUT_S = 120.0
#: Seconds close() waits for an idle child to end after it was asked to.
_EXIT_WAIT_S = 5.0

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


class _PipeQueue:
    """What a ``QueueHandler`` writes to: every record goes to the parent over the pipe."""

    def __init__(self, send: Callable[[tuple[str, Any]], None]) -> None:
        self._send = send

    def put_nowait(self, record: logging.LogRecord) -> None:
        self._send(("log", record))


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
    """Put this process in a new Job object that caps its committed memory (Windows only).

    The job handle stays open for the life of the process, on purpose: with
    ``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`` the processes this one starts end with it.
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

    job = kernel32.CreateJobObjectW(None, None)
    if not job:
        return False
    info = _ExtendedLimits()
    info.BasicLimitInformation.LimitFlags = (
        job_object_limit_process_memory | job_object_limit_kill_on_job_close
    )
    info.ProcessMemoryLimit = limit_bytes
    if not kernel32.SetInformationJobObject(
        job, job_object_extended_limit_information, ctypes.byref(info), ctypes.sizeof(info)
    ):
        return False
    return bool(kernel32.AssignProcessToJobObject(job, kernel32.GetCurrentProcess()))


def _peak_rss_bytes() -> int:
    """Peak resident size of this process in bytes (POSIX; ``ru_maxrss`` is bytes on macOS)."""
    import resource

    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return int(peak) if sys.platform == "darwin" else int(peak) * 1024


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


def _child_main(conn: Connection, fn: Callable[[Any], Any], limits: ParseLimits) -> None:
    """The child's loop: receive a task, run ``fn``, send the outcome; ``None`` ends it."""
    # Ctrl+C reaches the whole process group; the parent decides what happens to its children.
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    lock = threading.Lock()

    def send(message: tuple[str, Any]) -> None:
        with lock:
            conn.send(message)

    from polder_agent_filesystem.logging_config import init_worker_logging

    init_worker_logging(_PipeQueue(send), limits.log_level)
    cap = apply_memory_limit(limits.memory_mb)
    _start_watchdog(limits.memory_mb * 1024 * 1024 if cap == CAP_WATCHDOG else 0)
    send(("ready", cap))
    while True:
        try:
            task = conn.recv()
        except (EOFError, OSError):
            return
        if task is None:
            return
        try:
            outcome: tuple[str, Any] = ("ok", fn(task))
        except MemoryError:
            outcome = (MEMORY, None)
        except BaseException as exc:  # one task's failure must not end the child
            outcome = (FAILED, type(exc).__name__)
        try:
            send(outcome)
        except MemoryError:
            outcome = (MEMORY, None)
            send(outcome)
        except Exception as exc:  # the result could not be pickled
            send((FAILED, f"its result could not be sent ({type(exc).__name__})"))
        if outcome[0] == MEMORY:
            return  # a fresh process for the next task, not one with an exhausted heap


# --- In the parent -------------------------------------------------------------------------------


def _replay(record: logging.LogRecord) -> None:
    """Hand a child's log record to the logger of the same name in this process.

    The child already applied its level, so no level check here (``Logger.handle`` does none).
    """
    logging.getLogger(record.name).handle(record)


class _Child:
    """One child process and the task it works on."""

    def __init__(self, process: SpawnProcess, conn: Connection) -> None:
        self.process = process
        self.conn = conn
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
    ``functools.partial`` of one). Use it as a context manager, so its children end.
    """

    def __init__(self, fn: Callable[[T], R], limits: ParseLimits, workers: int = 1) -> None:
        self._ctx = multiprocessing.get_context("spawn")
        self._fn = fn
        self._limits = limits
        self._children: list[_Child | None] = [None] * max(1, workers)
        self._warned_cap = False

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
        child cannot start.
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
                self._dispatch(pending, next_out + window)
                self._collect(done)
            finished = True
        finally:
            if not finished:  # the caller stopped early or something raised: end busy children
                for slot, child in enumerate(self._children):
                    if child is not None and child.busy:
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
        parent_conn, child_conn = self._ctx.Pipe(duplex=True)
        process = self._ctx.Process(
            target=_child_main,
            args=(child_conn, self._fn, self._limits),
            name="polder-parse",
            daemon=True,
        )
        process.start()
        child_conn.close()
        return _Child(process, parent_conn)

    def _end(self, slot: int, *, kill: bool) -> None:
        child = self._children[slot]
        if child is None:
            return
        self._children[slot] = None
        if kill and child.process.is_alive():
            child.process.kill()
        child.process.join(_EXIT_WAIT_S)
        child.conn.close()
        if child.process.exitcode is not None:
            child.process.close()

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
            child.conn.send(task)
            child.index = index
            # Counted from "ready" for a child that is still starting (see _receive).
            child.deadline = time.monotonic() + self._limits.timeout_s

    def _collect(self, done: dict[int, R | Stopped]) -> None:
        """Wait for the next outcome or deadline, then settle every busy child."""
        busy = [c for c in self._children if c is not None and c.busy]
        if not busy:
            return
        now = time.monotonic()
        until = min(c.deadline if c.ready else c.started + _START_TIMEOUT_S for c in busy)
        handles: list[Any] = [c.conn for c in busy] + [c.process.sentinel for c in busy]
        wait(handles, max(0.0, until - now))
        for slot, child in enumerate(self._children):
            if child is None or not child.busy:
                continue
            ended = not child.process.is_alive()  # before reading: all it sent is in the pipe
            self._receive(slot, child, done)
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

    def _receive(self, slot: int, child: _Child, done: dict[int, R | Stopped]) -> None:
        """Read everything the child has sent so far."""
        while True:
            try:
                if not child.conn.poll():
                    return
                kind, payload = child.conn.recv()
            except (EOFError, OSError):
                return  # it ended; the caller sees that through the process
            if kind == "log":
                _replay(payload)
                continue
            if kind == "ready":
                child.ready = True
                child.deadline = time.monotonic() + self._limits.timeout_s
                self._note_cap(payload)
                continue
            index = child.index
            if index is None:
                continue  # nothing outstanding (cannot happen: one task at a time)
            child.index = None
            if kind == "ok":
                done[index] = payload
            elif kind == MEMORY:
                done[index] = Stopped(MEMORY, stopped_message(MEMORY, self._limits))
                self._end(slot, kill=False)  # it ends itself after a MemoryError
                return
            else:
                done[index] = Stopped(FAILED, stopped_message(FAILED, self._limits, str(payload)))

    def _ended(self, slot: int, child: _Child, done: dict[int, R | Stopped]) -> None:
        """The child ended while it worked on a task."""
        code = child.process.exitcode
        index = child.index
        assert index is not None
        self._end(slot, kill=False)
        if not child.ready:
            raise ParseProcessError(f"the parse process could not start (exit code {code})")
        if code == _EXIT_OVER_MEMORY:
            done[index] = Stopped(MEMORY, stopped_message(MEMORY, self._limits))
        else:
            done[index] = Stopped(
                CRASHED, stopped_message(CRASHED, self._limits, f"exit code {code}")
            )

    def _note_cap(self, cap: str) -> None:
        if cap == CAP_UNAVAILABLE and not self._warned_cap:
            self._warned_cap = True
            logger.warning(
                "parsers.file_memory_limit_mb could not be applied on this system; "
                "only the time limit applies to a parse"
            )
        else:
            logger.debug("Parse process started (memory cap: %s)", cap)
