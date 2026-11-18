"""`polder start` against a real run-all process, started the way the launcher starts it (#55).

The other start tests fake Popen. These start a stub run-all through the interpreter the
launcher really uses. On Windows that is the virtual environment's ``python.exe``: a redirector
that runs the base interpreter as a child with a pid of its own, so the process the launcher
started is not the process that writes the run file. Only a real process shows that.

The stub answers ``--preflight`` like run-all, writes a run file once "started", and exits 7
when the test drops its stop file (on its own after 60 s at the latest), or at once with the
code in ``STUB_EXIT``. Nothing is left running: the teardown stops or kills what was started.

    uv run pytest packages/launcher/tests/test_start_spawn.py -q
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from polder_launcher import cli
from polder_launcher.cli import Context
from polder_launcher.layout import Installation
from polder_sdk.runfile import pid_alive

STUB_RUN_ALL = '''\
"""A stand-in for tools/run-all.py: preflight, a run file, and a stop on request."""

import argparse
import dataclasses
import json
import os
import sys
import time
from pathlib import Path

from polder_sdk.runfile import RunInfo, run_file, write_run_file

parser = argparse.ArgumentParser()
parser.add_argument("--preflight", action="store_true")
parser.add_argument("--launch-id", default="")
args, _rest = parser.parse_known_args()
if args.preflight:
    print(json.dumps({"profile": "", "gateway_url": "", "services": [], "launch_id": True}))
    sys.exit(0)
if os.environ.get("STUB_EXIT"):
    sys.exit(int(os.environ["STUB_EXIT"]))
extra = {}
if "launch_id" in {f.name for f in dataclasses.fields(RunInfo)}:
    extra["launch_id"] = args.launch_id
write_run_file(run_file(), RunInfo(pid=os.getpid(), port=1, token="t", **extra))
stop = Path(os.environ["STUB_STOP"])
deadline = time.monotonic() + 60
while not stop.exists() and time.monotonic() < deadline:
    time.sleep(0.1)
sys.exit(7)
'''


class Stub:
    """A temporary installation whose run-all is the stub, and what the launcher started."""

    def __init__(self, tmp_path: Path) -> None:
        root = tmp_path / "polder"
        (root / "tools").mkdir(parents=True)
        (root / "tools" / "run-all.py").write_text(STUB_RUN_ALL, encoding="utf-8")
        self.stop_file = tmp_path / "stop"
        env = {k: v for k, v in os.environ.items() if k != "STUB_EXIT"}
        env.update({"POLDER_DATA_DIR": str(tmp_path / "data"), "STUB_STOP": str(self.stop_file)})
        self.installation = Installation(root=root, env=env)
        self.procs: list[subprocess.Popen[bytes]] = []
        self.lines: list[str] = []

    def popen(self, cmd: list[str], **kwargs: Any) -> subprocess.Popen[bytes]:
        """The real Popen; only keeps the process, for the test and the teardown."""
        proc = subprocess.Popen(cmd, **kwargs)
        self.procs.append(proc)
        return proc

    def context(self) -> Context:
        def no_browser(url: str) -> bool:
            raise AssertionError(f"the browser was opened at {url}")

        return Context(
            load=lambda: self.installation,
            popen=self.popen,
            open_browser=no_browser,
            out=self.lines.append,
        )

    @property
    def text(self) -> str:
        return "\n".join(self.lines)

    def cleanup(self) -> None:
        """Stop the stub; kill it, and the run file's process, when it does not stop.

        The run file's pid is only touched when a stub did not stop in time: after a normal exit
        that pid is dead, and Windows may already have handed it to an unrelated process.
        """
        self.stop_file.touch()
        stuck = False
        for proc in self.procs:
            try:
                proc.wait(30)
            except subprocess.TimeoutExpired:
                stuck = True
                proc.kill()
                proc.wait(10)
        if not stuck:
            return
        try:
            pid = int(json.loads(self.installation.run_file.read_text(encoding="utf-8"))["pid"])
        except (OSError, ValueError, KeyError, TypeError):
            return
        if pid != os.getpid() and pid_alive(pid):
            os.kill(pid, signal.SIGTERM)  # TerminateProcess on Windows


@pytest.fixture
def stub(tmp_path: Path) -> Iterator[Stub]:
    started = Stub(tmp_path)
    try:
        yield started
    finally:
        started.cleanup()


def test_start_sees_a_real_run_all_ready_through_the_venv_interpreter(stub: Stub) -> None:
    code = cli.main(["start", "--no-browser", "--timeout", "20"], stub.context())

    assert code == cli.EXIT_OK, stub.text
    assert "Polder runs (no gateway on this machine)." in stub.lines
    assert len(stub.procs) == 1
    stub.stop_file.touch()
    assert stub.procs[0].wait(30) == 7


def test_a_real_run_all_exit_code_reaches_the_launcher(stub: Stub) -> None:
    stub.installation.env["STUB_EXIT"] = "3"

    code = cli.main(["start", "--no-browser", "--timeout", "20"], stub.context())

    assert code == cli.EXIT_NOT_RUNNING, stub.text
    assert "Polder stopped while starting (exit code 3)" in stub.text
