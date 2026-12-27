"""The shared rotating log file (#525): no line and no backup is lost when a rename fails."""

from __future__ import annotations

import logging
import os
import sys
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from polder_sdk import log_files
from polder_sdk.log_files import PENDING_SUFFIX, SharedRotatingFileHandler

OpenLog = Callable[..., tuple[logging.Logger, SharedRotatingFileHandler]]


@pytest.fixture
def open_log(tmp_path: Path) -> Iterator[OpenLog]:
    """Opens ``agent.log`` like one process does: a logger of its own with its own handler."""
    handlers: list[SharedRotatingFileHandler] = []

    def make(max_bytes: int = 200, backups: int = 3) -> tuple[logging.Logger, logging.Handler]:
        handler = SharedRotatingFileHandler(
            tmp_path / "agent.log", maxBytes=max_bytes, backupCount=backups, encoding="utf-8"
        )
        handlers.append(handler)
        logger = logging.Logger(f"process-{len(handlers)}")
        logger.addHandler(handler)
        return logger, handler

    yield make  # type: ignore[misc]
    for handler in handlers:
        handler.close()


def _files(folder: Path) -> dict[str, str]:
    return {p.name: p.read_text(encoding="utf-8") for p in sorted(folder.iterdir())}


def _lines(folder: Path) -> list[str]:
    return sorted(line for text in _files(folder).values() for line in text.splitlines())


def _refuse(monkeypatch: pytest.MonkeyPatch, function: str, *names: str) -> list[str]:
    """Let ``os.<function>`` fail for files called ``names``, as Windows does for an open file."""
    real = getattr(os, function)
    refused: list[str] = []

    def rename(source: str, target: str) -> None:
        if Path(source).name in names:
            refused.append(Path(source).name)
            raise PermissionError(13, "The process cannot access the file")
        real(source, target)

    monkeypatch.setattr(log_files.os, function, rename)
    return refused


def test_a_full_file_rotates_and_keeps_the_newest_backups(tmp_path, open_log):
    logger, _ = open_log(max_bytes=30, backups=2)
    for n in range(8):
        logger.warning("line %02d of twenty chars", n)
    assert _files(tmp_path) == {
        "agent.log": "line 07 of twenty chars\n",
        "agent.log.1": "line 06 of twenty chars\n",
        "agent.log.2": "line 05 of twenty chars\n",
    }


def test_a_failed_rename_loses_no_line_and_no_backup(tmp_path, open_log, monkeypatch, capsys):
    (tmp_path / "agent.log.1").write_text("old 1\n", encoding="utf-8")
    (tmp_path / "agent.log.2").write_text("old 2\n", encoding="utf-8")
    logger, _ = open_log()
    with monkeypatch.context() as patch:
        refused = _refuse(patch, "rename", "agent.log")
        for n in range(100):
            logger.warning("line %03d", n)
        assert len(refused) == 1, "the next attempt waits for RETRY_S"
    written = [f"line {n:03d}" for n in range(100)]
    files = _files(tmp_path)
    assert files.pop("agent.log").splitlines() == written
    assert files == {"agent.log.1": "old 1\n", "agent.log.2": "old 2\n"}
    assert capsys.readouterr().err == "", "a traceback was printed"


def test_the_rotation_follows_once_the_other_process_closed_the_file(
    tmp_path, open_log, monkeypatch
):
    monkeypatch.setattr(log_files, "RETRY_S", 0.0)
    logger, _ = open_log()
    with monkeypatch.context() as patch:
        refused = _refuse(patch, "rename", "agent.log")
        for n in range(50):
            logger.warning("line %03d", n)
        assert len(refused) > 1
    logger.warning("line 050")
    files = _files(tmp_path)
    assert files["agent.log"] == "line 050\n"
    assert files["agent.log.1"].splitlines() == [f"line {n:03d}" for n in range(50)]


def test_a_locked_backup_keeps_the_full_file_until_the_next_attempt(
    tmp_path, open_log, monkeypatch
):
    """The full file waits under its temporary name; the half-done move is finished later."""
    monkeypatch.setattr(log_files, "RETRY_S", 0.0)
    for n in (1, 2):
        (tmp_path / f"agent.log.{n}").write_text(f"old {n}\n", encoding="utf-8")
    logger, _ = open_log(max_bytes=20)
    logger.warning("first full file")
    with monkeypatch.context() as patch:
        _refuse(patch, "replace", "agent.log.1")
        logger.warning("second full file")
        assert _files(tmp_path) == {
            "agent.log": "second full file\n",
            "agent.log" + PENDING_SUFFIX: "first full file\n",
            "agent.log.1": "old 1\n",
            "agent.log.3": "old 2\n",
        }
        logger.warning("third")  # tries again and must not replace the waiting file
        assert _files(tmp_path)["agent.log" + PENDING_SUFFIX] == "first full file\n"
    logger.warning("fourth")
    assert _files(tmp_path) == {
        "agent.log": "fourth\n",
        "agent.log.1": "second full file\nthird\n",
        "agent.log.2": "first full file\n",
        "agent.log.3": "old 1\n",
    }


def test_two_processes_on_one_log_file_lose_no_line(tmp_path, open_log, capsys):
    """Windows refuses the rename for real here; Linux and macOS rename the open file."""
    server, _ = open_log(max_bytes=2000, backups=20)
    rebuild, _ = open_log(max_bytes=2000, backups=20)
    rebuild.warning("rebuild start")
    for n in range(400):
        server.warning("server line %03d", n)
        if n % 10 == 0:
            rebuild.warning("rebuild line %03d", n)
    expected = ["rebuild start"]
    expected += [f"server line {n:03d}" for n in range(400)]
    expected += [f"rebuild line {n:03d}" for n in range(0, 400, 10)]
    assert _lines(tmp_path) == sorted(expected)
    assert capsys.readouterr().err == ""


@pytest.mark.skipif(sys.platform == "win32", reason="Windows cannot rename an open file")
def test_lines_go_to_the_new_file_after_another_process_rotated(tmp_path, open_log):
    server, _ = open_log(max_bytes=100)
    rebuild, _ = open_log(max_bytes=100)
    rebuild.warning("rebuild start")
    for n in range(9):
        server.warning("line %03d", n)
    server.warning("the server rotated")
    rebuild.warning("the rebuild goes on in the new file")
    files = _files(tmp_path)
    assert files["agent.log"] == "the server rotated\nthe rebuild goes on in the new file\n"
    assert sorted(files) == ["agent.log", "agent.log.1"]


def test_without_backups_the_file_never_rotates(tmp_path, open_log):
    logger, _ = open_log(max_bytes=20, backups=0)
    for n in range(10):
        logger.warning("line %03d", n)
    assert _files(tmp_path) == {"agent.log": "".join(f"line {n:03d}\n" for n in range(10))}


@pytest.mark.skipif(sys.platform == "win32", reason="Windows cannot rename an open file")
def test_two_processes_that_find_the_file_full_rotate_it_once(tmp_path, open_log):
    """Both looked before either rotated: the second only opens the new file."""
    server, server_handler = open_log()
    rebuild, rebuild_handler = open_log()
    server.warning("server line")
    rebuild.warning("rebuild line")
    server_handler.doRollover()
    rebuild_handler.doRollover()
    rebuild.warning("next")
    assert _files(tmp_path) == {
        "agent.log": "next\n",
        "agent.log.1": "server line\nrebuild line\n",
    }


@pytest.mark.skipif(sys.platform == "win32", reason="no lock on Windows")
def test_a_process_does_not_rotate_while_another_is_rotating(tmp_path, open_log):
    server, server_handler = open_log()
    _, rebuild_handler = open_log()
    server.warning("line")
    with server_handler._alone() as alone:
        assert alone
        rebuild_handler.doRollover()
        assert _files(tmp_path) == {"agent.log": "line\n"}
    rebuild_handler.doRollover()  # no pause, and the lock is free again
    assert _files(tmp_path) == {"agent.log": "", "agent.log.1": "line\n"}


def test_a_file_that_is_gone_at_the_rename_causes_no_pause(tmp_path, open_log, monkeypatch):
    """Without a lock another process can rename the file between the check and the rename."""
    logger, handler = open_log(max_bytes=20)
    logger.warning("first full file")

    def gone(source: str, target: str) -> None:
        raise FileNotFoundError(2, "No such file or directory", source)

    with monkeypatch.context() as patch:
        patch.setattr(log_files.os, "rename", gone)
        handler.doRollover()
    logger.warning("second full file")
    assert _files(tmp_path) == {
        "agent.log": "second full file\n",
        "agent.log.1": "first full file\n",
    }
