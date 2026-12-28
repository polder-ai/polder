"""Indexing progress: written into the run row, read back as the ``index`` block of GET /status.

A run is often started as a separate ``polder-filesystem-pipeline`` process rather than through
the agent's own scheduler, so the only record both sides share is the ``pipeline_runs`` row in
the SQLite database (WAL mode, readable across processes). The pipeline writes its phase and
counters there (:class:`ProgressWriter`); the index rebuild that follows records itself in the
same row (``cli/rebuild_index.py --run-id``); and :func:`index_status` turns the row into the
state the web app shows. A row is only as trustworthy as the process behind it, so the reader
checks whether that process still runs.

Known limit: the check is by process id only. If a run's process dies and the operating system
gives its id to an unrelated process, the run keeps showing as running until the next run starts
(which marks it interrupted) or that process ends. A heartbeat column would close this gap.
"""

import time
from collections.abc import Callable
from typing import Any

from polder_agent_filesystem.config import OcrConfig, Settings
from polder_agent_filesystem.processor.ocr import ocr_status
from polder_agent_filesystem.storage.database import (
    INTERRUPTED_REASON,
    RUN_ERROR_MAX_CHARS,
    Database,
)


def failure_detail(exc: BaseException) -> str:
    """A short, display-safe reason for ``exc``: its type and the first line of its message.

    For an ``OSError`` only its ``strerror`` is kept, not the file name in it: a name in a shared
    folder is chosen by whoever put the file there, and the agent log has the full detail.
    """
    if isinstance(exc, OSError) and exc.strerror:
        detail = exc.strerror
    else:
        detail = (str(exc).strip().splitlines() or [""])[0].strip()
    return f"{type(exc).__name__}: {detail}" if detail else type(exc).__name__


#: Phases a running run reports, in order.
PHASES = ("scan", "parse", "classify", "embed")

#: error of a run whose index rebuild stopped without recording an outcome.
REBUILD_INTERRUPTED_REASON = (
    "The index rebuild stopped before it finished (it was stopped, crashed, "
    "or the computer shut down)."
)


class ProgressWriter:
    """Writes a run's phase and counters to its row, at most once per ``interval_s``.

    A phase change is always written at once, and so is the last file of a phase, so a
    reader never sees a phase that already ended. Call it from the thread that owns the run;
    the database lock serializes the writes with GET /status reads.
    """

    def __init__(
        self,
        db: Database,
        run_id: int,
        interval_s: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._db = db
        self._run_id = run_id
        self._interval_s = interval_s
        self._clock = clock
        self._phase: str | None = None
        self._last_write: float | None = None

    @property
    def phase(self) -> str | None:
        """The last phase written, or None before the first write."""
        return self._phase

    def update(
        self,
        phase: str,
        files_done: int | None = None,
        files_total: int | None = None,
        files_failed: int = 0,
    ) -> bool:
        """Record progress; returns whether it was written (False when throttled)."""
        now = self._clock()
        due = (
            phase != self._phase
            or self._last_write is None
            or now - self._last_write >= self._interval_s
            or (files_total is not None and files_done == files_total)
        )
        if not due:
            return False
        self._db.update_progress(self._run_id, phase, files_done, files_total, files_failed)
        self._phase = phase
        self._last_write = now
        return True


def record_rebuild_exit(db: Database, run_id: int, returncode: int) -> None:
    """Close the rebuild of run ``run_id`` when the rebuild process did not do it itself.

    The rebuild records ``done`` or ``failed`` on every path it controls; a crash or a kill
    leaves the row pending or running. Exit code 0 then still means every shard was written.
    """
    row = db.get_run(run_id)
    if row is None or row.get("rebuild_status") in ("done", "failed"):
        return
    if returncode == 0:
        db.set_rebuild(run_id, "done")
    else:
        db.set_rebuild(run_id, "failed", f"The index rebuild exited with code {returncode}.")


def _roots(settings: Settings) -> list[dict[str, str]]:
    """The enabled roots in configuration order; a root without a key gets ``root-<n>``."""
    return [
        {"key": root.key or f"root-{position}", "path": str(root.path)}
        for position, root in enumerate(settings.sources.roots, start=1)
        if root.enabled
    ]


def _int_or_none(value: Any) -> int | None:
    return None if value is None else int(value)


def _error(message: Any) -> str | None:
    if not message:
        return None
    return str(message)[:RUN_ERROR_MAX_CHARS]


def _run_state(row: dict[str, Any], pid_alive: Callable[[int], bool]) -> tuple[str, str | None]:
    """(state, error) of one pipeline_runs row; see the state rules in index_status()."""
    status = row.get("status")
    rebuild = row.get("rebuild_status")
    pid = row.get("pid")
    alive = pid is not None and pid_alive(int(pid))
    error = _error(row.get("error_message"))
    if status == "running":
        return ("running", None) if alive else ("interrupted", INTERRUPTED_REASON)
    if status == "interrupted":
        return "interrupted", error or INTERRUPTED_REASON
    if status == "done":
        if rebuild in (None, "done"):
            return "finished", None
        if rebuild == "failed":
            return "failed", error
        if rebuild == "interrupted":
            return "interrupted", error or REBUILD_INTERRUPTED_REASON
        # pending (the pipeline process starts the rebuild) or running (the rebuild process
        # took over the pid): either way, the process named in the row has to be alive.
        if alive:
            return "running", None
        if rebuild == "running":
            return "interrupted", REBUILD_INTERRUPTED_REASON
        return "interrupted", INTERRUPTED_REASON
    return "failed", error


def _ocr_switch(ocr: OcrConfig) -> str:
    """``on``, ``off`` (the administrator's switch can turn it on), or ``config_off``
    (``config.yaml`` says ``enabled: false``, which the switch does not overrule)."""
    if ocr.enabled:
        return "on"
    return "config_off" if ocr.off_in_config else "off"


def index_status(
    db: Database, settings: Settings, pid_alive: Callable[[int], bool]
) -> dict[str, Any]:
    """The ``index`` block of GET /status: the configured roots, the current or last run,
    ``files_to_retry``, the number of files a run with ``--retry-failed`` would parse again,
    ``files_unclassified``, the number of files with text that wait for the classifier,
    ``ocr_available``, whether this agent can read scans, and ``ocr_switch``, whether OCR is
    switched on. The first call with OCR on starts Tesseract once; the answer is kept, and
    ``ocr_available`` is absent until it is there.

    ``run.files_unclassified`` is what that run left for the classifier; absent while it runs and
    for a run of an earlier release.

    State rules for ``run.state``:

    - row ``running``: ``running`` while its process lives, else ``interrupted``;
    - row ``done`` with its rebuild pending or running: ``running`` in phase ``embed`` while
      the process in the row lives, else ``interrupted``;
    - row ``done`` without a rebuild, or with a finished one: ``finished``;
    - row ``failed``, or a failed rebuild: ``failed``.

    ``phase`` is set only while running; ``files_done``/``files_total`` are null during the
    scan and embed phases. A rebuild started on its own (POST /v1/admin/rebuild-index,
    ``--rebuild-only``) is not tracked. Pure apart from the database read: ``pid_alive`` is
    injected (``polder_sdk.runfile.pid_alive`` in the server).
    """
    row = db.get_last_run()
    run: dict[str, Any] | None = None
    if row is not None:
        state, error = _run_state(row, pid_alive)
        phase: str | None = None
        files_done = files_total = None
        if state == "running":
            if row.get("status") == "done":
                phase = "embed"
            else:
                phase = row.get("phase") if row.get("phase") in PHASES else "scan"
            if phase in ("parse", "classify"):
                files_done = _int_or_none(row.get("files_done"))
                files_total = _int_or_none(row.get("files_total"))
        run = {
            "id": int(row["id"]),
            "state": state,
            "phase": phase,
            "files_done": files_done,
            "files_total": files_total,
            "files_failed": max(0, int(row.get("files_failed") or 0)),
            "started_at": row.get("started_at"),
            "ended_at": None if state == "running" else row.get("finished_at"),
            "error": error if state in ("failed", "interrupted") else None,
        }
        if row.get("files_unclassified") is not None:
            run["files_unclassified"] = max(0, int(row["files_unclassified"]))
    status: dict[str, Any] = {
        "roots": _roots(settings),
        "run": run,
        # What a run started with ``--retry-failed`` would parse again (issue #402).
        "files_to_retry": db.count_failed_files(),
        # Parsed, but not classified yet: the classifier was down or failed, or a run ended
        # between the two steps. The next run classifies them (issue #401).
        "files_unclassified": db.count_unclassified_files(),
        "ocr_switch": _ocr_switch(settings.parsers.ocr),
    }
    available = ocr_status(settings.parsers.ocr)
    if available is not None:
        status["ocr_available"] = available
    return status
