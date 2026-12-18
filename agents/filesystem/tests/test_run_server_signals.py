"""The server's stop signal handler survives a second stop signal (#454).

``polder stop`` brings the server two SIGTERMs: run-all signals the process group, and
``uv run`` forwards the same signal to its child. Python may run the handler for the second one
on the main thread while the first is still inside ``on_signal``; a ``threading.Event.set()``
there then waited forever on the lock the first call held, and the server was killed after
run-all's grace period. Offline: no server is started, no socket is opened.
"""

from __future__ import annotations

import os
import signal
import sys
import threading
import time

import pytest
import uvicorn

from polder_agent_filesystem.cli import run_server


def _server(on_signal):  # type: ignore[no-untyped-def]
    return run_server.stopping_server(uvicorn.Config(app=lambda *_: None), on_signal)


def test_a_stop_signal_inside_on_signal_does_not_call_it_again() -> None:
    # As threading.Event.set() does: a plain lock held for the whole call.
    lock = threading.Lock()
    calls: list[int] = []

    def on_signal() -> None:
        assert lock.acquire(timeout=2), "on_signal ran again inside itself"
        try:
            calls.append(1)
            if len(calls) == 1:
                server.handle_exit(signal.SIGTERM, None)  # the forwarded copy, nested
        finally:
            lock.release()

    server = _server(on_signal)
    server.handle_exit(signal.SIGTERM, None)
    assert calls == [1]
    assert server.should_exit
    assert server._captured_signals == [signal.SIGTERM, signal.SIGTERM]


def test_every_later_signal_still_reaches_uvicorn() -> None:
    calls: list[int] = []
    server = _server(lambda: calls.append(1))
    server.handle_exit(signal.SIGTERM, None)
    server.handle_exit(signal.SIGINT, None)
    assert calls == [1]
    assert server.should_exit
    assert server.force_exit  # a second Ctrl+C still forces the exit


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals to the own process")
def test_two_real_sigterms_do_not_deadlock() -> None:
    lock = threading.Lock()  # as threading.Event.set() holds one
    calls: list[int] = []

    def on_signal() -> None:
        assert lock.acquire(timeout=2), "on_signal ran again inside itself"
        try:
            calls.append(1)
            if len(calls) == 1:
                # The second SIGTERM arrives while the first handler still holds the lock:
                # Python runs its handler at the next bytecode, on this thread.
                os.kill(os.getpid(), signal.SIGTERM)
                time.sleep(0.05)
        finally:
            lock.release()

    server = _server(on_signal)
    previous = signal.signal(signal.SIGTERM, server.handle_exit)
    try:
        os.kill(os.getpid(), signal.SIGTERM)
        deadline = time.monotonic() + 5
        while len(server._captured_signals) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
    finally:
        signal.signal(signal.SIGTERM, previous)
    assert calls == [1]
    assert server._captured_signals == [signal.SIGTERM, signal.SIGTERM]
