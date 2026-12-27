"""SIGTERM to a command ends the child it runs (#459); the file-share agent has more cases."""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from polder_sdk.sigterm import _FORWARD_TERM, run_child, sigterm_after_spawn


def test_run_child_returns_the_exit_code_and_uses_the_folder(tmp_path):
    before = signal.getsignal(signal.SIGTERM)
    code = "import pathlib, sys; pathlib.Path('here').touch(); sys.exit(3)"
    assert run_child([sys.executable, "-c", code], cwd=tmp_path) == 3
    assert (tmp_path / "here").exists()
    assert signal.getsignal(signal.SIGTERM) is before
    assert _FORWARD_TERM == {}


CHILD = """
import os, pathlib, signal, sys, time
if sys.argv[2] == "stubborn":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
target = pathlib.Path(sys.argv[1])
target.with_suffix(".tmp").write_text(str(os.getpid()), encoding="utf-8")
target.with_suffix(".tmp").replace(target)
time.sleep(60)
"""
COMMAND = "import sys\nfrom polder_sdk.sigterm import run_child\nrun_child(sys.argv[1:])\n"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
@pytest.mark.parametrize("child", ["polite", "stubborn"])
def test_a_sigterm_to_the_command_alone_ends_its_child(tmp_path: Path, child: str):
    pid_file = tmp_path / "child.pid"
    command = subprocess.Popen(
        [sys.executable, "-c", COMMAND, sys.executable, "-c", CHILD, str(pid_file), child]
    )
    pid = 0
    try:
        deadline = time.monotonic() + 30
        while not pid_file.exists():
            assert time.monotonic() < deadline, "the child did not start"
            time.sleep(0.02)
        pid = int(pid_file.read_text(encoding="utf-8"))
        command.terminate()  # this process only, not its group
        assert command.wait(30) == -signal.SIGTERM
        while _runs(pid):
            assert time.monotonic() < deadline, "the child outlived the command"
            time.sleep(0.02)
    finally:
        command.kill()
        command.wait()
        if pid:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)


#: ``Popen`` that writes down the id of the child and gets a SIGTERM before it returns.
SIGNALLED_POPEN = """
import os, pathlib, signal, subprocess, sys

class Popen(subprocess.Popen):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        pathlib.Path(sys.argv[1]).write_text(str(self.pid), encoding="utf-8")
        os.kill(os.getpid(), signal.SIGTERM)

subprocess.Popen = Popen
SLEEP = [sys.executable, "-c", "import time; time.sleep(60)"]
"""
SPAWNS = {
    "run_child": "from polder_sdk.sigterm import run_child\nrun_child(SLEEP)\n",
    # As a parse process of the file-share agent does (polder_agent_filesystem.isolation).
    "run_tree": """
from polder_sdk import libreoffice

def on_term(signum, _frame):
    libreoffice.end_live_trees()
    signal.signal(signum, signal.SIG_DFL)
    os.kill(os.getpid(), signum)

signal.signal(signal.SIGTERM, on_term)
libreoffice.run_tree(SLEEP, cwd=None, env={}, timeout_s=60)
""",
}
SPAWNS["read_version"] = SPAWNS["run_tree"].replace(
    "libreoffice.run_tree(SLEEP, cwd=None, env={}, timeout_s=60)",
    "libreoffice.confine = lambda argv: SLEEP\nlibreoffice.read_version(pathlib.Path('soffice'))",
)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
@pytest.mark.parametrize("spawn", sorted(SPAWNS))
def test_a_sigterm_while_the_child_is_started_ends_the_child_too(tmp_path: Path, spawn: str):
    pid_file = tmp_path / "child.pid"
    command = [sys.executable, "-c", SIGNALLED_POPEN + SPAWNS[spawn], str(pid_file)]
    done = subprocess.run(command, timeout=30)
    pid = int(pid_file.read_text(encoding="utf-8"))
    try:
        assert done.returncode == -signal.SIGTERM
        deadline = time.monotonic() + 10
        while _runs(pid):
            assert time.monotonic() < deadline, "the child outlived the command"
            time.sleep(0.02)
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_a_held_back_sigterm_reaches_the_handler_that_was_there():
    seen: list[str] = []
    before = signal.signal(signal.SIGTERM, lambda *_: seen.append("handled"))
    try:
        with sigterm_after_spawn():
            os.kill(os.getpid(), signal.SIGTERM)
            seen.append("registered")
        assert seen == ["registered", "handled"]
    finally:
        signal.signal(signal.SIGTERM, before)


def _runs(pid: int) -> bool:
    """False for a process that is gone or, on Linux, waits to be reaped by its new parent."""
    try:
        os.kill(pid, 0)
        stat = Path(f"/proc/{pid}/stat")
        return not (stat.exists() and stat.read_text(encoding="utf-8").rsplit(") ", 1)[1][0] == "Z")
    except OSError:
        return False
