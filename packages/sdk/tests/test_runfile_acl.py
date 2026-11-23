"""Who else a folder's access list lets in, on Windows (#52, W1).

The SDDL parser is pure and runs on every system with synthetic access lists. The Windows-only
tests read real access lists of temporary folders, and one runs the system ``icacls`` on a
temporary folder.
"""

from __future__ import annotations

import os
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
