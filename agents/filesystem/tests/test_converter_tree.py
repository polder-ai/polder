"""LibreOffice in its own session ends with the job or parse process that started it (#252).

``polder_sdk.libreoffice.run_tree`` starts every conversion in a session of its own, which a
signal to the parse process's group does not reach. These tests run a fake soffice (a shell that
starts a child, as soffice starts soffice.bin) and check that both its processes are gone once
the parse process is stopped at its time limit, or once an incognito job is cancelled, and that
a process of someone else's is left alone. Linux and macOS only: Windows ends the tree with
``taskkill /T`` and the parse processes' job object.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from polder_agent_filesystem.processor.isolation import TIMEOUT, ParseLimits, ParseProcesses
from polder_agent_filesystem.projects import jobs as jobs_mod
from polder_agent_filesystem.projects.jobs import ProjectJobQueue

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups")

SID = "2d8b5c7a-3e4f-4a61-8cbd-2e3f4a5b6c7d"
TESTS_DIR = Path(__file__).resolve().parent


def _alive(pid: int) -> bool:
    """True while ``pid`` runs (a zombie that waits to be reaped counts as ended)."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    stat = Path(f"/proc/{pid}/stat")
    if stat.exists():
        try:
            state = stat.read_text(encoding="utf-8").rsplit(")", 1)[1].split()[0]
        except (OSError, IndexError):
            return False
        return state != "Z"
    return True


def _pids(directory: Path, timeout: float = 30.0) -> tuple[int, int]:
    """The fake soffice's leader and child process ids, once it wrote both."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            leader = int((directory / "leader.pid").read_text(encoding="utf-8"))
            child = int((directory / "child.pid").read_text(encoding="utf-8"))
            return leader, child
        except (OSError, ValueError):
            if time.monotonic() > deadline:
                pytest.fail("the fake soffice did not start")
            time.sleep(0.05)


def _ended(*pids: int, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while any(_alive(pid) for pid in pids):
        if time.monotonic() > deadline:
            return False
        time.sleep(0.05)
    return True


def _kill(*pids: int) -> None:
    for pid in pids:
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, 9)


@pytest.fixture
def bystander():
    """A process of someone else's, in a session of its own: nothing here may end it."""
    proc = subprocess.Popen(["sleep", "300"], start_new_session=True)
    yield proc
    proc.kill()
    proc.wait()


def test_a_parse_process_stopped_at_its_limit_ends_its_conversion(parse_fakes, tmp_path, bystander):
    work = tmp_path / "work"
    work.mkdir()
    with ParseProcesses(parse_fakes.convert_in_own_session, ParseLimits(timeout_s=2.0)) as pool:
        outcome = pool.run(str(work))
    leader, child = _pids(work, timeout=0)
    try:
        assert getattr(outcome, "kind", None) == TIMEOUT
        assert _ended(leader, child), "the conversion outlived the parse process"
        assert bystander.poll() is None
    finally:
        _kill(leader, child)


def _fake_ingest(tmp_path: Path, work: Path) -> Path:
    """A script that stands in for the ingest command: parse processes, the same SIGTERM rule."""
    ingest = tmp_path / "fake_ingest.py"
    ingest.write_text(
        textwrap.dedent(
            f"""
            import sys
            sys.path.insert(0, {str(TESTS_DIR)!r})
            import fs_parse_fakes
            from polder_agent_filesystem.processor.isolation import (
                ParseLimits, ParseProcesses, children_end_first_on_sigterm,
            )

            if __name__ == "__main__":
                with children_end_first_on_sigterm():
                    limits = ParseLimits(timeout_s=600)
                    with ParseProcesses(fs_parse_fakes.convert_in_own_session, limits) as pool:
                        pool.run({str(work)!r})
            """
        ),
        encoding="utf-8",
    )
    return ingest


@pytest.mark.asyncio
async def test_a_cancelled_incognito_job_ends_libreoffice_in_its_own_session(
    tmp_path, monkeypatch, bystander
):
    """The incognito queue's cancel (DELETE /ephemeral/{sid}) reaches the conversion."""
    work = tmp_path / "work"
    work.mkdir()
    ingest = _fake_ingest(tmp_path, work)
    monkeypatch.setattr(
        jobs_mod, "ingest_command", lambda project_id, config_path=None: [sys.executable, ingest]
    )
    queue = ProjectJobQueue(1, kill_tree=True)
    queue.start()
    leader = child = 0
    try:
        queue.request(SID)
        leader, child = await asyncio.to_thread(_pids, work)
        await asyncio.wait_for(queue.cancel(SID), 30)
        assert not queue.is_running(SID)
        assert await asyncio.to_thread(_ended, leader, child), "LibreOffice outlived the session"
        assert bystander.poll() is None
    finally:
        await queue.stop()
        _kill(*(pid for pid in (leader, child) if pid))


def test_a_sigterm_to_the_job_alone_reaches_its_parse_processes(tmp_path, bystander):
    """Not only a signal to the whole group: the job passes SIGTERM on and waits for them."""
    work = tmp_path / "work"
    work.mkdir()
    job = subprocess.Popen(
        [sys.executable, str(_fake_ingest(tmp_path, work))], start_new_session=True
    )
    leader = child = 0
    try:
        leader, child = _pids(work)
        job.terminate()  # this process only, not its group
        job.wait(30)
        assert _ended(leader, child), "LibreOffice outlived the job"
        assert bystander.poll() is None
    finally:
        _kill(*(pid for pid in (leader, child) if pid))
        if job.poll() is None:
            os.killpg(job.pid, 9)
            job.wait()
