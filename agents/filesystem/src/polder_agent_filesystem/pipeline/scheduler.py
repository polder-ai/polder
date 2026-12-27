"""APScheduler wiring for scheduled pipeline runs.

The scheduler is fully optional: with ``schedule.enabled: false`` in the configuration it
never starts, and processing only happens through the ``polder-filesystem-pipeline`` command or
the POST /v1/admin/run endpoint, for systems that cannot afford a nightly scan.

The index rebuild always runs in a separate process (``python -m
polder_agent_filesystem.cli.rebuild_index``), never in-process: embedding libraries are not
fork-safe on macOS, and a separate process keeps the server's memory flat.

The pipeline itself runs in a thread of the server, which no signal reaches. When the server's
stop signal arrives, :meth:`PipelineScheduler.request_stop` sets the run's stop event (the
server's signal handler calls it, ``cli/run_server.py``; :meth:`PipelineScheduler.stop` does too
and also ends the cron trigger): the run ends its parse processes (and so their LibreOffice
conversions) and is recorded as interrupted. The server's shutdown waits for the run's thread
(:meth:`PipelineScheduler.wait_stopped`, at most ``STOP_WAIT_S``) before it closes the database.
A stopped run starts no follow-up run and no index rebuild; a run that finished just before the
stop records its rebuild as not run (``rebuild_status`` ``interrupted``) instead of leaving it
pending.
"""

import asyncio
import logging
import subprocess
import sys
import threading
from collections.abc import Coroutine
from pathlib import Path
from typing import Any

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from polder_agent_filesystem.config import Settings
from polder_agent_filesystem.pipeline.orchestrator import PipelineOrchestrator
from polder_agent_filesystem.pipeline.progress import record_rebuild_exit
from polder_agent_filesystem.processor.isolation import sigterm_reaches
from polder_agent_filesystem.storage.database import Database
from polder_agent_filesystem.storage.models import PipelineRunResult

logger = logging.getLogger("filesystem.scheduler")

#: Module run as ``python -m`` for the index rebuild.
REBUILD_MODULE = "polder_agent_filesystem.cli.rebuild_index"

#: Seconds a server shutdown waits for a stopped pipeline run to end. A parse ends within about
#: a second; only a classifier call that is under way can take longer.
STOP_WAIT_S = 10.0

#: error_message of a run whose index rebuild was not started because the agent was stopping.
REBUILD_NOT_RUN_REASON = "The index rebuild did not start: the agent was stopping."


def _parse_cron(cron_str: str) -> dict[str, str]:
    """Parse a 5-field cron string ('0 1 * * *') into CronTrigger kwargs."""
    parts = cron_str.strip().split()
    if len(parts) != 5:
        raise ValueError(f"Invalid cron expression: {cron_str}")
    return {
        "minute": parts[0],
        "hour": parts[1],
        "day": parts[2],
        "month": parts[3],
        "day_of_week": parts[4],
    }


def tracked_rebuild_args(run_id: int | None) -> list[str]:
    """Extra rebuild arguments that make the rebuild record itself in run ``run_id``'s row."""
    return [] if run_id is None else ["--run-id", str(run_id)]


def rebuild_command(
    config_path: str | Path | None = None, extra_args: list[str] | None = None
) -> list[str]:
    """Command line of the index rebuild subprocess.

    ``config_path`` is passed on as ``--config`` so the subprocess loads exactly the
    configuration of its parent; without it the subprocess applies the normal load order.
    """
    cmd = [sys.executable, "-m", REBUILD_MODULE]
    if config_path:
        cmd += ["--config", str(config_path)]
    return cmd + list(extra_args or [])


def run_rebuild_subprocess(
    config_path: str | Path | None = None, extra_args: list[str] | None = None
) -> int:
    """Run the index rebuild synchronously in a separate process (fork-safety).

    Inside :func:`~polder_agent_filesystem.processor.isolation.children_end_first_on_sigterm`
    (the pipeline command) a ``SIGTERM`` to this process reaches the rebuild too, and ``SIGKILL``
    follows when the rebuild has not ended within that block's grace.
    """
    with subprocess.Popen(rebuild_command(config_path, extra_args)) as proc, sigterm_reaches(proc):
        try:
            return proc.wait()
        except BaseException:  # as subprocess.run: Ctrl+C or an error does not leave it running
            proc.kill()
            raise


class PipelineScheduler:
    """Schedules pipeline runs on the configured cron (when enabled)."""

    def __init__(self, settings: Settings, db: Database):
        self.settings = settings
        self.db = db
        self.scheduler = AsyncIOScheduler()
        self._orchestrator = PipelineOrchestrator(settings, db)
        self._running = False
        # Set by request_run() while a run is going: one more run starts when it ends.
        self._follow_up = False
        # Strong references to fire-and-forget tasks: the event loop only keeps
        # weak ones, so an unreferenced task can be garbage-collected mid-run.
        self._background: set[asyncio.Task[None]] = set()
        # Set by request_stop() (and stop()): a running run stops, no new run starts.
        self._stop = threading.Event()
        # Clear while a run's thread works; set by that thread when the run has returned.
        self._idle = threading.Event()
        self._idle.set()

    def spawn(self, coro: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
        """Run ``coro`` as a background task that stays referenced until it finishes."""
        task = asyncio.create_task(coro)
        self._background.add(task)
        task.add_done_callback(self._background.discard)
        return task

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def stopping(self) -> bool:
        """True once :meth:`request_stop` or :meth:`stop` was called."""
        return self._stop.is_set()

    @property
    def follow_up_pending(self) -> bool:
        """True while a run is marked to start after the current one (request_run)."""
        return self._follow_up

    def request_run(self) -> str:
        """Start a pipeline run now, or mark one more to start after the current one.

        For an upload into the documents folder (ADR 0020): a run that is already going may
        have scanned past the new file, so the follow-up run picks it up instead of the next
        scheduled one. Several requests during one run make one follow-up run. Returns
        ``"started"`` or ``"follow-up"``.
        """
        if self._running:
            self._follow_up = True
            return "follow-up"
        self.spawn(self.run_pipeline_job())
        return "started"

    async def run_pipeline_job(self, retry_failed: bool = False) -> None:
        """Run the pipeline off-thread, then rebuild dirty shards in a subprocess.

        ``retry_failed``: also parse the unchanged files whose last parse failed again (issue
        #402; ``polder-filesystem-pipeline --retry-failed``). A scheduled or follow-up run does
        not.
        """
        if self._stop.is_set():
            logger.debug("The agent is stopping; no pipeline run starts")
            return
        if self._running:
            logger.warning("Pipeline already running; skipping this trigger")
            return
        self._running = True
        rebuild_follows = self.settings.research.auto_rebuild_index_after_pipeline
        self._idle.clear()
        try:
            result, rebuild = await asyncio.to_thread(
                self._run_in_thread, rebuild_follows, retry_failed
            )
            logger.info("Scheduled run finished: %s (%s)", result.status, result.partition_line())
            if rebuild and self._stop.is_set():
                # Stopped after the run's thread decided: the shutdown waits for that thread
                # only, so this is recorded at once, on the loop, before the database closes.
                self._skip_rebuild(result.run_id)
            elif rebuild:
                await self._rebuild_index_in_subprocess(result.run_id)
        except Exception:
            logger.error("Scheduled pipeline run failed", exc_info=True)
        finally:
            self._running = False
            if self._follow_up and not self._stop.is_set():
                self._follow_up = False
                logger.info("Starting the follow-up pipeline run an upload asked for")
                self.spawn(self.run_pipeline_job())

    def _run_in_thread(
        self, rebuild_follows: bool, retry_failed: bool = False
    ) -> tuple[PipelineRunResult, bool]:
        """One pipeline run, in a worker thread; marks the scheduler idle when it returns.

        Also returns whether the index rebuild is to follow: not once the agent is stopping,
        and the run's row then says so (here, before the shutdown may close the database).
        """
        try:
            result = self._orchestrator.run(
                rebuild_follows=rebuild_follows, retry_failed=retry_failed, stop=self._stop
            )
            rebuild = result.status == "done" and rebuild_follows
            if rebuild and self._stop.is_set():
                self._skip_rebuild(result.run_id)
                rebuild = False
            return result, rebuild
        finally:
            self._idle.set()

    def _skip_rebuild(self, run_id: int | None) -> None:
        """Record that the index rebuild of run ``run_id`` does not run: the agent is stopping."""
        logger.info("The agent is stopping; the index rebuild of this run does not start")
        if run_id is None:
            return
        try:
            self.db.set_rebuild(run_id, "interrupted", REBUILD_NOT_RUN_REASON)
        except Exception:  # the database closed meanwhile: the row reads as interrupted anyway
            logger.warning("Could not record that the index rebuild did not run", exc_info=True)

    async def _rebuild_index_in_subprocess(self, run_id: int | None = None) -> None:
        """Rebuild dirty shards in a subprocess.

        With ``run_id`` the rebuild records itself in that run's row (GET /status ``index``);
        without it (POST /v1/admin/rebuild-index) it is not tracked.
        """
        cmd = rebuild_command(self.settings.source_path or None, tracked_rebuild_args(run_id))
        logger.info("Rebuilding FAISS shards in a subprocess: %s", " ".join(cmd))
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await proc.communicate()
        except Exception:
            logger.error("Could not start the rebuild subprocess", exc_info=True)
            if run_id is not None:
                await asyncio.to_thread(
                    self.db.set_rebuild, run_id, "failed", "Could not start the index rebuild."
                )
            return
        returncode = proc.returncode if proc.returncode is not None else -1
        if returncode == 0:
            logger.info(
                "Shard rebuild done: %s",
                (stdout or b"").decode(errors="replace").strip()[-500:],
            )
        else:
            logger.error(
                "Shard rebuild failed (exit %d): %s",
                returncode,
                (stderr or b"").decode(errors="replace").strip()[-500:],
            )
        if run_id is not None:
            await asyncio.to_thread(record_rebuild_exit, self.db, run_id, returncode)

    def start(self) -> None:
        """Start the scheduler, but only when schedule.enabled is true."""
        if not self.settings.schedule.enabled:
            logger.info(
                "Scheduler disabled in the configuration (schedule.enabled: false); "
                "manual runs only (polder-filesystem-pipeline or POST /v1/admin/run)"
            )
            return
        cron_kwargs = _parse_cron(self.settings.schedule.cron)
        self.scheduler.add_job(
            self.run_pipeline_job,
            trigger=CronTrigger(**cron_kwargs),
            id="pipeline_run",
            name="Filesystem document pipeline",
            replace_existing=True,
        )
        self.scheduler.start()
        logger.info("Scheduler started: %s", self.settings.schedule.cron)

        if self.settings.schedule.run_on_startup:
            logger.info("run_on_startup=true: pipeline starting now")
            self.spawn(self.run_pipeline_job())

    def request_stop(self) -> None:
        """Ask a running pipeline run to stop, and start no other; returns at once.

        Safe in a signal handler: it only sets an event and a flag (``cli/run_server.py``).
        """
        self._stop.set()
        self._follow_up = False

    def stop(self) -> None:
        """:meth:`request_stop`, and stop the cron trigger; returns at once. Idempotent."""
        self.request_stop()
        if self.scheduler.running:
            self.scheduler.shutdown(wait=False)
            logger.info("Scheduler stopped")

    async def wait_stopped(self, timeout_s: float = STOP_WAIT_S) -> bool:
        """After :meth:`stop`: wait until a running pipeline run has returned.

        False when it is still running after ``timeout_s`` (it still uses the database then).
        """
        if self._idle.is_set():
            return True
        logger.info("Waiting for the pipeline run to stop")
        if await asyncio.to_thread(self._idle.wait, timeout_s):
            return True
        logger.warning(
            "The pipeline run did not stop within %.0f s (it waits for work it cannot "
            "interrupt, such as a classifier call); the database stays open, and the agent "
            "exits once the run has returned, or when it is stopped hard",
            timeout_s,
        )
        return False
