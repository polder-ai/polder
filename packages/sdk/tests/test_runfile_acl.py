"""Who else a folder's access list lets in, on Windows (#52, W1).

The SDDL parser is pure and runs on every system with synthetic access lists. The Windows-only
tests read real access lists of temporary folders, and one runs the system ``icacls`` on a
temporary folder.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from polder_sdk import paths, runfile

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="access lists are Windows-only")
USER = "S-1-5-21-1000-1000-1000-1001"
#: What CPython 3.13+ gives a folder made with os.mkdir(path, 0o700) on Windows.
CPYTHON_0700 = "D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;FA;;;OW)"


@pytest.fixture(autouse=True)
def _fresh_record(monkeypatch):
    monkeypatch.setattr(paths, "_UNRESTRICTED", {})


# ---------------------------------------------------------------------------
# sddl_other_trustees: pure, every system
# ---------------------------------------------------------------------------


def test_the_folder_cpython_makes_with_mode_0700_is_open_to_three_accounts():
    assert runfile.sddl_other_trustees(CPYTHON_0700, USER) == [
        "SYSTEM",
        "Administrators",
        "OWNER RIGHTS",
    ]


def test_a_protected_list_that_grants_only_the_user_is_clean():
    assert runfile.sddl_other_trustees(f"D:PAI(A;OICI;FA;;;{USER})", USER) == []


def test_an_inherited_entry_for_someone_else_counts():
    sddl = f"D:AI(A;OICI;FA;;;{USER})(A;OICIID;FA;;;BU)"

    assert runfile.sddl_other_trustees(sddl, USER) == ["Users"]


def test_an_inherit_only_entry_counts_too():
    sddl = f"D:P(A;OICI;FA;;;{USER})(A;OICIIO;GA;;;CO)"

    assert runfile.sddl_other_trustees(sddl, USER) == ["CREATOR OWNER"]


def test_a_deny_entry_grants_nothing():
    assert runfile.sddl_other_trustees(f"D:P(D;;FA;;;WD)(A;OICI;FA;;;{USER})", USER) == []


def test_no_access_list_at_all_lets_everyone_in():
    assert runfile.sddl_other_trustees("D:NO_ACCESS_CONTROL", USER) == ["Everyone"]


def test_an_entry_with_nested_parentheses_cannot_be_read_and_fails_closed():
    sddl = f"D:P(A;OICI;FA;;;{USER})(XA;;FA;;;WD;(Member_of {{SID(BA)}}))"

    assert runfile.sddl_other_trustees(sddl, USER) is None


@pytest.mark.parametrize(
    "sddl",
    ["", "not sddl", f"D:P(A;OICI;FA;;;{USER})junk", "D:P(A;;FA)", "O:BAD:P(A;;FA;;;WD"],
)
def test_text_that_is_not_an_access_list_fails_closed(sddl):
    assert runfile.sddl_other_trustees(sddl, USER) is None


def test_a_trailing_audit_part_is_accepted():
    sddl = f"D:P(A;OICI;FA;;;{USER})S:AI(AU;SA;FA;;;WD)"

    assert runfile.sddl_other_trustees(sddl, USER) == []


def test_owner_and_group_before_the_access_list_are_skipped():
    sddl = f"O:{USER}G:DUD:P(A;OICI;FA;;;{USER})(A;;FA;;;SY)"

    assert runfile.sddl_other_trustees(sddl, USER) == ["SYSTEM"]


def test_a_user_running_as_system_is_not_someone_else():
    assert runfile.sddl_other_trustees("D:P(A;;FA;;;SY)", "S-1-5-18") == []


def test_an_object_entry_names_its_trustee_in_the_sixth_field():
    sddl = f"D:P(A;;FA;;;{USER})(OA;;CC;bf967aba-0de6-11d0-a285-00aa003049e2;;AU)"

    assert runfile.sddl_other_trustees(sddl, USER) == ["Authenticated Users"]


def test_an_unknown_account_is_named_by_its_sid_once():
    other = "S-1-5-21-9-9-9-1002"
    sddl = f"D:P(A;;FA;;;{USER})(A;OICI;FA;;;{other})(A;;FR;;;{other})"

    assert runfile.sddl_other_trustees(sddl, USER) == [other]


# ---------------------------------------------------------------------------
# folder_access_problems: the message and its repair command
# ---------------------------------------------------------------------------


def test_extra_accounts_are_named_with_a_repair_command(tmp_path):
    [problem] = runfile.folder_access_problems(tmp_path, sid=USER, read=lambda _p: CPYTHON_0700)

    assert str(tmp_path) in problem
    assert "SYSTEM, Administrators, OWNER RIGHTS" in problem
    assert (
        f'icacls "{tmp_path}" /grant:r "*{USER}:(OI)(CI)F" '
        "/remove:g *S-1-5-18 *S-1-5-32-544 *S-1-3-4 /T /C"
    ) in problem


def test_only_the_three_standard_accounts_get_the_leave_it_to_you_wording(tmp_path):
    [problem] = runfile.folder_access_problems(tmp_path, sid=USER, read=lambda _p: CPYTHON_0700)

    assert "to leave it to you alone, run:" in problem
    assert "by hand" not in problem


def test_another_account_is_named_with_the_command_to_remove_it_by_hand(tmp_path):
    sddl = CPYTHON_0700 + "(A;OICI;FR;;;BU)"

    [problem] = runfile.folder_access_problems(tmp_path, sid=USER, read=lambda _p: sddl)

    assert "also open to SYSTEM, Administrators, OWNER RIGHTS, Users" in problem
    assert "to leave it to you alone" not in problem
    assert runfile.icacls_repair_command(tmp_path, USER) in problem
    assert f'icacls "{tmp_path}" /remove:g *S-1-5-32-545' in problem
    assert "/inheritance:r" not in problem
    assert "troubleshooting" in problem.lower()


def test_an_inherited_entry_is_named_with_the_command_to_stop_inheriting(tmp_path):
    sddl = f"D:AI(A;OICI;FA;;;{USER})(A;OICIID;FA;;;SY)"

    [problem] = runfile.folder_access_problems(tmp_path, sid=USER, read=lambda _p: sddl)

    assert "also open to SYSTEM" in problem
    assert "to leave it to you alone" not in problem
    assert runfile.icacls_repair_command(tmp_path, USER) in problem
    assert f'icacls "{tmp_path}" /inheritance:r' in problem
    assert "/remove:g *S-1-5-18 " not in problem.replace(
        runfile.icacls_repair_command(tmp_path, USER), ""
    )


def test_the_repair_command_never_removes_the_user_itself(tmp_path):
    [problem] = runfile.folder_access_problems(
        tmp_path, sid="S-1-5-18", read=lambda _p: "D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)"
    )

    assert "Administrators" in problem
    assert "/remove:g *S-1-5-32-544 *S-1-3-4 /T /C" in problem
    assert "*S-1-5-18 " not in problem


def test_a_folder_only_the_user_can_open_has_no_problems(tmp_path):
    assert (
        runfile.folder_access_problems(
            tmp_path, sid=USER, read=lambda _p: f"D:PAI(A;OICI;FA;;;{USER})"
        )
        == []
    )


def test_an_unreadable_access_list_is_a_problem(tmp_path):
    def unreadable(_path: Path) -> str:
        raise OSError("win32 error 5")

    assert runfile.folder_access_problems(tmp_path, sid=USER, read=unreadable) == [
        f"could not read the permissions of {tmp_path} (win32 error 5)"
    ]


def test_an_access_list_that_cannot_be_checked_is_a_problem(tmp_path):
    sddl = f"D:P(A;OICI;FA;;;{USER})(XA;;FA;;;WD;(Member_of {{SID(BA)}}))"

    [problem] = runfile.folder_access_problems(tmp_path, sid=USER, read=lambda _p: sddl)

    assert "cannot check" in problem
    assert f'icacls "{tmp_path}"' in problem


def test_outside_windows_the_access_list_cannot_be_read(tmp_path):
    if sys.platform == "win32":
        pytest.skip("the stub exists outside Windows only")
    with pytest.raises(OSError, match="Windows only"):
        runfile._dacl_sddl(tmp_path)


# ---------------------------------------------------------------------------
# is_python_mkdir_default: pure, every system
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "sddl",
    [
        CPYTHON_0700,
        f"D:P(A;OICI;FA;;;{USER})(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;FA;;;OW)",
        f"D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;FA;;;OW)(A;OICI;FA;;;{USER})",
        "D:P(A;OICI;FA;;;OW)(A;OICI;FA;;;S-1-5-18)(A;OICI;FA;;;S-1-5-32-544)",
    ],
)
def test_pythons_mkdir_default_is_recognized_with_or_without_the_user(sddl):
    assert runfile.is_python_mkdir_default(sddl, USER) is True


@pytest.mark.parametrize(
    "sddl",
    [
        CPYTHON_0700 + "(A;OICI;FA;;;BU)",  # another account
        CPYTHON_0700 + "(A;OICI;FA;;;S-1-5-21-9-9-9-1002)",
        "D:AI(A;OICIID;FA;;;SY)(A;OICIID;FA;;;BA)(A;OICIID;FA;;;OW)",  # inherited
        "D:(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;FA;;;OW)",  # not protected
        "D:P(D;;FA;;;WD)(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;FA;;;OW)",  # a deny entry
        "D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)",  # no OWNER RIGHTS: not the known default
        "D:P(A;OICI;FR;;;SY)(A;OICI;FA;;;BA)(A;OICI;FA;;;OW)",  # other rights
        "D:P(A;CI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;FA;;;OW)",  # other inheritance
        CPYTHON_0700 + "(A;OICI;FA;;;SY)",  # twice
        CPYTHON_0700 + f"(A;OICI;FR;;;{USER})",  # the user, but not as Python's entries are
        CPYTHON_0700 + f"(XA;OICI;FA;;;{USER};(Member_of {{SID(BA)}}))",
        "D:NO_ACCESS_CONTROL",
        "",
        "not sddl",
        CPYTHON_0700 + "junk",
    ],
)
def test_anything_else_is_not_pythons_default(sddl):
    assert runfile.is_python_mkdir_default(sddl, USER) is False


def test_a_user_running_as_system_still_recognizes_the_default():
    assert runfile.is_python_mkdir_default(CPYTHON_0700, "S-1-5-18") is True


# ---------------------------------------------------------------------------
# repair_python_default: only Python's default is changed
# ---------------------------------------------------------------------------


def _recording_run(calls: list[list[str]], code: int = 0):
    def run(argv, **_kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, code, "", "")

    return run


def test_pythons_default_is_reset_to_the_user_alone(tmp_path, monkeypatch):
    monkeypatch.setattr(runfile, "system_icacls", lambda: "icacls")
    calls: list[list[str]] = []

    problem = runfile.repair_python_default(
        tmp_path, sid=USER, read=lambda _p: CPYTHON_0700, run=_recording_run(calls)
    )

    assert problem == ""
    assert calls == [runfile.icacls_owner_only(tmp_path, USER, folder=True, program="icacls")]


@pytest.mark.parametrize(
    "sddl", [CPYTHON_0700 + "(A;OICI;FA;;;BU)", f"D:PAI(A;OICI;FA;;;{USER})", "not sddl"]
)
def test_any_other_access_list_is_left_alone(tmp_path, sddl):
    calls: list[list[str]] = []

    problem = runfile.repair_python_default(
        tmp_path, sid=USER, read=lambda _p: sddl, run=_recording_run(calls)
    )

    assert problem == ""
    assert calls == []


def test_an_unreadable_access_list_is_left_for_the_report(tmp_path):
    def unreadable(_path: Path) -> str:
        raise OSError("win32 error 5")

    calls: list[list[str]] = []

    assert (
        runfile.repair_python_default(
            tmp_path, sid=USER, read=unreadable, run=_recording_run(calls)
        )
        == ""
    )
    assert calls == []


def test_a_failed_repair_says_why(tmp_path, monkeypatch):
    monkeypatch.setattr(runfile, "system_icacls", lambda: "icacls")

    problem = runfile.repair_python_default(
        tmp_path, sid=USER, read=lambda _p: CPYTHON_0700, run=_recording_run([], code=5)
    )

    assert problem == f"could not make {tmp_path} private to you (icacls exit code 5)"


# ---------------------------------------------------------------------------
# Real access lists (Windows)
# ---------------------------------------------------------------------------


@windows_only
def test_a_folder_made_with_mode_0700_is_reported_with_its_extra_accounts(tmp_path):
    folder = tmp_path / "made-0700"
    os.mkdir(folder, 0o700)
    others = runfile.sddl_other_trustees(runfile._dacl_sddl(folder), runfile.current_user_sid())
    if not others or "OWNER RIGHTS" not in others:
        pytest.skip("this Python's os.mkdir does not add OWNER RIGHTS (before 3.12.4)")

    [problem] = paths.private_dir_problems(folder)

    assert "OWNER RIGHTS" in problem
    assert f'icacls "{folder}"' in problem


@windows_only
def test_the_data_directory_ends_up_open_to_the_user_alone(tmp_path):
    data = tmp_path / "Polder"
    user = runfile.current_user_sid()

    paths.ensure_data_dir({paths.ENV_DATA_DIR: str(data)})
    created = data / paths.DB_DIR_NAME / "gateway.txt"
    created.write_text("synthetic\n", encoding="utf-8")

    for folder in (data, *(data / name for name in paths.TOP_LEVEL_DIRS)):
        assert runfile.sddl_other_trustees(runfile._dacl_sddl(folder), user) == [], folder
        assert paths.private_dir_problems(folder) == [], folder
    assert runfile.sddl_other_trustees(runfile._dacl_sddl(created), user) == []


def _made_by_setup_without_the_sdk(data: Path) -> None:
    """The data directory as setup leaves it when it runs under a Python without the SDK."""
    for folder in (data, *(data / name for name in paths.TOP_LEVEL_DIRS)):
        os.mkdir(folder, 0o700)
    # setup's _create_copy: ensure_private_dir(config/agents/filesystem) without the SDK.
    (data / paths.CONFIG_DIR_NAME / "agents" / "filesystem").mkdir(mode=0o700, parents=True)


@windows_only
def test_a_data_directory_setup_made_without_the_sdk_is_repaired(tmp_path):
    data = tmp_path / "Polder"
    _made_by_setup_without_the_sdk(data)
    user = runfile.current_user_sid()
    if not runfile.is_python_mkdir_default(runfile._dacl_sddl(data), user):
        pytest.skip("this Python's os.mkdir does not make the known default access list")

    paths.ensure_data_dir({paths.ENV_DATA_DIR: str(data)})
    created = data / paths.DB_DIR_NAME / "gateway.txt"
    created.write_text("synthetic\n", encoding="utf-8")

    agents = data / paths.CONFIG_DIR_NAME / "agents"
    for folder in (data, *(data / name for name in paths.TOP_LEVEL_DIRS), agents):
        sddl = runfile._dacl_sddl(folder)
        assert runfile.sddl_other_trustees(sddl, user) == [], folder
        assert user in sddl, folder
        assert paths.private_dir_problems(folder) == [], folder
    filesystem = agents / "filesystem"
    assert runfile.sddl_other_trustees(runfile._dacl_sddl(filesystem), user) == []
    assert runfile.sddl_other_trustees(runfile._dacl_sddl(created), user) == []


@windows_only
def test_a_folder_with_another_account_is_not_touched_and_still_reported(tmp_path):
    data = tmp_path / "Polder"
    _made_by_setup_without_the_sdk(data)
    if not runfile.is_python_mkdir_default(runfile._dacl_sddl(data), runfile.current_user_sid()):
        pytest.skip("this Python's os.mkdir does not make the known default access list")
    config = data / paths.CONFIG_DIR_NAME
    granted = subprocess.run(
        [runfile.system_icacls(), str(config), "/grant", "*S-1-5-32-545:(OI)(CI)R"],
        capture_output=True,
        check=False,
    )
    assert granted.returncode == 0
    before = runfile._dacl_sddl(config)
    assert "BU" in before

    paths.ensure_data_dir({paths.ENV_DATA_DIR: str(data)})

    assert runfile._dacl_sddl(config) == before
    [problem] = paths.private_dir_problems(config)
    assert "Users" in problem
    assert f'icacls "{config}"' in problem
    assert paths.private_dir_problems(data) == []


@windows_only
def test_a_config_subfolder_with_another_account_is_not_touched(tmp_path):
    data = tmp_path / "Polder"
    _made_by_setup_without_the_sdk(data)
    if not runfile.is_python_mkdir_default(runfile._dacl_sddl(data), runfile.current_user_sid()):
        pytest.skip("this Python's os.mkdir does not make the known default access list")
    filesystem = data / paths.CONFIG_DIR_NAME / "agents" / "filesystem"
    granted = subprocess.run(
        [runfile.system_icacls(), str(filesystem), "/grant", "*S-1-5-32-545:(OI)(CI)R"],
        capture_output=True,
        check=False,
    )
    assert granted.returncode == 0
    before = runfile._dacl_sddl(filesystem)

    paths.ensure_data_dir({paths.ENV_DATA_DIR: str(data)})

    assert runfile._dacl_sddl(filesystem) == before
