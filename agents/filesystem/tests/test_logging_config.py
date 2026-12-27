"""The agent's log file."""

from __future__ import annotations

import logging
from pathlib import Path

from polder_agent_filesystem.config import LoggingConfig
from polder_agent_filesystem.logging_config import setup_logging
from polder_sdk.log_files import SharedRotatingFileHandler


def test_the_log_file_rotates_with_the_shared_handler(tmp_path: Path) -> None:
    """The server and an index rebuild write to one file (#525)."""
    logger = logging.getLogger("filesystem")
    before, level = logger.handlers[:], logger.level
    setup_logging(LoggingConfig(file=str(tmp_path / "filesystem.log")))
    added = [h for h in logger.handlers if h not in before]
    try:
        assert any(isinstance(h, SharedRotatingFileHandler) for h in added)
    finally:
        for handler in added:
            logger.removeHandler(handler)
            handler.close()
        logger.setLevel(level)
