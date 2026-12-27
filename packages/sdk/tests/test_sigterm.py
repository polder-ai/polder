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

from polder_sdk.sigterm import _FORWARD_TERM, run_child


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


def _runs(pid: int) -> bool:
    """False for a process that is gone or, on Linux, waits to be reaped by its new parent."""
    try:
        os.kill(pid, 0)
        stat = Path(f"/proc/{pid}/stat")
        return not (stat.exists() and stat.read_text(encoding="utf-8").rsplit(") ", 1)[1][0] == "Z")
    except OSError:
        return False
