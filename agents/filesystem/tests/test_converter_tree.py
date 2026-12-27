"""LibreOffice in its own process group ends with the job or parse process that started it (#252).

``polder_sdk.libreoffice.run_tree`` starts every conversion in a process group of its own, which
a signal to the parse process's group does not reach. These tests run a fake soffice (a shell
that starts a child, as soffice starts soffice.bin) and check that both its processes are gone once
the parse process is stopped at its time limit, once a project or incognito job is cancelled or
stopped, once the server that started a job is gone, once the pipeline command gets ``SIGTERM``
(#396), or once the server stops during its own pipeline run (rc.1 finding 1), and that a
process of someone else's is left alone. Linux and macOS only:
Windows ends the tree with ``taskkill /T`` and the parse processes' job object.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from polder_agent_filesystem.config import (
    ParserExtensionConfig,
    ParsersConfig,
    Settings,
    SourceRootConfig,
    SourcesConfig,
)
from polder_agent_filesystem.pipeline import orchestrator as orchestrator_module
from polder_agent_filesystem.pipeline.orchestrator import PipelineOrchestrator
from polder_agent_filesystem.pipeline.scheduler import PipelineScheduler
from polder_agent_filesystem.processor.isolation import TIMEOUT, ParseLimits, ParseProcesses
from polder_agent_filesystem.projects import jobs as jobs_mod
from polder_agent_filesystem.projects.jobs import ProjectJobQueue
from polder_agent_filesystem.storage.database import Database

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
    with ParseProcesses(parse_fakes.convert_in_own_group, ParseLimits(timeout_s=2.0)) as pool:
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
                    with ParseProcesses(fs_parse_fakes.convert_in_own_group, limits) as pool:
                        pool.run({str(work)!r})
            """
        ),
        encoding="utf-8",
    )
    return ingest


@pytest.mark.asyncio
async def test_a_cancelled_incognito_job_ends_libreoffice_in_its_own_group(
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


# --- #396: every project job, the server's end, the pipeline command ---------------------------


def _real_ingest(tmp_path: Path, work: Path) -> Path:
    """The real ingest command (``project_ingest.main``); only its work is a fake conversion."""
    script = tmp_path / "real_ingest.py"
    script.write_text(
        textwrap.dedent(
            f"""
            import sys
            sys.path.insert(0, {str(TESTS_DIR)!r})
            import fs_parse_fakes
            from polder_agent_filesystem import config, logging_config
            from polder_agent_filesystem.cli import project_ingest
            from polder_agent_filesystem.processor.isolation import ParseLimits, ParseProcesses
            from polder_agent_filesystem.projects import ingest

            def convert(settings, project_id):
                limits = ParseLimits(timeout_s=600)
                with ParseProcesses(fs_parse_fakes.convert_in_own_group, limits) as pool:
                    pool.run({str(work)!r})

            config.load_config = lambda path=None: config.Settings()
            logging_config.setup_logging = lambda cfg: None
            ingest.ingest_project = convert

            if __name__ == "__main__":
                project_ingest.main(["--project", {SID!r}])
            """
        ),
        encoding="utf-8",
    )
    return script


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["cancel", "stop"])
async def test_a_project_job_that_is_cancelled_or_stopped_ends_libreoffice(
    tmp_path, monkeypatch, bystander, how
):
    """A project queue (no ``kill_tree``): DELETE of a project, a cancel, a server shutdown."""
    work = tmp_path / "work"
    work.mkdir()
    ingest = _real_ingest(tmp_path, work)
    monkeypatch.setattr(
        jobs_mod, "ingest_command", lambda project_id, config_path=None: [sys.executable, ingest]
    )
    queue = ProjectJobQueue(1)
    queue.start()
    leader = child = 0
    try:
        queue.request(SID)
        leader, child = await asyncio.to_thread(_pids, work)
        if how == "cancel":
            await asyncio.wait_for(queue.cancel(SID), 30)
        else:
            await asyncio.wait_for(queue.stop(), 30)
        assert await asyncio.to_thread(_ended, leader, child), "LibreOffice outlived the job"
        assert bystander.poll() is None
    finally:
        await queue.stop()
        _kill(*(pid for pid in (leader, child) if pid))


@pytest.mark.asyncio
@pytest.mark.parametrize("kill_tree", [False, True])
async def test_a_job_runs_in_a_group_of_its_own_inside_the_servers_session(
    tmp_path, monkeypatch, kill_tree
):
    """Its own group, so a kill reaches its whole tree; the server's session, for ADR 0016."""
    script = tmp_path / "sleeper.py"
    script.write_text("import time\ntime.sleep(60)\n", encoding="utf-8")
    monkeypatch.setattr(
        jobs_mod, "ingest_command", lambda project_id, config_path=None: [sys.executable, script]
    )
    queue = ProjectJobQueue(1, kill_tree=kill_tree)
    queue.start()
    try:
        queue.request(SID)
        deadline = time.monotonic() + 10
        while queue._running.get(SID) is None:
            assert time.monotonic() < deadline, "the job did not start"
            await asyncio.sleep(0.01)
        proc = queue._running[SID]
        assert proc is not None
        assert os.getpgid(proc.pid) == proc.pid
        assert os.getsid(proc.pid) == os.getsid(0)
    finally:
        await queue.stop()


def test_a_job_whose_server_is_killed_ends_libreoffice(tmp_path, bystander):
    """A kill of the server's group (a hard stop) does not reach the job's group: it ends itself."""
    work = tmp_path / "work"
    work.mkdir()
    ingest = _real_ingest(tmp_path, work)
    job_pid_file = tmp_path / "job.pid"
    server = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import pathlib, subprocess, sys, time\n"
            "job = subprocess.Popen([sys.executable, sys.argv[1]], process_group=0)\n"
            "pathlib.Path(sys.argv[2]).write_text(str(job.pid), encoding='utf-8')\n"
            "time.sleep(300)\n",
            str(ingest),
            str(job_pid_file),
        ],
        process_group=0,
    )
    leader = child = job = 0
    try:
        leader, child = _pids(work)
        job = int(job_pid_file.read_text(encoding="utf-8"))
        os.killpg(server.pid, signal.SIGKILL)
        server.wait(10)
        assert _ended(job, leader, child), "the job or LibreOffice outlived the server"
        assert bystander.poll() is None
    finally:
        _kill(*(pid for pid in (job, leader, child) if pid))
        if server.poll() is None:
            server.kill()
            server.wait()


def _pipeline(tmp_path: Path, work: Path, mode: str, *, stubborn: bool = False) -> Path:
    """The real pipeline command (``run_pipeline.main``) whose parse or rebuild never ends.

    ``parse``: the pass runs a fake conversion in a parse process. ``rebuild``: ``--rebuild-only``
    starts a rebuild that writes its process id into ``work`` and waits; with ``stubborn`` it
    ignores ``SIGTERM``.
    """
    script = tmp_path / "pipeline.py"
    script.write_text(
        textwrap.dedent(
            f"""
            import sys
            sys.path.insert(0, {str(TESTS_DIR)!r})
            import fs_parse_fakes
            from polder_agent_filesystem import config, logging_config
            from polder_agent_filesystem.cli import run_pipeline
            from polder_agent_filesystem.pipeline import orchestrator, scheduler
            from polder_agent_filesystem.processor.isolation import ParseLimits, ParseProcesses

            WORK = {str(work)!r}

            class Orchestrator:
                def __init__(self, settings, db):
                    pass

                def run(self, **kwargs):
                    limits = ParseLimits(timeout_s=600)
                    with ParseProcesses(fs_parse_fakes.convert_in_own_group, limits) as pool:
                        pool.run(WORK)

            REBUILD = (
                "import os, pathlib, signal, sys, time\\n"
                + ("signal.signal(signal.SIGTERM, signal.SIG_IGN)\\n" if {stubborn!r} else "")
                + "pathlib.Path(sys.argv[1], 'rebuild.pid').write_text(str(os.getpid()))\\n"
                "time.sleep(300)\\n"
            )

            def settings(path=None):
                s = config.Settings()
                s.storage.database_path = {str(tmp_path / "pipeline.sqlite")!r}
                return s

            config.load_config = settings
            logging_config.setup_logging = lambda cfg: None
            orchestrator.PipelineOrchestrator = Orchestrator
            scheduler.rebuild_command = lambda *a, **k: [sys.executable, "-c", REBUILD, WORK]

            if __name__ == "__main__":
                run_pipeline.main(["--no-rebuild"] if {mode!r} == "parse" else ["--rebuild-only"])
            """
        ),
        encoding="utf-8",
    )
    return script


def _pid(path: Path, timeout: float = 30.0) -> int:
    deadline = time.monotonic() + timeout
    while True:
        try:
            return int(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            if time.monotonic() > deadline:
                pytest.fail(f"{path.name} was not written")
            time.sleep(0.05)


def test_a_sigterm_while_the_rebuild_is_started_ends_it_too(tmp_path):
    """The signal comes after the process was made and before anything knows it."""
    work = tmp_path / "work"
    work.mkdir()
    script = _pipeline(tmp_path, work, "rebuild")
    signalled = """
import os, pathlib, signal, subprocess

class Popen(subprocess.Popen):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        pathlib.Path(WORK, "started.pid").write_text(str(self.pid))
        os.kill(os.getpid(), signal.SIGTERM)

subprocess.Popen = Popen

if __name__ == "__main__":"""
    text = script.read_text(encoding="utf-8")
    script.write_text(text.replace('if __name__ == "__main__":', signalled), encoding="utf-8")
    pipeline = subprocess.Popen([sys.executable, str(script)], process_group=0)
    pid = 0
    try:
        pipeline.wait(60)
        pid = _pid(work / "started.pid")
        assert _ended(pid), "the rebuild outlived the pipeline command"
    finally:
        if pid:
            _kill(pid)
        if pipeline.poll() is None:
            os.killpg(pipeline.pid, 9)
            pipeline.wait()


@pytest.mark.parametrize("mode", ["parse", "rebuild"])
def test_a_sigterm_to_the_pipeline_command_alone_ends_its_children(tmp_path, bystander, mode):
    """`polder stop` of a console run signals the command only: its children end with it."""
    work = tmp_path / "work"
    work.mkdir()
    pipeline = subprocess.Popen(
        [sys.executable, str(_pipeline(tmp_path, work, mode))], process_group=0
    )
    pids: tuple[int, ...] = ()
    try:
        pids = _pids(work) if mode == "parse" else (_pid(work / "rebuild.pid"),)
        pipeline.terminate()  # this process only, not its group
        pipeline.wait(30)
        assert _ended(*pids), "a child of the pipeline command outlived it"
        assert bystander.poll() is None
    finally:
        _kill(*pids)
        if pipeline.poll() is None:
            os.killpg(pipeline.pid, 9)
            pipeline.wait()


def test_a_rebuild_that_ignores_sigterm_gets_sigkill_after_the_grace(tmp_path, bystander):
    """The pipeline command does not leave a stubborn rebuild running (#396 review)."""
    work = tmp_path / "work"
    work.mkdir()
    pipeline = subprocess.Popen(
        [sys.executable, str(_pipeline(tmp_path, work, "rebuild", stubborn=True))],
        process_group=0,
    )
    rebuild = 0
    try:
        rebuild = _pid(work / "rebuild.pid")
        pipeline.terminate()
        pipeline.wait(30)
        assert _ended(rebuild), "the rebuild outlived the pipeline command"
        assert bystander.poll() is None
    finally:
        _kill(*(pid for pid in (rebuild,) if pid))
        if pipeline.poll() is None:
            os.killpg(pipeline.pid, 9)
            pipeline.wait()


@pytest.mark.skipif(sys.platform != "linux", reason="waitid without reaping")
def test_the_pipeline_command_ends_as_soon_as_its_rebuild_has_ended(tmp_path):
    """No sleep through the whole grace: ``Popen.wait`` cannot be used inside the handler."""
    from polder_agent_filesystem.processor import isolation

    work = tmp_path / "work"
    work.mkdir()
    pipeline = subprocess.Popen(
        [sys.executable, str(_pipeline(tmp_path, work, "rebuild"))], process_group=0
    )
    rebuild = 0
    try:
        rebuild = _pid(work / "rebuild.pid")
        time.sleep(0.2)  # the rebuild is inside its sleep
        started = time.monotonic()
        pipeline.terminate()
        pipeline.wait(30)
        assert time.monotonic() - started < isolation._TERM_WAIT_S * 0.8
        assert _ended(rebuild)
    finally:
        _kill(*(pid for pid in (rebuild,) if pid))
        if pipeline.poll() is None:
            os.killpg(pipeline.pid, 9)
            pipeline.wait()


def _sleeping_ingest(tmp_path: Path, ready: Path) -> Path:
    """The real ingest command whose work only says it started and sleeps."""
    script = tmp_path / "sleeping_ingest.py"
    script.write_text(
        textwrap.dedent(
            f"""
            import pathlib, time
            from polder_agent_filesystem import config, logging_config
            from polder_agent_filesystem.cli import project_ingest
            from polder_agent_filesystem.projects import ingest

            def work(settings, project_id):
                pathlib.Path({str(ready)!r}).write_text("ready", encoding="utf-8")
                time.sleep(300)

            config.load_config = lambda path=None: config.Settings()
            logging_config.setup_logging = lambda cfg: None
            ingest.ingest_project = work

            if __name__ == "__main__":
                project_ingest.main(["--project", {SID!r}])
            """
        ),
        encoding="utf-8",
    )
    return script


@pytest.mark.parametrize("parent_is_server", [False, True])
def test_a_job_ends_at_once_when_its_parent_is_not_the_server(
    tmp_path, bystander, parent_is_server
):
    """A server gone before the job's watch started: the job's parent is not the one given."""
    ready = tmp_path / "ready"
    server_pid = os.getpid() if parent_is_server else bystander.pid
    env = {**os.environ, jobs_mod.PARENT_PID_ENV: str(server_pid)}
    job = subprocess.Popen(
        [sys.executable, str(_sleeping_ingest(tmp_path, ready))], env=env, process_group=0
    )
    try:
        if parent_is_server:
            assert _wait_ready(ready) == "ready"
            time.sleep(0.5)  # several watch intervals
            assert job.poll() is None, "a job whose server runs ended itself"
        else:
            assert job.wait(30) == -signal.SIGTERM
    finally:
        if job.poll() is None:
            os.killpg(job.pid, 9)
            job.wait()


def _wait_ready(path: Path, timeout: float = 30.0) -> str:
    # The child creates the file before it writes to it: wait for the text, not for the name.
    deadline = time.monotonic() + timeout
    while not (path.exists() and path.read_text(encoding="utf-8")):
        if time.monotonic() > deadline:
            pytest.fail(f"{path.name} was not written")
        time.sleep(0.05)
    return path.read_text(encoding="utf-8")


# --- rc.1 finding 1: the pipeline run inside the server ------------------------------------------

#: Seconds a stop of the server's pipeline run may take: SIGTERM, the parse process's grace, a
#: slow CI. Far below the hour the fake conversion would run.
STOP_BOUND_S = 8.0


def _server_pipeline(tmp_path: Path, monkeypatch: Any, parse_fakes: Any) -> tuple[Any, Any, Path]:
    """Settings and database of a share with one file whose parse runs a conversion forever."""
    work = tmp_path / "work"
    work.mkdir()
    root = tmp_path / "share"
    root.mkdir()
    (root / "notes.txt").write_text("Synthetic notes about nothing in particular.", "utf-8")
    monkeypatch.setenv(parse_fakes.WORK_ENV, str(work))
    monkeypatch.setattr(orchestrator_module, "parse_worker", parse_fakes.converting_parse_worker)
    settings = Settings()
    settings.sources = SourcesConfig(
        roots=[SourceRootConfig(key="share", path=str(root), enabled=True)]
    )
    settings.parsers = ParsersConfig(
        extensions={"txt": ParserExtensionConfig(enabled=True)},
        min_file_size_bytes=1,
        # Far above STOP_BOUND_S; only bounds a run that cannot be stopped (a failing test).
        file_timeout_s=30.0,
    )
    db = Database(str(tmp_path / "index.sqlite"))
    db.initialize()
    return settings, db, work


def _files(db: Database) -> list[dict[str, Any]]:
    return [dict(r) for r in db._query("SELECT status, error_message FROM files")]


@pytest.mark.asyncio
async def test_a_server_shutdown_stops_its_pipeline_run_and_ends_libreoffice(
    tmp_path, monkeypatch, parse_fakes, bystander
):
    """The scheduler's run is told to stop: its conversion ends, and so does the run, in time."""
    settings, db, work = _server_pipeline(tmp_path, monkeypatch, parse_fakes)
    scheduler = PipelineScheduler(settings, db)
    leader = child = 0
    try:
        job = scheduler.spawn(scheduler.run_pipeline_job())
        leader, child = await asyncio.to_thread(_pids, work)
        assert scheduler.request_run() == "follow-up"  # an upload during the run

        started = time.monotonic()
        scheduler.stop()
        assert await scheduler.wait_stopped(STOP_BOUND_S)
        assert time.monotonic() - started < STOP_BOUND_S
        assert await asyncio.to_thread(_ended, leader, child), "LibreOffice outlived the run"
        assert bystander.poll() is None

        await asyncio.wait_for(job, 10)
        await asyncio.sleep(0)
        assert not scheduler.is_running
        assert not scheduler._background, "a stopping server started the follow-up run"
        run = db.get_last_run()
        assert run is not None
        assert (run["status"], run["phase"]) == ("interrupted", None)
        assert run["rebuild_status"] is None
        assert _files(db) == [], "the file was stored although its parse never came back"
    finally:
        scheduler.stop()
        await scheduler.wait_stopped(STOP_BOUND_S)
        db.close()
        _kill(*(pid for pid in (leader, child) if pid))


def test_a_parse_process_stopped_from_outside_interrupts_the_run_without_blaming_the_file(
    tmp_path, monkeypatch, parse_fakes, bystander
):
    """`polder stop` signals the server's whole group: the parse process gets SIGTERM directly.

    The server's own handler sets the run's stop event at the same time (``cli/run_server.py``).
    """
    settings, db, work = _server_pipeline(tmp_path, monkeypatch, parse_fakes)
    outcome: dict[str, Any] = {}
    stop = threading.Event()
    run = threading.Thread(
        target=lambda: outcome.setdefault(
            "result", PipelineOrchestrator(settings, db).run(stop=stop)
        )
    )
    leader = child = 0
    run.start()
    try:
        leader, child = _pids(work)
        parse_pid = int(parse_fakes.calls(parse_fakes.log)[0])
        os.kill(parse_pid, signal.SIGTERM)
        stop.set()
        run.join(STOP_BOUND_S)
        assert not run.is_alive(), "the run went on after its parse process was stopped"
        assert outcome["result"].status == "interrupted"
        assert _ended(leader, child), "LibreOffice outlived the parse process"
        assert bystander.poll() is None
        assert _files(db) == [], "a file whose parse was stopped from outside counted as failed"
        assert db.get_stats()["errors"] == 0
    finally:
        _kill(*(pid for pid in (leader, child) if pid))
        run.join(30)
        db.close()
