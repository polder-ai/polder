"""Structured logging configuration for the Confluence agent."""

import logging
import sys
from pathlib import Path

# python-json-logger 3.x exposes the formatter at `pythonjsonlogger.json`;
# 2.x kept it at `pythonjsonlogger.jsonlogger`. Support both so an existing
# 2.x venv keeps booting without a reinstall.
try:
    from pythonjsonlogger import json as json_logger
except ImportError:  # pragma: no cover - 2.x fallback
    from pythonjsonlogger import jsonlogger as json_logger  # type: ignore[no-redef]

from polder_agent_confluence.config import LoggingConfig
from polder_sdk.log_files import SharedRotatingFileHandler


def setup_logging(config: LoggingConfig) -> logging.Logger:
    """Configure structured logging with file and console handlers."""
    logger = logging.getLogger("confluence")
    logger.setLevel(getattr(logging, config.level.upper(), logging.INFO))

    # Ensure log directory exists
    log_path = Path(config.file)
    log_path.parent.mkdir(parents=True, exist_ok=True)

    # JSON file handler with rotation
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

    # Console handler (always human-readable)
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

    return logger
