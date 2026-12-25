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
#: What CPython 3.12.4+ gives a folder made with os.mkdir(path, 0o700) on Windows
#: (CVE-2024-4030).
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
# Aliases and entry types the parser must not guess at
# ---------------------------------------------------------------------------


def _resolve(table: dict[str, str]):
    return lambda alias: table.get(alias)


def test_an_alias_that_resolves_to_the_user_is_the_user():
    sddl = "D:P(A;OICI;FA;;;LA)"

    assert runfile.sddl_other_trustees(sddl, USER, resolve=_resolve({"LA": USER})) == []
    assert runfile.sddl_other_trustees(sddl, USER) == ["LA"]


def test_an_alias_that_resolves_to_another_account_is_named_by_its_sid():
    other = "S-1-5-21-9-9-9-513"
    sddl = f"D:P(A;OICI;FA;;;{USER})(A;OICI;FR;;;DU)"

    assert runfile.sddl_other_trustees(sddl, USER, resolve=_resolve({"DU": other})) == [other]


def test_pythons_default_with_the_user_as_an_alias_is_still_the_default():
    sddl = CPYTHON_0700 + "(A;OICI;FA;;;LA)"

    assert runfile.is_python_mkdir_default(sddl, USER, resolve=_resolve({"LA": USER})) is True
    assert runfile.is_python_mkdir_default(sddl, USER) is False


@pytest.mark.parametrize(
    "ace", ["(AU;SA;FA;;;WD)", "(ML;;NW;;;LW)", "(AL;;FA;;;WD)", "(SP;;;;;WD)", "(Q;;FA;;;WD)"]
)
def test_an_unknown_entry_type_in_the_access_list_fails_closed(ace):
    assert runfile.sddl_other_trustees(f"D:P(A;;FA;;;{USER}){ace}", USER) is None


@pytest.mark.parametrize(
    "ace",
    ["(D;;FA;;;WD)", "(OD;;CC;bf967aba-0de6-11d0-a285-00aa003049e2;;WD)", "(XD;;FA;;;WD;(x))"],
)
def test_deny_entries_of_every_kind_grant_nothing(ace):
    sddl = f"D:P(A;;FA;;;{USER}){ace}"

    expected = None if "(x)" in ace else []  # a conditional entry has nested parentheses
    assert runfile.sddl_other_trustees(sddl, USER) == expected


# ---------------------------------------------------------------------------
# folder_access_problems: the message and its commands
# ---------------------------------------------------------------------------


def _problems(path: Path, sddl: str, *, sid: str = USER, **kwargs) -> list[str]:
    defaults = {"owned": lambda _p: True, "resolve": lambda _a: None}
    return runfile.folder_access_problems(
        path, sid=sid, read=lambda _p: sddl, **{**defaults, **kwargs}
    )


def _runnable(problem: str, command: str) -> bool:
    """The command stands on its own: a space before, and the end or ' ;' after it."""
    return f" {command} ;" in problem or problem.endswith(f" {command}")


def test_the_repair_command_is_one_folder_and_never_follows_junctions(tmp_path):
    assert runfile.icacls_repair_command(tmp_path, USER) == (
        f'icacls "{tmp_path}" /grant:r "*{USER}:(OI)(CI)F" '
        "/remove:g *S-1-5-18 *S-1-5-32-544 *S-1-3-4"
    )


def test_extra_accounts_are_named_with_a_repair_command(tmp_path):
    [problem] = _problems(tmp_path, CPYTHON_0700)

    assert str(tmp_path) in problem
    assert "SYSTEM, Administrators, OWNER RIGHTS" in problem
    assert _runnable(problem, runfile.icacls_repair_command(tmp_path, USER))


def test_only_the_three_standard_accounts_get_the_leave_it_to_you_wording(tmp_path):
    [problem] = _problems(tmp_path, CPYTHON_0700)

    assert "to leave it to you alone, run:" in problem
    assert "by hand" not in problem


def test_another_account_is_named_with_the_command_to_remove_it_by_hand(tmp_path):
    [problem] = _problems(tmp_path, CPYTHON_0700 + "(A;OICI;FR;;;BU)")

    assert "also open to SYSTEM, Administrators, OWNER RIGHTS, Users" in problem
    assert "to leave it to you alone" not in problem
    assert _runnable(problem, runfile.icacls_repair_command(tmp_path, USER))
    assert _runnable(problem, f'icacls "{tmp_path}" /remove:g *S-1-5-32-545')
    assert "/inheritance:r" not in problem
    assert "troubleshooting" in problem.lower()


def test_an_inherited_entry_is_named_with_the_command_to_stop_inheriting(tmp_path):
    [problem] = _problems(tmp_path, f"D:AI(A;OICI;FA;;;{USER})(A;OICIID;FA;;;SY)")

    assert "also open to SYSTEM" in problem
    assert "to leave it to you alone" not in problem
    assert _runnable(problem, runfile.icacls_repair_command(tmp_path, USER))
    assert _runnable(problem, f'icacls "{tmp_path}" /inheritance:r')
    assert "/remove:g *S-1-5-18" not in problem.replace(
        runfile.icacls_repair_command(tmp_path, USER), ""
    )


def test_an_alias_resolved_to_another_account_gets_a_command_by_sid(tmp_path):
    other = "S-1-5-21-9-9-9-513"

    [problem] = _problems(
        tmp_path, CPYTHON_0700 + "(A;OICI;FR;;;DU)", resolve=_resolve({"DU": other})
    )

    assert _runnable(problem, f'icacls "{tmp_path}" /remove:g *{other}')
    assert "<account>" not in problem


def test_an_alias_that_cannot_be_resolved_is_named_without_a_command(tmp_path):
    [problem] = _problems(tmp_path, CPYTHON_0700 + "(A;OICI;FR;;;ZZ)")

    assert "ZZ" in problem
    assert "*ZZ" not in problem
    assert "<account>" not in problem
    assert "Security tab" in problem
    assert _runnable(problem, runfile.icacls_repair_command(tmp_path, USER))


def test_the_repair_command_never_removes_the_user_itself(tmp_path):
    [problem] = _problems(tmp_path, "D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)", sid="S-1-5-18")

    assert "Administrators" in problem
    assert problem.endswith("/remove:g *S-1-5-32-544 *S-1-3-4")
    assert "*S-1-5-18 " not in problem


def test_a_folder_only_the_user_can_open_has_no_problems(tmp_path):
    assert _problems(tmp_path, f"D:PAI(A;OICI;FA;;;{USER})") == []


def test_an_unreadable_access_list_is_a_problem(tmp_path):
    def unreadable(_path: Path) -> str:
        raise OSError("win32 error 5")

    assert runfile.folder_access_problems(
        tmp_path, sid=USER, read=unreadable, owned=lambda _p: True
    ) == [f"could not read the permissions of {tmp_path} (win32 error 5)"]


def test_an_access_list_that_cannot_be_checked_is_a_problem(tmp_path):
    sddl = f"D:P(A;OICI;FA;;;{USER})(XA;;FA;;;WD;(Member_of {{SID(BA)}}))"

    [problem] = _problems(tmp_path, sddl)

    assert "cannot check" in problem
    assert _runnable(problem, f'icacls "{tmp_path}"')


def test_a_folder_owned_by_another_account_is_a_problem(tmp_path):
    problems = _problems(
        tmp_path,
        f"D:PAI(A;OICI;FA;;;{USER})",
        owned=lambda _p: False,
        administrators=lambda _p: False,
    )

    assert problems == [f"{tmp_path} is not owned by you"]


def test_a_private_folder_an_elevated_run_made_has_no_problems(tmp_path):
    problems = _problems(
        tmp_path,
        f"D:PAI(A;OICI;FA;;;{USER})",
        owned=lambda _p: False,
        administrators=lambda _p: True,
    )

    assert problems == []


def test_the_access_list_of_an_administrators_folder_is_still_read(tmp_path):
    [problem] = _problems(
        tmp_path,
        f"D:PAI(A;OICI;FA;;;{USER})(A;OICI;FR;;;BU)",
        owned=lambda _p: False,
        administrators=lambda _p: True,
    )

    assert "is also open to Users" in problem


def test_a_folder_whose_owner_cannot_be_read_is_a_problem(tmp_path):
    def unreadable(_path: Path) -> bool:
        raise OSError("its owner cannot be read (win32 error 5)")

    problems = _problems(tmp_path, f"D:PAI(A;OICI;FA;;;{USER})", owned=unreadable)

    assert problems == [f"{tmp_path}: its owner cannot be read (win32 error 5)"]


@pytest.mark.parametrize("name", ["a$b", "a`b", "a%b%", "a\u201cb", "a\u201db", "a\u201eb"])
@pytest.mark.parametrize(
    "sddl",
    [
        CPYTHON_0700,
        CPYTHON_0700 + "(A;OICI;FR;;;BU)",
        f"D:P(A;OICI;FA;;;{USER})(XA;;FA;;;WD;(Member_of {{SID(BA)}}))",
    ],
)
def test_a_path_a_shell_would_change_gets_no_command(tmp_path, name, sddl):
    [problem] = _problems(tmp_path / name, sddl)

    assert "icacls" not in problem
    assert "Troubleshooting" in problem


def test_outside_windows_the_access_list_cannot_be_read(tmp_path):
    if sys.platform == "win32":
        pytest.skip("the stub exists outside Windows only")
    with pytest.raises(OSError, match="Windows only"):
        runfile._dacl_sddl(tmp_path)


@windows_only
def test_windows_resolves_the_aliases_sddl_writes():
    assert runfile._resolve_alias("BA") == "S-1-5-32-544"
    local_admin = runfile._resolve_alias("LA")
    assert local_admin is not None
    assert local_admin.startswith("S-1-5-21-")
    assert local_admin.endswith("-500")
    assert runfile._resolve_alias("ZZ") is None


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
# repair_python_default: only Python's default, only on the user's own folder
# ---------------------------------------------------------------------------


def _recording_run(calls: list[list[str]], code: int = 0):
    def run(argv, **_kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, code, "", "")

    return run


def _repair(path: Path, sddl: str, calls: list[list[str]], code: int = 0, **kwargs) -> str:
    defaults = {"owned": lambda _p: True, "resolve": lambda _a: None}
    return runfile.repair_python_default(
        path,
        sid=USER,
        read=lambda _p: sddl,
        run=_recording_run(calls, code),
        **{**defaults, **kwargs},
    )


def test_pythons_default_is_reset_to_the_user_alone(tmp_path, monkeypatch):
    monkeypatch.setattr(runfile, "system_icacls", lambda: "icacls")
    calls: list[list[str]] = []

    assert _repair(tmp_path, CPYTHON_0700, calls) == ""
    assert calls == [runfile.icacls_owner_only(tmp_path, USER, folder=True, program="icacls")]


def test_pythons_default_with_the_user_as_an_alias_is_repaired(tmp_path, monkeypatch):
    monkeypatch.setattr(runfile, "system_icacls", lambda: "icacls")
    calls: list[list[str]] = []

    _repair(tmp_path, CPYTHON_0700 + "(A;OICI;FA;;;LA)", calls, resolve=_resolve({"LA": USER}))

    assert len(calls) == 1


@pytest.mark.parametrize(
    "sddl", [CPYTHON_0700 + "(A;OICI;FA;;;BU)", f"D:PAI(A;OICI;FA;;;{USER})", "not sddl"]
)
def test_any_other_access_list_is_left_alone(tmp_path, sddl):
    calls: list[list[str]] = []

    assert _repair(tmp_path, sddl, calls) == ""
    assert calls == []


def test_a_folder_owned_by_another_account_is_left_alone(tmp_path):
    calls: list[list[str]] = []

    assert _repair(tmp_path, CPYTHON_0700, calls, owned=lambda _p: False) == ""
    assert calls == []


def test_a_folder_whose_owner_cannot_be_read_is_left_alone(tmp_path):
    def unreadable(_path: Path) -> bool:
        raise OSError("its owner cannot be read (win32 error 5)")

    calls: list[list[str]] = []

    assert _repair(tmp_path, CPYTHON_0700, calls, owned=unreadable) == ""
    assert calls == []


def test_an_unreadable_access_list_is_left_for_the_report(tmp_path):
    def unreadable(_path: Path) -> str:
        raise OSError("win32 error 5")

    calls: list[list[str]] = []

    assert (
        runfile.repair_python_default(
            tmp_path, sid=USER, read=unreadable, run=_recording_run(calls), owned=lambda _p: True
        )
        == ""
    )
    assert calls == []


def test_a_failed_repair_says_why(tmp_path, monkeypatch):
    monkeypatch.setattr(runfile, "system_icacls", lambda: "icacls")

    problem = _repair(tmp_path, CPYTHON_0700, [], code=5)

    assert problem == f"could not make {tmp_path} private to you (icacls exit code 5)"


# ---------------------------------------------------------------------------
# Real access lists (Windows)
# ---------------------------------------------------------------------------


def _others(sddl: str, user: str) -> list[str] | None:
    """Who else ``sddl`` lets in, read as Polder reads it: an alias Windows resolves to the user
    is the user (a runner may run as the built-in Administrator, which SDDL writes as ``LA``)."""
    return runfile.sddl_other_trustees(sddl, user, resolve=runfile._resolve_alias)


def _names_the_user(sddl: str, user: str) -> bool:
    """Whether an allow entry of ``sddl`` names ``user``, by SID or by an alias of it."""
    nobody = "S-1-0-0"  # the NULL SID: no entry is for it, so every account is listed
    return user.upper() in (_others(sddl, nobody) or [])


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
        assert _others(runfile._dacl_sddl(folder), user) == [], folder
        assert paths.private_dir_problems(folder) == [], folder
    assert _others(runfile._dacl_sddl(created), user) == []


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
        assert _others(sddl, user) == [], folder
        assert _names_the_user(sddl, user), folder
        assert paths.private_dir_problems(folder) == [], folder
    filesystem = agents / "filesystem"
    assert _others(runfile._dacl_sddl(filesystem), user) == []
    assert _others(runfile._dacl_sddl(created), user) == []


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


# ---------------------------------------------------------------------------
# A run file an elevated run left behind, read without elevation
# ---------------------------------------------------------------------------


def _icacls(path: Path, *args: str) -> int:
    return subprocess.run(
        [runfile.system_icacls(), str(path), *args], capture_output=True, check=False
    ).returncode


@pytest.fixture
def elevated_run_file(tmp_path, monkeypatch):
    """A run file owned by Administrators, read by a process whose default owner is the user."""
    path = tmp_path / "Polder" / "run.json"
    runfile.write_run_file(path, runfile.RunInfo(pid=os.getpid(), port=1, token="t" * 43))
    if _icacls(path, "/setowner", "*S-1-5-32-544") != 0:
        pytest.skip("only an elevated administrator can give a file to Administrators")
    user_only = runfile._token_sids()[:1]  # without elevation the default owner is the user
    monkeypatch.setattr(runfile, "_token_sids", lambda: user_only)
    assert runfile._owned_by_you(path) is False
    return path


@windows_only
def test_a_run_file_an_elevated_run_wrote_is_read_and_removed(elevated_run_file):
    found = runfile.read_run_file(elevated_run_file)

    assert found is not None
    assert runfile.private_file_problems(elevated_run_file) == []
    assert runfile.remove_run_file(elevated_run_file, found.pid, found.token) is True


@windows_only
def test_a_run_file_of_administrators_others_can_read_is_refused(elevated_run_file):
    assert _icacls(elevated_run_file, "/grant", "*S-1-5-32-545:R") == 0

    with pytest.raises(runfile.RunFileUnsafe, match="not owned by you"):
        runfile.read_run_file(elevated_run_file)


@windows_only
def test_a_run_file_of_another_owner_is_refused(elevated_run_file):
    if _icacls(elevated_run_file, "/setowner", "*S-1-5-18") != 0:
        pytest.skip("this account cannot give a file to SYSTEM")

    with pytest.raises(runfile.RunFileUnsafe, match="not owned by you"):
        runfile.read_run_file(elevated_run_file)


@windows_only
def test_a_data_folder_an_elevated_run_made_is_yours_while_it_is_private(tmp_path, monkeypatch):
    folder = tmp_path / "Polder"
    paths.ensure_private_dir(folder)
    if _icacls(folder, "/setowner", "*S-1-5-32-544") != 0:
        pytest.skip("only an elevated administrator can give a folder to Administrators")
    user_only = runfile._token_sids()[:1]  # without elevation the default owner is the user
    monkeypatch.setattr(runfile, "_token_sids", lambda: user_only)
    assert runfile._owned_by_you(folder) is False

    assert paths.private_dir_problems(folder) == []

    assert _icacls(folder, "/grant", "*S-1-5-32-545:R") == 0
    owner, access = paths.private_dir_problems(folder)
    assert owner == f"{folder} is not owned by you"
    assert "Users" in access

    assert _icacls(folder, "/remove:g", "*S-1-5-32-545") == 0
    if _icacls(folder, "/setowner", "*S-1-5-18") != 0:
        pytest.skip("this account cannot give a folder to SYSTEM")
    assert paths.private_dir_problems(folder) == [f"{folder} is not owned by you"]
