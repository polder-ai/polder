"""Parse tasks for the tests of the parse processes (issue #244).

A parse process is a spawned child: it finds a task function by module and name, so a fake must
live in a module it can import. The ``parse_fakes`` fixture (conftest.py) puts this directory on
``sys.path``, which a spawned child inherits, and imports this module. A monkeypatch in the test
process never reaches a child, so the fakes take their cue from the file name or content, and
report calls through a file named in ``FS_PARSE_FAKES_LOG``.
"""

from __future__ import annotations

import logging
import os
import time
from pathlib import Path
from typing import Any

#: Environment variable with the file each fake appends the parsed file's name to.
LOG_ENV = "FS_PARSE_FAKES_LOG"

#: Upper bound of what ``allocate`` takes when no cap stops it (MB).
ALLOCATE_MAX_MB = 1536


def _record(name: str) -> None:
    log = os.environ.get(LOG_ENV)
    if log:
        with open(log, "a", encoding="utf-8") as fh:
            fh.write(name + "\n")


def calls(log: Path) -> list[str]:
    """The file names the fakes were called with, in order."""
    if not log.exists():
        return []
    return log.read_text(encoding="utf-8").split()


# --- Generic tasks (ParseProcesses directly) --------------------------------------------------


def echo(task: Any) -> Any:
    """Return the task; sleep for an hour first when it is "hang"."""
    if task == "hang":
        time.sleep(3600)
    return task


def allocate(task: Any) -> Any:
    """For "big": allocate (and touch) 16 MB blocks up to ALLOCATE_MAX_MB; return the count.

    Any other task comes back as it is.
    """
    if task != "big":
        return task
    blocks = []
    for _ in range(ALLOCATE_MAX_MB // 16):
        blocks.append(bytearray(16 * 1024 * 1024))
        time.sleep(0.005)  # lets the macOS watchdog thread run
    return len(blocks)


def exit_now(task: Any) -> Any:
    """End the process without an answer when the task is "crash"."""
    if task == "crash":
        os._exit(3)
    return task


def raise_value_error(task: Any) -> Any:
    raise ValueError(f"no good: {task}")


def log_and_echo(task: Any) -> Any:
    logging.getLogger("filesystem.parser").info("child says %s", task)
    return task


# --- Share pipeline (stands in for pipeline.parse_worker.parse_worker) ----------------------


def recording_parse_worker(task: tuple[str, str, str], *args: Any, **kwargs: Any) -> Any:
    """The real parse worker, recording the file name."""
    from polder_agent_filesystem.pipeline.parse_worker import parse_worker

    _record(Path(task[0]).name)
    return parse_worker(task, *args, **kwargs)


def limit_testing_parse_worker(task: tuple[str, str, str], *args: Any, **kwargs: Any) -> Any:
    """Hang on a file named ``hang*``, allocate on ``huge*``; parse anything else for real."""
    name = Path(task[0]).name
    _record(name)
    if name.startswith("hang"):
        time.sleep(3600)
    if name.startswith("huge"):
        allocate("big")
    from polder_agent_filesystem.pipeline.parse_worker import parse_worker

    return parse_worker(task, *args, **kwargs)


# --- Projects (stands in for projects.parse_worker.parse_upload) ----------------------------


def stalling_upload(task: tuple[str, str], **kwargs: Any) -> Any:
    """Hang on an upload whose text starts with HANG; parse anything else for real."""
    from polder_agent_filesystem.projects.parse_worker import parse_upload

    if Path(task[0]).read_bytes().startswith(b"HANG"):
        time.sleep(3600)
    return parse_upload(task, **kwargs)


def _upload_raising(exc: Exception, task: tuple[str, str], kwargs: dict[str, Any]) -> Any:
    from polder_agent_filesystem.projects import parse_worker as module

    def broken(*_args: Any, **_kwargs: Any) -> Any:
        raise exc

    module.extract_document = broken  # type: ignore[assignment]  # in the child only
    return module.parse_upload(task, **kwargs)


def upload_with_parse_error(task: tuple[str, str], **kwargs: Any) -> Any:
    from polder_agent_filesystem.processor.parser_registry import ParseError

    return _upload_raising(
        ParseError("quoted from the document: kiwi orchard secrets"), task, kwargs
    )


def upload_in_unsupported_format(task: tuple[str, str], **kwargs: Any) -> Any:
    from polder_agent_filesystem.processor.parser_registry import UnsupportedFormatError

    return _upload_raising(
        UnsupportedFormatError("unsupported format: quoted kiwi orchard text", "encrypted"),
        task,
        kwargs,
    )
