"""Structured logging configuration for the filesystem agent."""

import logging
import sys
import warnings
from logging.handlers import QueueHandler
from pathlib import Path

# python-json-logger 3.x exposes the formatter at `pythonjsonlogger.json`;
# 2.x kept it at `pythonjsonlogger.jsonlogger`. Support both so an existing
# 2.x venv keeps booting without a reinstall.
try:
    from pythonjsonlogger import json as json_logger
except ImportError:  # pragma: no cover - 2.x fallback
    from pythonjsonlogger import jsonlogger as json_logger  # type: ignore[no-redef]

from polder_agent_filesystem.config import LoggingConfig
from polder_sdk.log_files import SharedRotatingFileHandler


def _quiet_noisy_libraries() -> None:
    """Silence upstream noise that this codebase already handles itself.

    Must run in the main process AND in every parse process: warnings filters
    and logger levels are per-process state.
    """
    # pypdf logs its own per-page recovery attempts (e.g. malformed Ascii85
    # filters) at WARNING; parser_registry.py already catches and summarizes
    # these per file, so quiet the noisy upstream duplicate.
    logging.getLogger("pypdf").setLevel(logging.ERROR)
    # openpyxl warns per defined-name it cannot map to a print area while
    # reading legacy-converted workbooks. It is purely informational, it
    # goes through warnings.warn() (so it bypasses the worker log queue and
    # prints bare to stderr), and it can fire once per sheet across
    # thousands of files.
    warnings.filterwarnings("ignore", category=UserWarning, module="openpyxl")


def setup_logging(config: LoggingConfig) -> logging.Logger:
    """Configure structured logging with file and console handlers."""
    logger = logging.getLogger("filesystem")
    logger.setLevel(getattr(logging, config.level.upper(), logging.INFO))

    log_path = Path(config.file)
    log_path.parent.mkdir(parents=True, exist_ok=True)

    file_handler = SharedRotatingFileHandler(
        config.file,
        maxBytes=config.max_bytes,
        backupCount=config.backup_count,
        # Explicit UTF-8: without it Windows falls back to the ANSI code page,
        # which mangles non-ASCII log lines and drops characters such as
        # arrows entirely with a logging error.
        encoding="utf-8",
    )
    if config.format == "json":
        json_fmt = json_logger.JsonFormatter(
            "%(asctime)s %(name)s %(levelname)s %(message)s",
            timestamp=True,
        )
        file_handler.setFormatter(json_fmt)
    else:
        file_handler.setFormatter(
            logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
        )
    logger.addHandler(file_handler)

    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setFormatter(
        logging.Formatter(
            "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
            datefmt="%H:%M:%S",
        )
    )
    logger.addHandler(console_handler)

    # The shared library logs as polder_sdk.*, outside this logger: without handlers its warnings
    # go to stderr only. Set, not added: a second call never doubles its lines.
    sdk_logger = logging.getLogger("polder_sdk")
    sdk_logger.setLevel(logger.level)
    sdk_logger.handlers[:] = [file_handler, console_handler]
    _quiet_noisy_libraries()

    return logger


# --- Parse-process logging ---------------------------------------------------------
# Parse processes (processor/isolation.py) have no logging configuration of their
# own: without this, their INFO records vanish (Python's last-resort handler is
# WARNING+) and their WARNING records print bare to stderr. The Logging Cookbook
# pattern: a QueueHandler in the child hands every record to a queue-like object
# that sends it to the parent with the results; the parent replays it through its
# own loggers, so the file handler keeps a single writer.


def init_worker_logging(queue, level: str) -> None:
    """Parse-process setup: route ALL records to the parent.

    ``queue`` is anything with ``put_nowait(record)``: the parse processes pass
    one that writes to their pipe to the parent.
    """
    root = logging.getLogger()
    root.handlers[:] = [QueueHandler(queue)]
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    # Same suppression as setup_logging(), now effective inside workers too.
    _quiet_noisy_libraries()
