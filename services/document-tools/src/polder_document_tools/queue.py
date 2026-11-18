"""Single-worker job queue and janitor of the document-tools service.

Extraction is CPU-bound and the service shares its host with other services, so jobs are
serialized through one asyncio worker to keep peak CPU bounded.

Jobs live in an in-memory dict. The janitor scrubs finished jobs older than
``DocumentToolsSettings.job_retention_minutes``, so memory cannot grow without bound.

A job that runs longer than ``DocumentToolsSettings.job_timeout_seconds`` is marked failed at
once. Python cannot stop the thread a tool runs in, so the worker keeps that run and waits for it
to end (bounded by the extractor's own limits, such as ``max_pages``) before it takes the next
job: at most one extraction runs at a time, and the upload is deleted only once nothing holds it
open (Windows cannot delete an open file). The late result is discarded.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from polder_document_tools.config import get_settings
from polder_document_tools.schema import DocumentJobStatusKind


@dataclass
class Job:
    """Mutable job state. Never returned directly: ``app.py`` maps it onto
    :class:`~polder_document_tools.schema.DocumentJobStatus` for the wire."""

    id: str
    tool_id: str
    saved_path: Path
    file_sha256: str
    file_size_bytes: int
    options: dict[str, Any]

    status: DocumentJobStatusKind = "queued"
    created_at: float = field(default_factory=time.time)
    started_at: float | None = None
    finished_at: float | None = None

    result: dict[str, Any] | None = None
    error: str | None = None

    @property
    def queue_seconds(self) -> float | None:
        if self.started_at is None:
            return None
        return max(0.0, self.started_at - self.created_at)

    @property
    def run_seconds(self) -> float | None:
        if self.started_at is None:
            return None
        end = self.finished_at if self.finished_at is not None else time.time()
        return max(0.0, end - self.started_at)

    @property
    def total_seconds(self) -> float:
        end = self.finished_at if self.finished_at is not None else time.time()
        return max(0.0, end - self.created_at)


class JobStore:
    """Job store bound to the event loop. One instance per application lifespan."""

    def __init__(self) -> None:
        self.jobs: dict[str, Job] = {}
        self.pending: list[str] = []
        self.cv = asyncio.Condition()
        self.current_job_id: str | None = None

    def queue_size(self) -> int:
        return len(self.pending)

    def position(self, job_id: str) -> int:
        try:
            return self.pending.index(job_id) + 1
        except ValueError:
            return 0

    async def submit(self, job: Job) -> int:
        self.jobs[job.id] = job
        async with self.cv:
            self.pending.append(job.id)
            pos = len(self.pending)
            self.cv.notify()
        return pos

    def get(self, job_id: str) -> Job | None:
        return self.jobs.get(job_id)


def new_job_id() -> str:
    return str(uuid.uuid4())


async def worker_loop(
    store: JobStore,
    run_tool: Callable[[Job], Awaitable[dict[str, Any]]],
    logger: logging.Logger,
    job_timeout_seconds: float | None = None,
) -> None:
    """Consume one job at a time.

    ``run_tool(job)`` is awaited and may delegate the heavy lifting to ``asyncio.to_thread``.
    A run that takes longer than ``job_timeout_seconds`` (default: the setting of that name)
    marks the job failed at once; the worker then waits for the run itself to end before it
    deletes the upload and takes the next job.
    """
    timeout = (
        get_settings().job_timeout_seconds if job_timeout_seconds is None else job_timeout_seconds
    )
    while True:
        async with store.cv:
            while not store.pending:
                await store.cv.wait()
            job_id = store.pending.pop(0)
            store.current_job_id = job_id

        job = store.jobs.get(job_id)
        if not job:
            store.current_job_id = None
            continue

        job.status = "running"
        job.started_at = time.time()

        run = asyncio.ensure_future(run_tool(job))
        try:
            done, _ = await asyncio.wait({run}, timeout=timeout)
            if run in done:
                job.result = run.result()  # raises what the tool raised
                job.status = "done"
            else:
                # Failed now, for whoever polls; the run itself is kept, not cancelled:
                # cancelling would only drop our handle on a thread that keeps going.
                job.status = "error"
                job.error = f"TimeoutError: the job exceeded its time limit of {timeout:g} s"
                job.finished_at = time.time()
                logger.warning(
                    "job_timed_out",
                    extra={"job_id": job.id, "tool_id": job.tool_id, "timeout_s": timeout},
                )
                await _outlast(run, job, logger)
        except asyncio.CancelledError:
            run.cancel()
            raise
        except Exception as exc:  # record the failure and keep the worker alive
            job.status = "error"
            job.error = type(exc).__name__ + ": " + str(exc)
            logger.exception("job_failed", extra={"job_id": job.id, "tool_id": job.tool_id})
        finally:
            if job.finished_at is None:
                job.finished_at = time.time()
            store.current_job_id = None
            # Delete the upload whatever the outcome.
            try:
                if job.saved_path.exists():
                    job.saved_path.unlink()
            except OSError:
                logger.warning("upload_unlink_failed", extra={"job_id": job.id})


async def _outlast(run: asyncio.Future[Any], job: Job, logger: logging.Logger) -> None:
    """Wait for a timed-out run to end; its result or error no longer changes the job.

    Shielded, so a CancelledError here always means the worker itself is being stopped (the
    caller then cancels ``run``); unshielded, stopping the worker would cancel ``run`` first and
    the two cases would look the same.
    """
    started = time.monotonic()
    try:
        await asyncio.shield(run)
    except Exception as exc:  # CancelledError is no Exception: a stopping worker passes through
        logger.info(
            "job_late_run_failed",
            extra={"job_id": job.id, "tool_id": job.tool_id, "error": type(exc).__name__},
        )
    logger.info(
        "job_late_run_ended",
        extra={
            "job_id": job.id,
            "tool_id": job.tool_id,
            "late_s": round(time.monotonic() - started, 3),
        },
    )


def expired_job_ids(jobs: Mapping[str, Job], retention_seconds: float, now: float) -> list[str]:
    """Ids of finished jobs (done or error) that are older than the retention period."""
    expired: list[str] = []
    for job_id, job in jobs.items():
        if job.status not in ("done", "error"):
            continue
        anchor = job.finished_at or job.created_at
        if (now - anchor) >= retention_seconds:
            expired.append(job_id)
    return expired


async def janitor_loop(
    store: JobStore,
    retention_minutes: int,
    interval_seconds: int,
    logger: logging.Logger,
) -> None:
    """Drop finished jobs that exceed the retention period."""
    retention_seconds = max(0, retention_minutes) * 60
    while True:
        await asyncio.sleep(interval_seconds)
        if retention_seconds <= 0:
            continue
        for job_id in expired_job_ids(store.jobs, retention_seconds, time.time()):
            store.jobs.pop(job_id, None)
            logger.info("job_scrubbed", extra={"job_id": job_id})
