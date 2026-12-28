"""The agent's log file."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from pathlib import Path

import pytest

from polder_agent_confluence.config import LoggingConfig
from polder_agent_confluence.logging_config import setup_logging


@pytest.fixture(autouse=True)
def _restore_loggers() -> Iterator[None]:
    """setup_logging() opens a log file in tmp_path; an open one blocks cleanup on Windows."""
    loggers = [logging.getLogger(name) for name in ("confluence", "polder_sdk")]
    before = [(logger, logger.handlers[:], logger.level) for logger in loggers]
    yield
    for logger, handlers, level in before:
        for handler in logger.handlers[:]:
            if handler not in handlers:
                handler.close()
        logger.handlers[:] = handlers
        logger.setLevel(level)


@pytest.mark.parametrize("log_format", ["text", "json"])
def test_a_warning_of_the_shared_library_is_in_the_log_file_once(
    tmp_path: Path, log_format: str
) -> None:
    """polder_sdk.* had no handler, so its warnings went to stderr only."""
    log_file = tmp_path / "confluence.log"
    config = LoggingConfig(file=str(log_file), format=log_format)
    setup_logging(config)
    setup_logging(config)  # a second call must not double the line

    logging.getLogger("polder_sdk.mediastore").warning("a synthetic warning")
    logging.getLogger("polder_sdk.mediastore").debug("a synthetic detail")

    lines = log_file.read_text(encoding="utf-8").splitlines()
    assert [line for line in lines if "synthetic" in line] == lines
    assert len(lines) == 1
    assert "polder_sdk.mediastore" in lines[0]
