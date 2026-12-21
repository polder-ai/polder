"""The server's queue of project ingest jobs.

A job is one run of ``polder-filesystem-project-ingest --project <id>`` in a subprocess (see
``projects/ingest.py``). The queue guarantees:

- at most ``projects.max_concurrent_jobs`` jobs run at the same time (default 1: jobs compete
  for CPU with the pipeline and the answers);
- at most one job per project. A request for a project whose job is running marks it for one
  more run afterwards, so an upload that arrives mid-job is never left queued;
- :meth:`ProjectJobQueue.cancel` drops a waiting job and kills a running one, and returns only
  when that process has exited, so the caller may then remove the project's files;
- a job is killed once it runs longer than ``projects.job_timeout_s`` for every document it
  has to work on (one job takes all of a project's pending documents, so a fixed limit would
  kill a large upload that is merely slow);
- after every job, while it still counts as running, the ``after_job`` hook runs with whether
  the job failed on its own (non-zero exit or timeout; a deliberate kill by :meth:`cancel` or
  :meth:`stop` is no failure). The server uses it to count the failure against the documents
  and to delete what a killed job left behind.

The subprocess runs without the projects token in its environment. Its stdout and stderr go to
the null device: it logs to the agent's log file itself, and nothing it prints is buffered here.
On Linux and macOS every job runs in a process group of its own, inside the server's session (so
the leftover sweep of ADR 0016 still finds it), and a kill (cancel, stop, time limit) ends the
whole tree: the group first gets ``SIGTERM`` and, after ``polder_sdk.libreoffice.TERM_GRACE_S``,
``SIGKILL``. In the grace the job's parse processes kill the LibreOffice conversions they run,
which sit in sessions of their own that the group signal does not reach
(``processor/isolation.py``). The job also ends itself when the server is gone, since a kill of
the server's group no longer reaches it: the server puts its process id in the job's environment
(:data:`PARENT_PID_ENV`), and a job whose parent is another process ends at once, also when the
server was gone before the job got to its check (``cli/project_ingest.py``). On Windows a queue
built with ``kill_tree`` (incognito sessions, so no parser child keeps a session file open after
the session was deleted) starts each job in a process group of its own and ends the tree with
``taskkill /T``; any other queue kills the job alone, and the parse processes' job object ends
what they started.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import subprocess
import sys
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, cast

from polder_sdk.libreoffice import end_process_tree, spawn_options

logger = logging.getLogger("filesystem.projects.jobs")

#: Module run as ``python -m`` for one job (the ``polder-filesystem-project-ingest`` command).
INGEST_MODULE = "polder_agent_filesystem.cli.project_ingest"

#: Runs one job for a project id; returns the exit code. Replaceable in tests.
JobRunner = Callable[[str], Awaitable[int]]

#: Called after each job with the project id and whether the job failed on its own.
AfterJob = Callable[[str, bool], Awaitable[None]]

#: How many documents a job for this project has to work on (blocking; run in a thread).
JobSize = Callable[[str], int]

#: Extra environment of one job (blocking; run in a thread). Incognito sessions use it to put
#: the job's temporary directory inside the session directory (ADR 0020).
JobEnv = Callable[[str], Mapping[str, str]]

#: How long cancel() waits for a job to end before it gives up waiting.
CANCEL_WAIT_S = 30.0

#: Environment variable with the process id of the server that started a job: the job ends
#: itself once its parent is another process (``cli/project_ingest.py``).
PARENT_PID_ENV = "POLDER_JOB_PARENT_PID"


def ingest_command(project_id: str, config_path: str | None = None) -> list[str]:
    """Command line of one job: the same interpreter, the parent's configuration file."""
    cmd = [sys.executable, "-m", INGEST_MODULE]
    if config_path:
        cmd += ["--config", config_path]
    return [*cmd, "--project", project_id]


def child_environment(
    drop: tuple[str, ...], environ: Mapping[str, str] | None = None
) -> dict[str, str]:
    """A copy of the environment without ``drop`` (the tokens a job must never hold)."""
    env = dict(os.environ if environ is None else environ)
    for name in drop:
        env.pop(name, None)
    return env


def _group_options() -> dict[str, Any]:
    """Process arguments that put a job in a process group of its own.

    POSIX: a new group in the server's session, not a new session: the leftover sweep after a
    killed supervisor finds a service's processes by session (ADR 0016). Windows: a new process
    group, for ``taskkill /T``. Call it inside the running loop.

    The server runs under uvicorn, which uses uvloop when it is installed, and uvloop's
    ``subprocess_exec`` rejects ``process_group`` (``ValueError: unexpected kwargs``). There the
    group comes from ``preexec_fn=os.setpgrp``, which uvloop supports and runs in the child right
    after its own fork, before the exec: the group exists when the start returns, like with
    ``process_group``. The standard loop keeps ``process_group``, which needs no code between
    fork and exec.
    """
    if sys.platform == "win32":
        return spawn_options()
    if type(asyncio.get_running_loop()).__module__.partition(".")[0] == "uvloop":
        return {"preexec_fn": os.setpgrp}
    return {"process_group": 0}


class ProjectJobQueue:
    """See the module docstring. Start it inside the event loop that serves requests."""

    def __init__(
        self,
        max_concurrent: int,
        *,
        config_path: str | None = None,
        drop_env: tuple[str, ...] = (),
        runner: JobRunner | None = None,
        timeout_s: float | None = None,
        job_size: JobSize | None = None,
        after_job: AfterJob | None = None,
        extra_args: tuple[str, ...] = (),
        job_env: JobEnv | None = None,
        kill_tree: bool = False,
    ) -> None:
        """``timeout_s`` limits the subprocess, per document when ``job_size`` is given.

        ``extra_args`` go on every job's command line, ``job_env`` adds to its environment.
        ``kill_tree`` ends a killed job's child processes too on Windows; on Linux and macOS every
        queue does (see the module docstring).
        A ``runner`` (tests) runs without a limit: it cannot be killed.
        """
        self._max = max(1, max_concurrent)
        self._config_path = config_path
        self._drop_env = drop_env
        self._runner = runner
        self._timeout_s = timeout_s
        self._job_size = job_size
        self._after_job = after_job
        self._extra_args = extra_args
        self._job_env = job_env
        self._kill_tree = kill_tree or sys.platform != "win32"
        self._stopping = False
        self._queue: asyncio.Queue[str] | None = None
        self._waiting: set[str] = set()
        self._rerun: set[str] = set()
        self._running: dict[str, asyncio.subprocess.Process | None] = {}
        self._finished: dict[str, asyncio.Event] = {}
        self._cancelled: set[str] = set()
        self._workers: list[asyncio.Task[None]] = []
        self._idle: asyncio.Event | None = None

    # --- lifecycle ---

    def start(self) -> None:
        if self._workers:
            return
        self._stopping = False
        self._queue = asyncio.Queue()
        self._idle = asyncio.Event()
        self._update_idle()
        self._workers = [
            asyncio.create_task(self._worker(), name=f"project-jobs-{i}") for i in range(self._max)
        ]

    async def stop(self) -> None:
        """Stop the workers and kill running jobs (their documents are queued again at start).

        The jobs are ended at the same time, so a stop takes one grace, not one per job.
        """
        self._stopping = True
        self._cancelled.update(self._running)  # a deliberate kill, not the documents' fault
        await asyncio.gather(*(self._kill(project_id) for project_id in list(self._running)))
        for task in self._workers:
            task.cancel()
        for task in self._workers:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._workers = []
        self._waiting.clear()
        self._rerun.clear()

    # --- requests ---

    def request(self, project_id: str) -> None:
        """Make sure a job runs for ``project_id`` soon (idempotent)."""
        if self._queue is None:
            return  # not started: projects are not served
        if project_id in self._running:
            self._rerun.add(project_id)
        elif project_id not in self._waiting:
            self._waiting.add(project_id)
            self._queue.put_nowait(project_id)
        self._update_idle()

    def is_running(self, project_id: str) -> bool:
        return project_id in self._running

    async def cancel(self, project_id: str) -> None:
        """Forget a waiting job and end a running one; returns once its process has exited."""
        self._waiting.discard(project_id)
        self._rerun.discard(project_id)
        finished = self._finished.get(project_id)
        if project_id in self._running and finished is not None:
            # Also covers a process that is still being started: _run kills it on arrival.
            self._cancelled.add(project_id)
            await self._kill(project_id)
            try:
                await asyncio.wait_for(finished.wait(), CANCEL_WAIT_S)
            except TimeoutError:
                logger.warning("Project %s: the ingest job did not end in time", project_id)
        self._update_idle()

    async def wait_idle(self, timeout: float = 30.0) -> None:
        """Wait until no job runs or waits (tests and orderly shutdown)."""
        if self._idle is not None:
            await asyncio.wait_for(self._idle.wait(), timeout)

    # --- internals ---

    def _update_idle(self) -> None:
        if self._idle is None:
            return
        if self._waiting or self._running or self._rerun:
            self._idle.clear()
        else:
            self._idle.set()

    async def _kill(self, project_id: str) -> None:
        proc = self._running.get(project_id)
        if proc is None or proc.returncode is not None:
            return
        await self._end(proc)
        with contextlib.suppress(Exception):
            await proc.wait()

    async def _end(self, proc: asyncio.subprocess.Process) -> None:
        """Kill ``proc``, and with ``kill_tree`` everything it started."""
        if self._kill_tree and proc.returncode is None:
            # end_process_tree only uses .pid, .kill() and .poll() when present: asyncio's
            # Process has the first two.
            await asyncio.to_thread(end_process_tree, cast("subprocess.Popen[bytes]", proc))
            return
        with contextlib.suppress(ProcessLookupError):
            proc.kill()

    async def _worker(self) -> None:
        assert self._queue is not None
        while True:
            project_id = await self._queue.get()
            if project_id not in self._waiting:
                continue  # cancelled while it waited
            self._waiting.discard(project_id)
            self._running[project_id] = None
            finished = self._finished[project_id] = asyncio.Event()
            self._update_idle()
            failed = False
            try:
                code = await self._run(project_id)
                if code != 0 and project_id not in self._cancelled:
                    failed = True
                    logger.warning("Project %s: ingest job exited with code %d", project_id, code)
            except asyncio.CancelledError:
                raise
            except Exception:
                # The process never started: no document was worked on, nothing to count.
                logger.error("Project %s: ingest job could not run", project_id, exc_info=True)
            finally:
                if self._after_job is not None and not self._stopping:
                    try:
                        await self._after_job(project_id, failed)
                    except Exception as exc:
                        logger.warning(
                            "Project %s: clean-up after the ingest job failed (%s)",
                            project_id,
                            type(exc).__name__,
                        )
                self._running.pop(project_id, None)
                self._finished.pop(project_id, None)
                self._cancelled.discard(project_id)
                finished.set()
                if project_id in self._rerun:
                    self._rerun.discard(project_id)
                    self.request(project_id)
                self._update_idle()

    async def _run(self, project_id: str) -> int:
        if self._runner is not None:
            return await self._runner(project_id)
        limit = self._timeout_s
        if limit is not None and self._job_size is not None:
            limit *= max(1, await asyncio.to_thread(self._job_size, project_id))
        cmd = [*ingest_command(project_id, self._config_path), *self._extra_args]
        env = child_environment(self._drop_env)
        if self._job_env is not None:
            env.update(await asyncio.to_thread(self._job_env, project_id))
        env[PARENT_PID_ENV] = str(os.getpid())
        group: dict[str, Any] = _group_options() if self._kill_tree else {}
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            env=env,
            **group,
        )
        self._running[project_id] = proc
        if project_id in self._cancelled:
            await self._end(proc)
        try:
            await asyncio.wait_for(proc.wait(), limit)
        except TimeoutError:
            logger.warning(
                "Project %s: ingest job ran longer than %ss and is killed", project_id, f"{limit:g}"
            )
            await self._end(proc)
            await proc.wait()
        return proc.returncode if proc.returncode is not None else -1
