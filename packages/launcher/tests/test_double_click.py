"""The double-click entries at the repository root start Polder through the `polder` command.

uv run pytest packages/launcher/tests/test_double_click.py -q
"""

from __future__ import annotations

import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]


@pytest.mark.parametrize("name", ["Polder.command", "Polder.cmd", "polder.ps1"])
def test_each_entry_runs_polder_without_installing_anything(name):
    text = (REPO / name).read_text(encoding="utf-8")

    assert "run --no-sync --offline polder" in text, "a double-click must never download"
    assert "UV_PYTHON_DOWNLOADS" in text
    assert "never" in text
    assert "Bypass" not in text
    assert "start" in text


@pytest.mark.parametrize("name", ["Polder.cmd", "polder.ps1"])
def test_the_windows_entries_use_crlf(name):
    raw = (REPO / name).read_bytes()

    assert b"\r\n" in raw
    assert raw.count(b"\n") == raw.count(b"\r\n")


def test_the_macos_entry_is_a_shell_script_finder_can_run():
    path = REPO / "Polder.command"

    assert path.read_text(encoding="utf-8").startswith("#!/bin/sh\n")
    if os.name != "nt":
        assert path.stat().st_mode & stat.S_IXUSR, "Finder runs only an executable .command"
    tracked = subprocess.run(
        ["git", "ls-files", "-s", "--", "Polder.command"],
        cwd=REPO,
        capture_output=True,
        text=True,
        check=False,
    ).stdout
    if tracked:  # once committed, git must keep the executable bit
        assert tracked.startswith("100755")


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell")
def test_the_macos_entry_parses():
    assert subprocess.run(["sh", "-n", str(REPO / "Polder.command")], check=False).returncode == 0
