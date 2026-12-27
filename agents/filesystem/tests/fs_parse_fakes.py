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
import tempfile
import threading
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


def log_forever(task: Any) -> Any:
    """Log without end from several threads, as a parser in a loop of warnings might."""

    def spam() -> None:
        while True:
            logging.getLogger("filesystem.parser").warning("still going")

    for _ in range(3):
        threading.Thread(target=spam, daemon=True).start()
    spam()


def log_many(task: int) -> int:
    """Log ``task`` records, then return the count."""
    for i in range(task):
        logging.getLogger("filesystem.parser").info("record %d", i)
    return task


class _LogsWhenPickled:
    """Logs while ``conn.send`` pickles it (that used to deadlock the child)."""

    def __reduce__(self) -> tuple[Any, tuple[Any, ...]]:
        logging.getLogger("filesystem.parser").warning("pickling a result")
        return (str, ("pickled",))


def result_that_logs_when_pickled(task: Any) -> Any:
    return _LogsWhenPickled()


def fraction(task: Any) -> Any:
    """A result of a class no caller allows."""
    import fractions

    return fractions.Fraction(1, 3)


def media_counters(task: Any) -> Any:
    from polder_agent_filesystem.storage.models import MediaCounters

    counters = MediaCounters(harvested=2)
    counters.drop("min_bytes")
    return counters


def temp_file_then_hang(task: Any) -> Any:
    """Write a temporary file (as a converter would), record its path, then hang."""
    fd, path = tempfile.mkstemp(suffix=".txt")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write("converted plaintext")
    _record(path)
    time.sleep(3600)


def report_pid_and_spin(task: Any) -> Any:
    """Record this process's id and temporary directory, then hold the GIL in an endless C loop."""
    _record(str(os.getpid()))
    _record(tempfile.gettempdir())
    return sum(range(10**18))


#: A stand-in for soffice (POSIX shell): it starts a child of its own, as soffice starts
#: soffice.bin, writes both process ids into the directory it gets, and waits.
FAKE_SOFFICE = 'sleep 300 & echo $! > "$1/child.pid"; echo $$ > "$1/leader.pid"; wait'


def convert_in_own_group(task: str) -> Any:
    """Run the fake soffice through ``run_tree`` (its own process group), as the parser does.

    ``task`` is the directory for the process ids. The conversion never ends on its own.
    """
    from polder_sdk import libreoffice

    return libreoffice.run_tree(
        ["/bin/sh", "-c", FAKE_SOFFICE, "fake-soffice", task],
        cwd=task,
        env=libreoffice.conversion_env(),
        timeout_s=600,
    ).returncode


#: Environment variable with the directory ``converting_parse_worker`` gives the fake soffice.
WORK_ENV = "FS_PARSE_FAKES_WORK"


def converting_parse_worker(task: tuple[str, str, str], *args: Any, **kwargs: Any) -> Any:
    """Record this process's id, then run a conversion that never ends (directory: WORK_ENV)."""
    _record(str(os.getpid()))
    return convert_in_own_group(os.environ[WORK_ENV])


def record_pid_then_hang(task: Any, *args: Any, **kwargs: Any) -> Any:
    """Record this process's id, then hang (any signature: stands in for a reader)."""
    _record(str(os.getpid()))
    time.sleep(3600)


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


#: Environment variable with file names ``failing_parse_worker`` fails (comma-separated). A new
#: parse process inherits the environment when it starts, so a test sets it between two runs.
FAIL_ENV = "FS_PARSE_FAKES_FAIL"


def failing_parse_worker(task: tuple[str, str, str], *args: Any, **kwargs: Any) -> Any:
    """Fail with a parse error on the files named in FAIL_ENV; parse anything else for real."""
    from polder_agent_filesystem.pipeline.parse_worker import parse_worker
    from polder_agent_filesystem.storage.database import compute_file_hash
    from polder_agent_filesystem.storage.models import MediaCounters

    name = Path(task[0]).name
    _record(name)
    if name in os.environ.get(FAIL_ENV, "").split(","):
        content_hash = task[2] or compute_file_hash(task[0])
        return content_hash, None, "parse_error", "the new parser fails", [], MediaCounters()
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


def parse_worker_without_fitz(*args: Any, **kwargs: Any) -> Any:
    """The real parse worker, as in the bundle: PyMuPDF is not installed."""
    import sys

    from polder_agent_filesystem.pipeline.parse_worker import parse_worker

    sys.modules["fitz"] = None  # type: ignore[assignment]
    return parse_worker(*args, **kwargs)
