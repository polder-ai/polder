"""icacls runs by its absolute path in the Windows system directory, never through PATH (#53).

No test runs ``icacls`` for real: the runner is a fake that records the argv.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from polder_sdk import runfile

SYSTEM_ICACLS = "fake-system-directory\\icacls.exe"


def _recording_run(calls: list[list[str]]):
    def run(argv, **_kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    return run


def test_the_argv_starts_with_the_system_icacls(monkeypatch):
    monkeypatch.setattr(runfile, "system_icacls", lambda: SYSTEM_ICACLS)
    calls: list[list[str]] = []

    problem = runfile.restrict_to_owner(
        Path("C:/Polder"), folder=True, windows=True, sid="S-1-5-21-1", run=_recording_run(calls)
    )

    assert problem == ""
    assert calls == [
        [
            SYSTEM_ICACLS,
            str(Path("C:/Polder")),
            "/inheritance:r",
            "/remove:g",
            "*S-1-5-18",
            "*S-1-5-32-544",
            "*S-1-3-4",
            "/grant:r",
            "*S-1-5-21-1:(OI)(CI)F",
        ]
    ]


def test_a_user_running_as_system_does_not_remove_itself(monkeypatch):
    monkeypatch.setattr(runfile, "system_icacls", lambda: SYSTEM_ICACLS)
    calls: list[list[str]] = []

    problem = runfile.restrict_to_owner(
        Path("C:/Polder"), folder=True, windows=True, sid="S-1-5-18", run=_recording_run(calls)
    )

    assert problem == ""
    [argv] = calls
    removed = argv[argv.index("/remove:g") + 1 : argv.index("/grant:r")]
    assert removed == ["*S-1-5-32-544", "*S-1-3-4"]
    assert argv[-1] == "*S-1-5-18:(OI)(CI)F"


def test_no_system_directory_is_a_warning_and_nothing_runs(monkeypatch):
    def unknown() -> str:
        raise OSError("GetSystemDirectory failed (win32 error 8)")

    monkeypatch.setattr(runfile, "system_icacls", unknown)
    calls: list[list[str]] = []

    problem = runfile.restrict_to_owner(
        Path("run.json"), windows=True, sid="S-1", run=_recording_run(calls)
    )

    assert "could not make run.json private to you" in problem
    assert calls == []


@pytest.mark.skipif(sys.platform != "win32", reason="the system directory is Windows-only")
def test_the_system_icacls_is_the_one_in_the_system_directory():
    found = Path(runfile.system_icacls())

    assert found.is_absolute()
    assert found.name.lower() == "icacls.exe"
    expected = Path(os.environ["SYSTEMROOT"]) / "System32" / "icacls.exe"
    assert os.path.normcase(found) == os.path.normcase(expected)
    assert found.is_file()
