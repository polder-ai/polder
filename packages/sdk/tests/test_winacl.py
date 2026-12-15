"""``python -m polder_sdk.winacl``: owner and access list of one file for the gateway (#453).

The JSON shape and the error exits run on every system with runfile's ctypes reads replaced;
the Windows-only tests read a real temporary file.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from polder_sdk import runfile, winacl

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="access lists are Windows-only")
USER = "S-1-5-21-1000-1000-1000-1001"
PRIVATE = f"D:P(A;;FA;;;{USER})"


@pytest.fixture
def fake_windows(monkeypatch):
    """Replace runfile's ctypes reads with fixed answers; returns the dict to change them."""
    answers: dict[str, object] = {"owned": True, "dacl": PRIVATE, "sid": USER}

    def answer(key: str) -> object:
        value = answers[key]
        if isinstance(value, OSError):
            raise value
        return value

    monkeypatch.setattr(runfile, "_owned_by_you", lambda path: answer("owned"))
    monkeypatch.setattr(runfile, "_dacl_sddl", lambda path: answer("dacl"))
    monkeypatch.setattr(runfile, "current_user_sid", lambda: answer("sid"))
    return answers


def test_prints_owner_access_list_and_sid_as_one_json_line(fake_windows, tmp_path, capsys):
    assert winacl.main([str(tmp_path / "admin-token")], windows=True) == 0

    out = capsys.readouterr().out
    assert out.count("\n") == 1
    assert json.loads(out) == {"owned_by_you": True, "dacl": PRIVATE, "sid": USER}


def test_a_file_owned_by_someone_else_says_so(fake_windows, tmp_path, capsys):
    fake_windows["owned"] = False

    assert winacl.main([str(tmp_path / "admin-token")], windows=True) == 0

    assert json.loads(capsys.readouterr().out)["owned_by_you"] is False


@pytest.mark.parametrize("key", ["owned", "dacl", "sid"])
def test_a_read_that_fails_exits_2_without_output(fake_windows, key, tmp_path, capsys):
    fake_windows[key] = OSError("win32 error 5")
    path = tmp_path / "secret-name"

    assert winacl.main([str(path)], windows=True) == winacl.EXIT_ERROR

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "win32 error 5" in captured.err
    assert "secret-name" not in captured.err, "the path is not echoed"


def test_an_access_list_in_another_form_exits_2(fake_windows, tmp_path, capsys):
    fake_windows["dacl"] = "O:BAG:SY"

    assert winacl.main([str(tmp_path / "admin-token")], windows=True) == winacl.EXIT_ERROR
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("argv", [[], [""], ["a", "b"]])
def test_anything_but_one_path_exits_2(fake_windows, argv, capsys):
    assert winacl.main(argv, windows=True) == winacl.EXIT_ERROR
    assert capsys.readouterr().out == ""


def test_off_windows_it_exits_2(fake_windows, tmp_path, capsys):
    assert winacl.main([str(tmp_path / "admin-token")], windows=False) == winacl.EXIT_ERROR

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Windows only" in captured.err


@pytest.mark.skipif(sys.platform == "win32", reason="the real reads work on Windows")
def test_the_real_reads_fail_off_windows(tmp_path, capsys):
    """Without the platform override the module refuses, and runfile's stubs raise too."""
    assert winacl.main([str(tmp_path / "admin-token")]) == winacl.EXIT_ERROR
    with pytest.raises(OSError, match="Windows only"):
        runfile.owned_by_you(tmp_path)
    with pytest.raises(OSError, match="Windows only"):
        runfile.dacl_sddl(tmp_path)


@windows_only
def test_a_new_temporary_file_is_owned_by_this_user(tmp_path, capsys):
    path = tmp_path / "admin-token"
    path.write_text("x", encoding="utf-8")

    assert winacl.main([str(path)]) == 0

    result = json.loads(capsys.readouterr().out)
    assert result["owned_by_you"] is True
    assert result["dacl"].startswith("D:")
    assert result["sid"] == runfile.current_user_sid()


@windows_only
def test_runs_as_an_isolated_module(tmp_path):
    """The way the gateway calls it: ``python -I -m polder_sdk.winacl <path>``."""
    path = tmp_path / "admin-token"
    path.write_text("x", encoding="utf-8")

    result = subprocess.run(
        [sys.executable, "-I", "-m", "polder_sdk.winacl", str(path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        env={**os.environ},
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["owned_by_you"] is True


@windows_only
def test_a_missing_file_exits_2(tmp_path, capsys):
    assert winacl.main([str(tmp_path / "missing")]) == winacl.EXIT_ERROR
    assert capsys.readouterr().out == ""


def test_read_acl_takes_a_path(fake_windows):
    assert winacl.read_acl(Path("C:/x"))["sid"] == USER
