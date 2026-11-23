"""Owner-only folders on Windows (#53): ensure_private_dir sets a protected access list.

No test runs ``icacls`` for real: the Windows path goes through a fake runner or a fake
``restrict_to_owner``. Folders are temporary.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from polder_sdk import paths, runfile

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="access lists are Windows-only")
FAKE_SID = "S-1-5-21-1000-1000-1000-1001"


@pytest.fixture(autouse=True)
def _fresh_record(monkeypatch):
    monkeypatch.setattr(paths, "_UNRESTRICTED", {})


def test_every_folder_it_creates_is_restricted_outermost_first(tmp_path):
    calls: list[Path] = []
    target = tmp_path / "data" / "logs" / "api"

    paths.ensure_private_dir(target, windows=True, restrict=lambda p: calls.append(p) or "")

    assert target.is_dir()
    assert calls == [tmp_path / "data", tmp_path / "data" / "logs", target]


def test_an_existing_folder_is_left_as_it_is(tmp_path):
    calls: list[Path] = []

    paths.ensure_private_dir(tmp_path, windows=True, restrict=lambda p: calls.append(p) or "")

    assert calls == []


def test_without_the_sdk_the_folder_is_reported_not_silently_left_open(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "polder_sdk.runfile", None)

    problem = paths._restrict_to_owner(tmp_path)

    assert "could not make" in problem
    assert "not importable" in problem


@windows_only
def test_a_failure_is_reported_through_private_dir_problems(tmp_path):
    target = tmp_path / "data"

    paths.ensure_private_dir(target, restrict=lambda p: f"could not make {p} private to you")

    assert paths.private_dir_problems(target) == [f"could not make {target} private to you"]
    # The folder pytest made is not one this process failed on (its access list is not read).
    assert paths.private_dir_problems(tmp_path, read_acl=lambda _p: []) == []


@windows_only
def test_the_data_directory_and_its_folders_get_icacls_with_inheritance_removed(
    tmp_path, monkeypatch
):
    seen: list[list[str]] = []
    original = runfile.restrict_to_owner

    def fake_run(argv, **_kwargs):
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(
        runfile,
        "restrict_to_owner",
        lambda path, **kw: original(path, sid=FAKE_SID, run=fake_run, **kw),
    )
    data = tmp_path / "Polder"

    paths.ensure_data_dir({paths.ENV_DATA_DIR: str(data)})

    targets = [Path(argv[1]) for argv in seen]
    assert targets == [data, *(data / name for name in paths.TOP_LEVEL_DIRS)]
    for argv in seen:
        assert argv[0] == runfile.system_icacls()
        assert argv[2:] == [
            "/inheritance:r",
            "/remove:g",
            "*S-1-5-18",
            "*S-1-5-32-544",
            "*S-1-3-4",
            "/grant:r",
            f"*{FAKE_SID}:(OI)(CI)F",
        ]
    # icacls did not really run: only the record of failures is checked here.
    assert paths.private_dir_problems(data, read_acl=lambda _p: []) == []


@windows_only
def test_an_icacls_failure_becomes_a_warning(tmp_path, monkeypatch):
    original = runfile.restrict_to_owner

    def failing_run(argv, **_kwargs):
        return subprocess.CompletedProcess(argv, 5, "", "Access is denied.")

    monkeypatch.setattr(
        runfile,
        "restrict_to_owner",
        lambda path, **kw: original(path, sid=FAKE_SID, run=failing_run, **kw),
    )
    data = tmp_path / "Polder"

    paths.ensure_data_dir({paths.ENV_DATA_DIR: str(data)})

    config = data / paths.CONFIG_DIR_NAME
    assert paths.private_dir_problems(config) == [
        f"could not make {config} private to you (icacls exit code 5)"
    ]


# ---------------------------------------------------------------------------
# private_dir_problems reads the access list on Windows (#52, W1)
# ---------------------------------------------------------------------------


def test_on_windows_an_access_list_open_to_others_is_reported(tmp_path):
    seen: list[Path] = []

    def read_acl(path: Path) -> list[str]:
        seen.append(path)
        return [f"{path} is also open to SYSTEM"]

    problems = paths.private_dir_problems(tmp_path, windows=True, read_acl=read_acl)

    assert problems == [f"{tmp_path} is also open to SYSTEM"]
    assert seen == [tmp_path]


def test_on_windows_a_missing_folder_has_no_problems_and_is_not_read(tmp_path):
    def read_acl(path: Path) -> list[str]:
        raise AssertionError(f"read {path}")

    assert paths.private_dir_problems(tmp_path / "missing", windows=True, read_acl=read_acl) == []


def test_on_windows_a_failed_restriction_is_reported_before_the_access_list(tmp_path):
    target = tmp_path / "data"
    paths.ensure_private_dir(target, windows=True, restrict=lambda p: f"could not make {p} private")

    problems = paths.private_dir_problems(target, windows=True, read_acl=lambda _p: ["other"])

    assert problems == [f"could not make {target} private"]


def test_on_windows_the_access_list_is_read_through_the_sdk(tmp_path, monkeypatch):
    monkeypatch.setattr(runfile, "folder_access_problems", lambda path: [f"{path}: open"])

    assert paths.private_dir_problems(tmp_path, windows=True) == [f"{tmp_path}: open"]


def test_on_windows_without_the_sdk_the_access_list_is_not_read(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "polder_sdk.runfile", None)

    assert paths.private_dir_problems(tmp_path, windows=True) == []
