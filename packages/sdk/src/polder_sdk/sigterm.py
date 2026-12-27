"""Pass ``SIGTERM`` on to the child processes a command runs, then end by it (macOS, Linux).

``polder stop`` and other supervisors may signal a pipeline command alone, not its process group.
Its children (the index rebuild, the parse processes of the file-share agent) would then keep
running. A command wraps its work in :func:`children_end_first_on_sigterm` and starts a child
through :func:`run_child`, or registers it with :func:`sigterm_reaches`; :func:`sigterm_after_spawn`
covers the time between the start and the registration. On Windows nothing here changes how a
process ends: the job object of the supervisor ends the children there.
"""

from __future__ import annotations

import contextlib
import multiprocessing
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Iterator, Sequence
from pathlib import Path

# Internal timings, not configuration: they only bound how long a process waits for its own
# children.
#: Seconds the children get after ``SIGTERM`` before they get ``SIGKILL``. Below
#: ``polder_sdk.libreoffice.TERM_GRACE_S``, the grace a server gives an ingest job.
TERM_WAIT_S = 1.0
#: Seconds between two looks at a forwarded child (:func:`sigterm_reaches`) while it ends.
_FORWARD_POLL_S = 0.02
#: Seconds between two checks of whether the parent is still there.
_PARENT_POLL_S = 0.1

#: Child processes from ``subprocess`` that a ``SIGTERM`` to this process is passed on to
#: by :func:`children_end_first_on_sigterm`, by process id. Plain dict operations only, so the
#: signal handler can read it at any moment.
_FORWARD_TERM: dict[int, subprocess.Popen[bytes]] = {}


@contextlib.contextmanager
def sigterm_after_spawn() -> Iterator[None]:
    """Hold a ``SIGTERM`` back while the block starts a child and registers it.

    The handlers of this process (:func:`children_end_first_on_sigterm`, the parse processes of
    the file-share agent) end the children that are registered. ``Popen`` takes milliseconds, and
    a signal in that time would find a child that runs but is not registered yet, which then
    outlives this process. So the block only records the signal, and it is sent again as soon as
    the previous handler is back.

    Not a signal mask: the child would inherit it and never get its own ``SIGTERM``. Only a Python
    handler is replaced (a child does not inherit one), so without a handler, outside the main
    thread and on Windows this changes nothing. The handler may raise when the block ends: a
    caller that has more to clean up than the registration covers that.
    """
    if sys.platform == "win32" or threading.current_thread() is not threading.main_thread():
        yield
        return
    previous = signal.getsignal(signal.SIGTERM)
    if not callable(previous):  # SIG_DFL, SIG_IGN, or a handler that is not Python's
        yield
        return
    received: list[int] = []
    signal.signal(signal.SIGTERM, lambda signum, _frame: received.append(signum))
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)
        if received:
            signal.raise_signal(signal.SIGTERM)


@contextlib.contextmanager
def sigterm_reaches(process: subprocess.Popen[bytes]) -> Iterator[None]:
    """While the block runs, :func:`children_end_first_on_sigterm` passes ``SIGTERM`` on to it.

    For a child from ``subprocess``, such as the index rebuild a pipeline command starts: a
    ``SIGTERM`` to the command alone would otherwise leave it running.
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
    wait_s: float = TERM_WAIT_S, *, parent: int | None = None
) -> Iterator[None]:
    """POSIX, main thread: on ``SIGTERM`` pass it to the children, wait, then end by it.

    The children are those of ``multiprocessing`` (the file-share agent's parse processes, which
    end their conversions on ``SIGTERM``) and those registered with :func:`sigterm_reaches`. This
    process waits up to ``wait_s`` for all of them before it ends: on Linux its end kills the
    parse processes at once (``PR_SET_PDEATHSIG``), before they ended their conversions.
    A registered process still running after ``wait_s`` gets ``SIGKILL``.
    With ``parent`` (a process id) this process also sends itself ``SIGTERM`` once its parent is
    not ``parent`` (checked at once, then every ``_PARENT_POLL_S``): a project ingest job runs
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
            args=(stop, _PARENT_POLL_S, parent),
            name="polder-parent-watch",
            daemon=True,
        ).start()
    try:
        yield
    finally:
        stop.set()
        signal.signal(signal.SIGTERM, previous)


def run_child(argv: Sequence[str], *, cwd: str | Path | None = None) -> int:
    """Run ``argv`` (no shell) to its end and return its exit code, like ``subprocess.run``.

    A ``SIGTERM`` to this process while the child runs ends the child first: it gets
    ``SIGTERM``, and ``SIGKILL`` when it still runs after :data:`TERM_WAIT_S`. An error or Ctrl+C
    does not leave the child running either.
    """
    with children_end_first_on_sigterm():
        with sigterm_after_spawn():
            process = subprocess.Popen(list(argv), cwd=cwd)
            _FORWARD_TERM[process.pid] = process
        with process, sigterm_reaches(process):
            try:
                return process.wait()
            except BaseException:
                process.kill()
                raise
