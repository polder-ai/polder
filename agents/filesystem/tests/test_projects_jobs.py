"""The project job queue, the ingest command line, and the projects configuration."""

from __future__ import annotations

import asyncio
import functools
import logging
import os
import re
import sys
import textwrap
import time
from pathlib import Path

import pytest

from polder_agent_filesystem.cli import project_ingest
from polder_agent_filesystem.config import (
    PROJECT_EXTENSIONS,
    PROJECT_MAX_FILE_SIZE_MB_CEILING,
    load_config,
)
from polder_agent_filesystem.projects import ENV_TOKEN
from polder_agent_filesystem.projects.jobs import (
    INGEST_MODULE,
    PARENT_PID_ENV,
    ProjectJobQueue,
    child_environment,
    ingest_command,
)

PID = "0b6f3f5e-1c2d-4e5f-8a9b-0c1d2e3f4a5b"
PID2 = "1c7a4b6f-2d3e-4f60-9bac-1d2e3f4a5b6c"


# --- the queue ---------------------------------------------------------------------------------


class _GatedRunner:
    """Runs until released; records how many jobs ran at the same time."""

    def __init__(self) -> None:
        self.runs: list[str] = []
        self.active = 0
        self.peak = 0
        self.release = asyncio.Event()

    async def __call__(self, project_id: str) -> int:
        self.runs.append(project_id)
        self.active += 1
        self.peak = max(self.peak, self.active)
        try:
            await self.release.wait()
        finally:
            self.active -= 1
        return 0


async def _until(predicate, timeout: float = 5.0) -> None:
    async def poll() -> None:
        while not predicate():
            await asyncio.sleep(0.005)

    await asyncio.wait_for(poll(), timeout)


@pytest.mark.asyncio
async def test_one_job_per_project_and_a_request_mid_job_runs_once_more():
    runner = _GatedRunner()
    queue = ProjectJobQueue(2, runner=runner)
    queue.start()
    try:
        queue.request(PID)
        await _until(lambda: runner.runs == [PID])
        queue.request(PID)  # an upload arrives while the job runs
        queue.request(PID)
        await asyncio.sleep(0.05)
        assert runner.runs == [PID], "never two jobs for one project"
        runner.release.set()
        await queue.wait_idle()
        assert runner.runs == [PID, PID], "exactly one more run"
    finally:
        await queue.stop()


@pytest.mark.asyncio
async def test_max_concurrent_jobs_is_respected():
    runner = _GatedRunner()
    queue = ProjectJobQueue(1, runner=runner)
    queue.start()
    try:
        queue.request(PID)
        queue.request(PID2)
        await _until(lambda: len(runner.runs) == 1)
        await asyncio.sleep(0.05)
        assert runner.runs == [PID]
        runner.release.set()
        await queue.wait_idle()
        assert runner.runs == [PID, PID2]
        assert runner.peak == 1
    finally:
        await queue.stop()


@pytest.mark.asyncio
async def test_cancel_drops_a_waiting_job():
    runner = _GatedRunner()
    queue = ProjectJobQueue(1, runner=runner)
    queue.start()
    try:
        queue.request(PID)
        queue.request(PID2)
        await _until(lambda: runner.runs == [PID])
        await queue.cancel(PID2)
        runner.release.set()
        await queue.wait_idle()
        assert runner.runs == [PID]
    finally:
        await queue.stop()


@pytest.mark.asyncio
async def test_cancel_kills_a_running_subprocess_and_waits_for_it(tmp_path, monkeypatch):
    """The real subprocess path: cancel() returns only once the process has exited."""
    script = tmp_path / "sleeper.py"
    script.write_text("import time\ntime.sleep(60)\n", encoding="utf-8")
    from polder_agent_filesystem.projects import jobs as jobs_mod

    monkeypatch.setattr(
        jobs_mod,
        "ingest_command",
        lambda project_id, config_path=None: [sys.executable, str(script)],
    )
    queue = ProjectJobQueue(1)
    queue.start()
    try:
        queue.request(PID)
        await _until(lambda: queue._running.get(PID) is not None)
        proc = queue._running[PID]
        await asyncio.wait_for(queue.cancel(PID), 10)
        assert proc is not None
        assert proc.returncode is not None
        assert not queue.is_running(PID)
    finally:
        await queue.stop()


def _sleeper(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seconds: float = 60) -> None:
    """Make every job a real subprocess that sleeps (a minute by default)."""
    script = tmp_path / "sleeper.py"
    script.write_text(f"import time\ntime.sleep({seconds})\n", encoding="utf-8")
    from polder_agent_filesystem.projects import jobs as jobs_mod

    monkeypatch.setattr(
        jobs_mod,
        "ingest_command",
        lambda project_id, config_path=None: [sys.executable, str(script)],
    )


class _AfterJob:
    def __init__(self) -> None:
        self.calls: list[tuple[str, bool]] = []

    async def __call__(self, project_id: str, failed: bool) -> None:
        self.calls.append((project_id, failed))


@pytest.mark.asyncio
async def test_a_job_over_the_time_limit_is_killed_and_counts_as_failed(tmp_path, monkeypatch):
    _sleeper(tmp_path, monkeypatch)
    after = _AfterJob()
    queue = ProjectJobQueue(1, timeout_s=0.5, after_job=after)
    queue.start()
    try:
        queue.request(PID)
        await _until(lambda: queue._running.get(PID) is not None)
        proc = queue._running[PID]
        await _until(lambda: after.calls, timeout=15)
        assert proc is not None
        assert proc.returncode is not None
        assert proc.returncode != 0
        assert after.calls == [(PID, True)]
        await queue.wait_idle()
    finally:
        await queue.stop()


@pytest.mark.asyncio
async def test_the_time_limit_grows_with_the_documents_of_the_job(tmp_path, monkeypatch):
    """A large upload that is merely slow is not killed: the limit is per document."""
    _sleeper(tmp_path, monkeypatch, seconds=1.0)
    after = _AfterJob()
    sizes: list[str] = []

    def job_size(project_id: str) -> int:
        sizes.append(project_id)
        return 4

    queue = ProjectJobQueue(1, timeout_s=0.5, job_size=job_size, after_job=after)
    queue.start()
    try:
        queue.request(PID)
        await _until(lambda: after.calls, timeout=15)
        assert sizes == [PID]
        assert after.calls == [(PID, False)]
    finally:
        await queue.stop()


@pytest.mark.asyncio
async def test_a_cancelled_job_is_no_failure_and_the_hook_runs_before_cancel_returns(
    tmp_path, monkeypatch
):
    _sleeper(tmp_path, monkeypatch)
    after = _AfterJob()
    queue = ProjectJobQueue(1, timeout_s=60, after_job=after)
    queue.start()
    try:
        queue.request(PID)
        await _until(lambda: queue._running.get(PID) is not None)
        await asyncio.wait_for(queue.cancel(PID), 10)
        assert after.calls == [(PID, False)]
    finally:
        await queue.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(("code", "failed"), [(0, False), (1, True), (-9, True)])
async def test_the_hook_learns_whether_the_job_failed(code, failed):
    async def runner(project_id: str) -> int:
        return code

    after = _AfterJob()
    queue = ProjectJobQueue(1, runner=runner, after_job=after)
    queue.start()
    try:
        queue.request(PID)
        await _until(lambda: after.calls)
        await queue.wait_idle()
        assert after.calls == [(PID, failed)]
    finally:
        await queue.stop()


@pytest.mark.asyncio
async def test_a_request_from_the_hook_runs_the_project_once_more():
    runs: list[str] = []

    async def runner(project_id: str) -> int:
        runs.append(project_id)
        return 1

    queue: ProjectJobQueue

    async def after(project_id: str, failed: bool) -> None:
        if len(runs) < 3:
            queue.request(project_id)

    queue = ProjectJobQueue(1, runner=runner, after_job=after)
    queue.start()
    try:
        queue.request(PID)
        await _until(lambda: len(runs) == 3)
        await queue.wait_idle()
        assert runs == [PID, PID, PID]
    finally:
        await queue.stop()


@pytest.mark.asyncio
async def test_the_child_output_goes_to_the_null_device(tmp_path, monkeypatch):
    """Nothing the job prints is buffered by the server (it logs to its own file)."""
    from polder_agent_filesystem.projects import jobs as jobs_mod

    script = tmp_path / "noisy.py"
    script.write_text("import sys\nsys.stderr.write('x' * 1000)\n", encoding="utf-8")
    monkeypatch.setattr(
        jobs_mod,
        "ingest_command",
        lambda project_id, config_path=None: [sys.executable, str(script)],
    )
    seen: dict[str, object] = {}
    real_exec = asyncio.create_subprocess_exec

    async def spy(*args, **kwargs):
        seen.update(kwargs)
        return await real_exec(*args, **kwargs)

    monkeypatch.setattr(jobs_mod.asyncio, "create_subprocess_exec", spy)
    after = _AfterJob()
    queue = ProjectJobQueue(1, after_job=after)
    queue.start()
    try:
        queue.request(PID)
        await _until(lambda: after.calls, timeout=15)
        assert seen["stdout"] == asyncio.subprocess.DEVNULL
        assert seen["stderr"] == asyncio.subprocess.DEVNULL
        assert after.calls == [(PID, False)]
    finally:
        await queue.stop()


@pytest.mark.asyncio
async def test_a_job_learns_the_servers_process_id(tmp_path, monkeypatch):
    """It ends itself once its parent is another process (cli/project_ingest.py)."""
    from polder_agent_filesystem.projects import jobs as jobs_mod

    script = tmp_path / "quick.py"
    script.write_text("pass\n", encoding="utf-8")
    monkeypatch.setattr(
        jobs_mod,
        "ingest_command",
        lambda project_id, config_path=None: [sys.executable, str(script)],
    )
    seen: dict[str, object] = {}
    real_exec = asyncio.create_subprocess_exec

    async def spy(*args, **kwargs):
        seen.update(kwargs)
        return await real_exec(*args, **kwargs)

    monkeypatch.setattr(jobs_mod.asyncio, "create_subprocess_exec", spy)
    after = _AfterJob()
    queue = ProjectJobQueue(1, after_job=after, job_env=lambda pid: {PARENT_PID_ENV: "1"})
    queue.start()
    try:
        queue.request(PID)
        await _until(lambda: after.calls, timeout=15)
        env = seen["env"]
        assert isinstance(env, dict)
        assert env[PARENT_PID_ENV] == str(os.getpid())
    finally:
        await queue.stop()


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups and SIGTERM")
async def test_stop_ends_the_running_jobs_at_the_same_time(tmp_path, monkeypatch):
    """Two jobs that ignore SIGTERM: a stop takes one grace, not two (#396 review)."""
    from polder_agent_filesystem.projects import jobs as jobs_mod

    grace = 1.0
    script = tmp_path / "stubborn.py"
    script.write_text(
        "import pathlib, signal, sys, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "pathlib.Path(sys.argv[1]).write_text('ready', encoding='utf-8')\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        jobs_mod,
        "ingest_command",
        lambda project_id, config_path=None: [
            sys.executable,
            str(script),
            str(tmp_path / f"{project_id}.ready"),
        ],
    )
    monkeypatch.setattr(
        jobs_mod, "end_process_tree", functools.partial(jobs_mod.end_process_tree, grace_s=grace)
    )
    queue = ProjectJobQueue(2)
    queue.start()
    stopped = False
    try:
        queue.request(PID)
        queue.request(PID2)
        await _until(
            lambda: all((tmp_path / f"{pid}.ready").exists() for pid in (PID, PID2)), timeout=15
        )
        procs = [queue._running[PID], queue._running[PID2]]
        started = time.monotonic()
        await asyncio.wait_for(queue.stop(), 15)
        stopped = True
        elapsed = time.monotonic() - started
        assert all(proc is not None and proc.returncode == -9 for proc in procs)
        assert grace <= elapsed < 1.7 * grace
    finally:
        if not stopped:
            await queue.stop()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups")
@pytest.mark.parametrize("loop_name", ["asyncio", "uvloop"])
def test_a_job_leads_a_process_group_of_its_own_on_every_event_loop(
    loop_name, tmp_path, monkeypatch
):
    """uvicorn runs the server on uvloop when it is installed, and uvloop has no
    ``process_group`` argument: the job must still get a group of its own in the server's
    session, and a cancel must end it (a live check of rc.1 found every upload stuck)."""
    from polder_agent_filesystem.projects import jobs as jobs_mod

    if loop_name == "uvloop":
        uvloop = pytest.importorskip("uvloop")
        factory = uvloop.new_event_loop
    else:
        factory = asyncio.new_event_loop
    script = tmp_path / "leader.py"
    script.write_text(
        "import os, pathlib, sys, time\n"
        "ids = (os.getpid(), os.getpgrp(), os.getsid(0))\n"
        "pathlib.Path(sys.argv[1]).write_text(' '.join(map(str, ids)), encoding='utf-8')\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    ready = tmp_path / "ids"
    monkeypatch.setattr(
        jobs_mod,
        "ingest_command",
        lambda project_id, config_path=None: [sys.executable, str(script), str(ready)],
    )

    async def scenario() -> None:
        assert type(asyncio.get_running_loop()).__module__.startswith(loop_name)
        queue = ProjectJobQueue(1)
        queue.start()
        try:
            queue.request(PID)
            await _until(lambda: ready.exists() and ready.read_text(encoding="utf-8"), timeout=15)
            pid, pgid, sid = (int(part) for part in ready.read_text(encoding="utf-8").split())
            assert pgid == pid != os.getpgrp()  # the job leads a group of its own ...
            assert sid == os.getsid(0)  # ... inside this process's session (ADR 0016)
            proc = queue._running[PID]
            assert proc is not None
            await asyncio.wait_for(queue.cancel(PID), 10)
            assert proc.returncode is not None
        finally:
            await queue.stop()

    with asyncio.Runner(loop_factory=factory) as runner:
        runner.run(scenario())


def test_a_request_before_start_is_ignored():
    queue = ProjectJobQueue(1)
    queue.request(PID)  # no event loop, no queue: projects are not served
    assert not queue.is_running(PID)


def test_the_job_command_runs_the_ingest_module_with_the_parent_config():
    assert ingest_command(PID, "/etc/polder/config.yaml") == [
        sys.executable,
        "-m",
        INGEST_MODULE,
        "--config",
        "/etc/polder/config.yaml",
        "--project",
        PID,
    ]
    assert ingest_command(PID) == [sys.executable, "-m", INGEST_MODULE, "--project", PID]


def test_a_job_never_inherits_the_projects_token():
    env = child_environment((ENV_TOKEN,), {ENV_TOKEN: "x" * 20, "PATH": "/usr/bin"})
    assert env == {"PATH": "/usr/bin"}


def test_the_ingest_command_refuses_an_invalid_id(private_environ):
    with pytest.raises(SystemExit) as stopped:
        project_ingest.main(["--project", "../../etc"])
    assert stopped.value.code == 2


def test_the_ingest_command_runs_a_job(private_environ, projects_settings, monkeypatch, tmp_path):
    calls: list[str] = []
    from polder_agent_filesystem.projects import ingest as ingest_mod

    monkeypatch.setattr(ingest_mod, "ingest_project", lambda settings, pid: calls.append(pid))
    config = tmp_path / "config.yaml"
    config.write_text(
        textwrap.dedent("""
            embeddings:
              index_dir: "data"
            logging:
              file: "logs/filesystem.log"
        """),
        encoding="utf-8",
    )
    project_ingest.main(["--project", PID, "--config", str(config)])
    assert calls == [PID]


# --- configuration -----------------------------------------------------------------------------


def _config(tmp_path: Path, projects: str) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(
        "embeddings:\n  index_dir: data\n" + textwrap.dedent(projects), encoding="utf-8"
    )
    return path


def test_projects_defaults(tmp_path):
    settings = load_config(_config(tmp_path, ""))
    p = settings.projects
    assert p.enabled is True
    assert Path(p.dir) == tmp_path.resolve() / "data" / "projects"
    assert p.max_file_size_mb == 25
    assert p.allowed_extensions == list(PROJECT_EXTENSIONS)
    assert p.max_concurrent_jobs == 1
    assert p.job_timeout_s == 600
    assert p.max_attempts == 3
    assert p.shard_cache_size == 8


def test_projects_settings_are_read_and_normalized(tmp_path):
    settings = load_config(
        _config(
            tmp_path,
            """
            projects:
              dir: "/srv/polder/projects"
              max_file_size_mb: 10
              allowed_extensions: [".PDF", "txt", "pdf"]
              max_concurrent_jobs: 2
              job_timeout_s: 120
              max_attempts: 5
              shard_cache_size: 3
            """,
        )
    )
    # On Windows a path with a root but no drive lands on the drive of the configuration file.
    assert Path(settings.projects.dir) == Path(tmp_path.resolve().anchor, "srv/polder/projects")
    assert settings.projects.allowed_extensions == ["pdf", "txt"]
    assert settings.projects.max_concurrent_jobs == 2
    assert settings.projects.job_timeout_s == 120
    assert settings.projects.max_attempts == 5
    assert settings.projects.shard_cache_size == 3


def test_a_max_file_size_above_the_ceiling_is_lowered_to_it(tmp_path, caplog):
    """An install whose config.yaml holds more still loads, with the most a file can have."""
    with caplog.at_level(logging.WARNING):
        settings = load_config(_config(tmp_path, "projects:\n  max_file_size_mb: 500\n"))
    assert settings.projects.max_file_size_mb == PROJECT_MAX_FILE_SIZE_MB_CEILING
    assert "projects.max_file_size_mb is above" in caplog.text


def test_the_ceiling_is_the_one_of_shared_types():
    """The gateway's setting and the agent stop at the same number of megabytes (#307)."""
    index = Path(__file__).resolve().parents[3] / "packages" / "shared-types" / "src" / "index.ts"
    match = re.search(
        r"export const PROJECT_MAX_FILE_SIZE_MB_CEILING = (\d+);",
        index.read_text(encoding="utf-8"),
    )
    assert match is not None
    assert int(match.group(1)) == PROJECT_MAX_FILE_SIZE_MB_CEILING


@pytest.mark.parametrize(
    "projects",
    [
        "projects:\n  allowed_extensions: [exe]\n",
        "projects:\n  allowed_extensions: [rtf]\n",
        "projects:\n  allowed_extensions: []\n",
        "projects:\n  max_file_size_mb: 0\n",
        "projects:\n  max_concurrent_jobs: 0\n",
        "projects:\n  job_timeout_s: 0\n",
        "projects:\n  max_attempts: 0\n",
        "projects:\n  shard_cache_size: 0\n",
        "projects:\n  dir: data/media\n",
        "projects:\n  dir: data/media/projects\n",
        "projects:\n  dir: data\n",
        "projects:\n  dir: .\n",
    ],
)
def test_invalid_projects_settings_stop_the_load(tmp_path, projects):
    with pytest.raises(ValueError, match="projects"):
        load_config(_config(tmp_path, projects))


@pytest.mark.parametrize(
    "shipped",
    [
        '["pdf", "docx", "xlsx", "txt", "md", "html"]',
        # The loader's normalization (case, leading dot) applies before the comparison.
        '[".PDF", "docx", "XLSX", "txt", "md", ".html"]',
    ],
)
def test_the_list_beta_2_shipped_gets_the_current_default(tmp_path, caplog, shipped):
    with caplog.at_level("WARNING", logger="filesystem.config"):
        settings = load_config(_config(tmp_path, f"projects:\n  allowed_extensions: {shipped}\n"))
    assert settings.projects.allowed_extensions == list(PROJECT_EXTENSIONS)
    assert {"doc", "xls"} <= set(settings.projects.allowed_extensions)
    assert "projects.allowed_extensions" in caplog.text


@pytest.mark.parametrize(
    ("edited", "expected"),
    [
        # Reordered: the documented way to keep doc and xls out.
        (
            '["docx", "pdf", "xlsx", "txt", "md", "html"]',
            ["docx", "pdf", "xlsx", "txt", "md", "html"],
        ),
        ('["pdf", "docx", "xlsx", "txt", "md"]', ["pdf", "docx", "xlsx", "txt", "md"]),
        (
            '["pdf", "docx", "xlsx", "txt", "md", "html", "doc"]',
            ["pdf", "docx", "xlsx", "txt", "md", "html", "doc"],
        ),
        (
            '["pdf", "docx", "xlsx", "txt", "md", "html", "pdf"]',
            ["pdf", "docx", "xlsx", "txt", "md", "html"],
        ),
    ],
)
def test_an_edited_extension_list_is_left_as_written(tmp_path, caplog, edited, expected):
    with caplog.at_level("WARNING", logger="filesystem.config"):
        settings = load_config(_config(tmp_path, f"projects:\n  allowed_extensions: {edited}\n"))
    assert settings.projects.allowed_extensions == expected
    assert "projects.allowed_extensions" not in caplog.text
