"""``python -m polder_sdk.winacl``: owner-only admin token files and data folders (#453).

The steps, their order, the exit codes and the diagnosis run on every system with a fake of the
Windows calls (``Api``); the Windows-only tests write and read real files in a temporary folder,
also the way the gateway calls the module (``-I``, a minimal environment, the token on stdin).
"""

from __future__ import annotations

import importlib
import io
import json
import os
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path, PureWindowsPath
from typing import Any

import pytest

from polder_sdk import runfile, winacl
from polder_sdk.winacl import Ace, FileIdentity, Security, Win32Error

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="access lists are Windows-only")
USER = "S-1-5-21-1000-1000-1000-1001"
OTHER = "S-1-5-21-1000-1000-1000-1002"
ADMINISTRATORS = "S-1-5-32-544"
TOKEN = "A" * 20 + "b-_9" * 6
TARGET = "C:\\Polder\\data\\admin-token"  # hygiene: allow
OWNER_ONLY = Security(owner=USER, aces=((0, USER),), sddl=f"O:{USER}D:P(A;;FA;;;{USER})")
#: A plain file (FILE_ATTRIBUTE_ARCHIVE) with a file index above 2**53, as NTFS gives out.
PLAIN = FileIdentity(volume=0xABCD1234, file_id=(0x0003_0000 << 32) | 0x0001_2345, attributes=0x20)
#: The handle the fake returns for ``read`` (``write`` gets 7).
READ_HANDLE = 9
#: The handle the fake returns for a folder opened with a link followed, or for ``limit``.
FOLDER_HANDLE = 11
#: The handle the fake returns for a path opened as itself (``folder``'s link check, ``mkdir``).
UNFOLLOWED_HANDLE = 13
SYSTEM = "S-1-5-18"
CREATOR_OWNER = "S-1-3-0"
OWNER_RIGHTS = "S-1-3-4"
AUTHENTICATED_USERS = "S-1-5-11"
#: A folder (FILE_ATTRIBUTE_DIRECTORY).
FOLDER = FileIdentity(volume=1, file_id=2, attributes=0x10)
#: What a folder Node.js just made in a profile inherits: SYSTEM, Administrators, the user, and
#: CREATOR OWNER (inherit only), all with INHERITED_ACE.
NEW_FOLDER_ACES = (
    Ace(0, 0x10 | 0x3, SYSTEM),
    Ace(0, 0x10 | 0x3, ADMINISTRATORS),
    Ace(0, 0x10 | 0x3, USER),
    Ace(0, 0x10 | 0x0B, CREATOR_OWNER),
)
#: What ``mkdir`` gives a new folder (CreateDirectoryW with this descriptor).
CREATED = Security(USER, ((0, USER),), f"O:{USER}D:P(A;OICI;FA;;;{USER})")
#: A junction or symbolic link to a folder (opened as itself).
LINK = FileIdentity(volume=1, file_id=3, attributes=0x10 | 0x400)


@dataclass
class FakeApi:
    """Records each Windows call; ``fail`` makes the named call raise. ``security`` is what the
    handle of ``write`` reads back, ``path_security`` and ``identity`` what the handle of ``read``
    (READ_HANDLE) reads."""

    security: Security = OWNER_ONLY
    path_security: Security = OWNER_ONLY
    identity: FileIdentity = PLAIN
    admin: bool = False
    folder_identity: FileIdentity = FOLDER
    folder_security: Security = OWNER_ONLY
    folder_aces: tuple[Ace, ...] = NEW_FOLDER_ACES
    limited: list[Ace] | None = None
    unfollowed_identity: FileIdentity = FOLDER
    unfollowed_security: Security = CREATED
    #: Folders that exist (for ``create_folder``); a drive root always does.
    folders: set[PureWindowsPath] = field(
        default_factory=lambda: {PureWindowsPath("C:\\Polder")}  # hygiene: allow
    )
    fail: dict[str, OSError] = field(default_factory=dict)
    calls: list[tuple[Any, ...]] = field(default_factory=list)
    deleting: bool = False

    def _call(self, name: str, *args: Any) -> None:
        self.calls.append((name, *args))
        if name in self.fail:
            raise self.fail[name]

    def current_sid(self) -> str:
        self._call("current_sid")
        return USER

    def create_private(self, path: PureWindowsPath, sid: str) -> int:
        self._call("create_private", path, sid)
        return 7

    def set_delete(self, handle: int, delete: bool) -> None:
        self._call("set_delete", handle, delete)
        self.deleting = delete

    def security_of_handle(self, handle: int) -> Security:
        self._call("security_of_handle", handle)
        if handle == FOLDER_HANDLE:
            return self.folder_security
        if handle == UNFOLLOWED_HANDLE:
            return self.unfollowed_security
        return self.path_security if handle == READ_HANDLE else self.security

    def write_all(self, handle: int, data: bytes) -> None:
        self._call("write_all", handle, data)

    def flush(self, handle: int) -> None:
        self._call("flush", handle)

    def rename(self, handle: int, target: PureWindowsPath, replace: bool) -> None:
        self._call("rename", handle, target, replace)

    def close(self, handle: int) -> None:
        self._call("close", handle)

    def open_existing(self, path: PureWindowsPath) -> int:
        self._call("open_existing", path)
        return READ_HANDLE

    def identity_of_handle(self, handle: int) -> FileIdentity:
        self._call("identity_of_handle", handle)
        if handle == UNFOLLOWED_HANDLE:
            return self.unfollowed_identity
        return self.folder_identity if handle == FOLDER_HANDLE else self.identity

    def administrators_member(self) -> bool:
        self._call("administrators_member")
        return self.admin

    def open_folder(self, path: PureWindowsPath, *, follow: bool, write_dac: bool = False) -> int:
        self._call("open_folder", path, follow, write_dac)
        return FOLDER_HANDLE if follow or write_dac else UNFOLLOWED_HANDLE

    def create_folder(self, path: PureWindowsPath, sid: str) -> None:
        # As CreateDirectoryW: one level only, never over an existing folder.
        self._call("create_folder", path, sid)
        if path in self.folders:
            raise Win32Error("CreateDirectoryW", winacl.ERROR_ALREADY_EXISTS)
        if path.parent.name and path.parent not in self.folders:
            raise Win32Error("CreateDirectoryW", winacl.ERROR_PATH_NOT_FOUND)
        self.folders.add(path)

    def limit_dacl(self, handle: int, sid: str, keep: Any) -> None:
        self._call("limit_dacl", handle, sid)
        # As the real call: the entries kept, then the account's own (OICI, full control).
        self.limited = [ace for ace in self.folder_aces if keep(ace)] + [Ace(0, 0x3, sid)]

    def names(self) -> list[str]:
        return [call[0] for call in self.calls]


@dataclass
class Result:
    code: int
    out: str
    err: str


def run(argv: list[str], api: FakeApi, token: bytes = TOKEN.encode() + b"\n") -> Result:
    out, err = io.StringIO(), io.StringIO()
    code = winacl.main(argv, windows=True, api=api, stdin=io.BytesIO(token), stdout=out, stderr=err)
    return Result(code, out.getvalue(), err.getvalue())


# --- write / replace ----------------------------------------------------------------------------


def test_write_creates_owner_only_checks_writes_then_renames_through_the_handle():
    api = FakeApi()

    result = run(["write", TARGET], api)

    assert result.code == winacl.EXIT_OK, result.err
    assert api.names() == [
        "current_sid",
        "create_private",
        "set_delete",
        "security_of_handle",
        "write_all",
        "flush",
        "set_delete",
        "rename",
        "close",
    ]
    _, temporary, sid = api.calls[1]
    # A new name next to the target, created for this account.
    assert temporary.parent == PureWindowsPath(TARGET).parent
    assert temporary.name.startswith(".admin-token.")
    assert temporary.name.endswith(".tmp")
    assert len(temporary.name) == len(".admin-token..tmp") + 16
    assert sid == USER
    # Marked for deletion before anything is written, the mark cleared only before the rename.
    assert api.calls[2] == ("set_delete", 7, True)
    assert api.calls[4] == ("write_all", 7, f"{TOKEN}\n".encode())
    assert api.calls[6] == ("set_delete", 7, False)
    # To the full target path, through the handle, never over an existing file.
    assert api.calls[7] == ("rename", 7, PureWindowsPath(TARGET), False)
    assert json.loads(result.out) == {
        "owner": USER,
        "dacl": f"D:P(A;;FA;;;{USER})",
        "grants_others": False,
        "sid": USER,
    }
    assert result.out.count("\n") == 1
    assert result.err == ""


def test_two_writes_use_different_temporary_names():
    first, second = FakeApi(), FakeApi()
    run(["write", TARGET], first)
    run(["write", TARGET], second)
    assert first.calls[1][1] != second.calls[1][1]


def test_replace_renames_over_the_old_file():
    api = FakeApi()

    assert run(["replace", TARGET], api).code == winacl.EXIT_OK

    assert ("rename", 7, PureWindowsPath(TARGET), True) in api.calls


@pytest.mark.parametrize("code", [winacl.ERROR_ALREADY_EXISTS, winacl.ERROR_FILE_EXISTS])
def test_write_never_overwrites_a_file_that_appeared_meanwhile(code):
    api = FakeApi(fail={"rename": Win32Error("SetFileInformationByHandle", code)})

    result = run(["write", TARGET], api)

    assert result.code == winacl.EXIT_EXISTS
    assert result.out == ""
    # The temporary file is deleted: marked again, then the handle closed.
    assert api.calls[-2:] == [("set_delete", 7, True), ("close", 7)]
    assert f"win32 error {code}" in result.err


def test_replace_says_when_the_old_file_is_held_open():
    api = FakeApi(fail={"rename": Win32Error("SetFileInformationByHandle", 32)})

    result = run(["replace", TARGET], api)

    assert result.code == winacl.EXIT_IN_USE
    assert api.calls[-2:] == [("set_delete", 7, True), ("close", 7)]


def test_replace_access_denied_is_a_plain_failure_not_in_use():
    """ERROR_ACCESS_DENIED may be permissions that refuse the rename, so not "held open"."""
    api = FakeApi(fail={"rename": Win32Error("SetFileInformationByHandle", 5)})

    result = run(["replace", TARGET], api)

    assert result.code == winacl.EXIT_ERROR
    assert "win32 error 5" in result.err
    assert api.calls[-2:] == [("set_delete", 7, True), ("close", 7)]


def test_write_access_denied_on_rename_is_an_error_not_in_use():
    api = FakeApi(fail={"rename": Win32Error("SetFileInformationByHandle", 5)})

    assert run(["write", TARGET], api).code == winacl.EXIT_ERROR


@pytest.mark.parametrize(
    ("label", "security", "reason"),
    [
        (
            "owned by Administrators",
            Security(ADMINISTRATORS, ((0, USER),), "O:BAD:P(A;;FA;;;S-x)"),
            "owned by S-1-5-32-544",
        ),
        (
            "an allow entry for another account",
            Security(USER, ((0, USER), (0, OTHER)), "O:S-xD:P(A;;FA;;;S-x)(A;;FA;;;S-y)"),
            f"an allow entry for {OTHER}",
        ),
        ("a null DACL", Security(USER, None, "O:S-xD:NO_ACCESS_CONTROL"), "null DACL"),
        (
            "an object ACE",
            Security(USER, ((0, USER), (5, None)), "O:S-xD:P(A;;FA;;;S-x)(OA;;FA;;;;S-y)"),
            "type 5",
        ),
        (
            "a callback ACE",
            Security(USER, ((9, None),), "O:S-xD:P(XA;;FA;;;S-x;(x))"),
            "type 9",
        ),
    ],
)
def test_a_temporary_file_that_is_not_owner_only_gets_no_token(label, security, reason):
    api = FakeApi(security=security)

    result = run(["write", TARGET], api)

    assert result.code == winacl.EXIT_ERROR, label
    assert "write_all" not in api.names()
    assert "rename" not in api.names()
    assert api.calls[-2:] == [("set_delete", 7, True), ("close", 7)]
    # The diagnosis names the step, the reason and the access list as read back.
    assert reason in result.err
    assert f"winacl write: temporary file: {security.sddl}" in result.err
    assert result.out == ""


def test_deny_entries_grant_nothing():
    security = Security(USER, ((1, OTHER), (6, None), (0, USER)), "O:S-xD:P(D;;FA;;;S-y)")
    assert winacl.dacl_problem(security, USER) == ""
    assert winacl.dacl_problem(security, USER.lower()) == ""


@pytest.mark.parametrize(
    "failing", ["set_delete", "security_of_handle", "write_all", "flush", "close"]
)
def test_a_failing_step_after_create_deletes_the_file_and_says_which(failing):
    api = FakeApi(fail={failing: Win32Error(f"call {failing}", 1450)})

    result = run(["write", TARGET], api)

    if failing == "close":
        # Renamed in place; a failing CloseHandle changes nothing about the file written.
        assert result.code == winacl.EXIT_OK
        return
    assert result.code == winacl.EXIT_ERROR
    assert "rename" not in api.names()
    assert api.names()[-1] == "close"
    assert f"call {failing} failed (win32 error 1450)" in result.err
    # One line per step, with the outcome of each before it.
    lines = result.err.splitlines()
    assert lines[0] == "winacl write: step account: ok"
    assert lines[1].startswith("winacl write: step create .admin-token.")
    assert lines[1].endswith(": ok")


def test_a_failing_create_closes_nothing():
    api = FakeApi(fail={"create_private": Win32Error("CreateFileW", 80)})

    result = run(["write", TARGET], api)

    assert result.code == winacl.EXIT_ERROR
    assert api.names() == ["current_sid", "create_private"]
    assert "CreateFileW failed (win32 error 80)" in result.err


def test_the_token_is_never_printed():
    for api in (
        FakeApi(),
        FakeApi(fail={"rename": Win32Error("x", 183)}),
        FakeApi(fail={"flush": Win32Error("x", 5)}),
    ):
        result = run(["write", TARGET], api)
        assert TOKEN not in result.out
        assert TOKEN not in result.err


@pytest.mark.parametrize(
    "stdin",
    [
        b"",
        b"short\n",
        b"A" * 31 + b"\n",
        ("\u00e9" * 40).encode(),
        b"A" * 40 + b" B\n",
        b"A" * 40 + b";\n",
        b"A" * 2000,
    ],
)
def test_no_valid_token_on_stdin_touches_nothing(stdin):
    api = FakeApi()

    result = run(["write", TARGET], api, stdin)

    assert result.code == winacl.EXIT_ERROR
    assert api.calls == []
    assert "no valid token" in result.err


# --- read ---------------------------------------------------------------------------------------


def test_read_prints_owner_as_a_sid_and_whether_others_get_in():
    api = FakeApi(path_security=Security(ADMINISTRATORS, ((0, USER),), "O:BAD:PAI(A;;FA;;;LA)"))

    result = run(["read", TARGET], api)

    assert result.code == winacl.EXIT_OK
    # One handle for everything: identity first, then owner and access list, then closed.
    assert api.calls == [
        ("current_sid",),
        ("administrators_member",),
        ("open_existing", PureWindowsPath(TARGET)),
        ("identity_of_handle", READ_HANDLE),
        ("security_of_handle", READ_HANDLE),
        ("close", READ_HANDLE),
    ]
    # The owner as a SID, for the gateway's owner rule; the user's own entry (written LA in SDDL)
    # compared by SID, not by alias. Volume and file id of that handle, as decimal strings.
    assert json.loads(result.out) == {
        "owner": ADMINISTRATORS,
        "dacl": "D:PAI(A;;FA;;;LA)",
        "grants_others": False,
        "sid": USER,
        "admin": False,
        "volume": "2882343476",
        "file_id": "844424930206533",
    }
    assert result.out.count("\n") == 1


@pytest.mark.parametrize("admin", [True, False])
def test_read_says_whether_the_account_is_in_administrators(admin):
    """From the token's groups (enabled or deny-only), for the gateway's owner rule."""
    result = run(["read", TARGET], FakeApi(admin=admin))
    assert json.loads(result.out)["admin"] is admin


def test_read_fails_when_the_token_groups_cannot_be_read():
    api = FakeApi(fail={"administrators_member": Win32Error("GetTokenInformation", 5)})

    result = run(["read", TARGET], api)

    assert result.code == winacl.EXIT_ERROR
    assert result.out == ""
    assert "step account groups (Administrators): GetTokenInformation failed" in result.err
    # Nothing was opened.
    assert "open_existing" not in api.names()


def test_read_prints_a_file_id_above_2_to_the_53_exactly():
    identity = FileIdentity(volume=0xFFFFFFFF, file_id=0xFFFF_0000_0000_0001, attributes=0x80)

    result = run(["read", TARGET], FakeApi(identity=identity))

    answer = json.loads(result.out)
    assert answer["file_id"] == "18446462598732840961"
    assert answer["volume"] == "4294967295"


@pytest.mark.parametrize(
    ("label", "attributes", "reason"),
    [
        ("a symbolic link to a file", 0x400 | 0x20, "a reparse point"),
        ("a junction or a link to a folder", 0x400 | 0x10, "a reparse point"),
        ("a folder", 0x10, "a folder"),
    ],
)
def test_read_refuses_a_reparse_point_or_a_folder(label, attributes, reason):
    api = FakeApi(identity=FileIdentity(volume=1, file_id=2, attributes=attributes))

    result = run(["read", TARGET], api)

    assert result.code == winacl.EXIT_ERROR, label
    assert result.out == ""
    # Its owner and access list are never read, and the handle is closed.
    assert "security_of_handle" not in api.names()
    assert api.calls[-1] == ("close", READ_HANDLE)
    assert f"winacl read: step check plain file: {reason}" in result.err


@pytest.mark.parametrize("failing", ["identity_of_handle", "security_of_handle"])
def test_a_failing_read_step_closes_the_handle(failing):
    api = FakeApi(fail={failing: Win32Error(f"call {failing}", 1)})

    result = run(["read", TARGET], api)

    assert result.code == winacl.EXIT_ERROR
    assert result.out == ""
    assert api.calls[-1] == ("close", READ_HANDLE)


def test_read_says_when_others_get_in():
    security = Security(USER, ((0, "S-1-5-18"), (0, USER)), "O:S-xD:AI(A;ID;FA;;;SY)")
    result = run(["read", TARGET], FakeApi(path_security=security))
    assert json.loads(result.out)["grants_others"] is True


def test_a_failing_read_exits_2_with_its_step_and_without_the_path():
    api = FakeApi(fail={"open_existing": Win32Error("CreateFileW", 2)})

    result = run(["read", "C:\\secret-name\\admin-token"], api)  # hygiene: allow

    assert result.code == winacl.EXIT_ERROR
    assert result.out == ""
    assert (
        "step open (READ_CONTROL, no reparse point followed): CreateFileW failed (win32 error 2)"
        in (result.err)
    )
    assert "secret-name" not in result.err
    # Nothing was opened, so nothing is closed.
    assert api.names() == ["current_sid", "administrators_member", "open_existing"]


def test_a_descriptor_in_another_form_exits_2():
    api = FakeApi(path_security=Security(USER, ((0, USER),), "G:SY"))
    assert run(["read", TARGET], api).code == winacl.EXIT_ERROR


# --- folder / limit ------------------------------------------------------------------------------

FOLDER_PATH = "C:\\Polder\\data"  # hygiene: allow


def test_folder_reads_owner_and_access_list_through_one_handle_and_changes_nothing():
    security = Security(
        ADMINISTRATORS,
        ((0, SYSTEM), (0, ADMINISTRATORS), (0, CREATOR_OWNER), (0, USER)),
        "O:BAD:AI(A;OICIID;FA;;;SY)(A;OICIID;FA;;;BA)(A;OICIIOID;GA;;;CO)(A;OICIID;FA;;;LA)",
    )
    api = FakeApi(folder_security=security)

    result = run(["folder", FOLDER_PATH], api)

    assert result.code == winacl.EXIT_OK, result.err
    # The path itself first (no link there: its owner is not read), then followed (a data folder
    # may be a junction the user made), never limited.
    assert api.calls == [
        ("current_sid",),
        ("administrators_member",),
        ("open_folder", PureWindowsPath(FOLDER_PATH), False, False),
        ("identity_of_handle", UNFOLLOWED_HANDLE),
        ("close", UNFOLLOWED_HANDLE),
        ("open_folder", PureWindowsPath(FOLDER_PATH), True, False),
        ("identity_of_handle", FOLDER_HANDLE),
        ("security_of_handle", FOLDER_HANDLE),
        ("close", FOLDER_HANDLE),
    ]
    # SYSTEM, Administrators and CREATOR OWNER do not count: the default per-user folder passes.
    assert json.loads(result.out) == {
        "owner": ADMINISTRATORS,
        "dacl": security.sddl[security.sddl.index("D:") :],
        "grants_others": False,
        "sid": USER,
        "admin": False,
        "link_owner": None,
    }


@pytest.mark.parametrize(
    ("label", "aces"),
    [
        ("Authenticated Users", ((0, AUTHENTICATED_USERS), (0, USER))),
        ("OWNER RIGHTS", ((0, OWNER_RIGHTS), (0, USER))),
        ("another account", ((0, OTHER),)),
        ("an object entry", ((5, None), (0, USER))),
        ("a null DACL", None),
    ],
)
def test_folder_says_when_others_get_in(label, aces):
    api = FakeApi(folder_security=Security(USER, aces, f"O:{USER}D:AI"))

    result = run(["folder", FOLDER_PATH], api)

    assert result.code == winacl.EXIT_OK, label
    assert json.loads(result.out)["grants_others"] is True, label


def test_folder_refuses_a_file():
    api = FakeApi(folder_identity=FileIdentity(volume=1, file_id=2, attributes=0x20))

    result = run(["folder", FOLDER_PATH], api)

    assert result.code == winacl.EXIT_ERROR
    assert result.out == ""
    assert "step check folder: a file, not a folder; refused" in result.err
    assert "security_of_handle" not in api.names()
    assert api.calls[-1] == ("close", FOLDER_HANDLE)


def test_folder_accepts_the_folder_a_junction_leads_to():
    """Opened with the junction followed, the handle is the folder itself (no reparse bit);
    a folder that is a reparse point of another kind (OneDrive) is still checked."""
    api = FakeApi(folder_identity=FileIdentity(volume=1, file_id=2, attributes=0x10 | 0x400))
    assert run(["folder", FOLDER_PATH], api).code == winacl.EXIT_OK


def test_limit_replaces_the_list_of_a_new_folder_with_the_account_alone():
    after = Security(USER, ((0, USER),), f"O:{USER}D:PAI(A;OICI;FA;;;{USER})")
    api = FakeApi(folder_security=after)

    result = run(["limit", FOLDER_PATH], api)

    assert result.code == winacl.EXIT_OK, result.err
    # Not followed, limited through the handle, then read back through it.
    assert api.calls == [
        ("current_sid",),
        ("administrators_member",),
        ("open_folder", PureWindowsPath(FOLDER_PATH), False, True),
        ("identity_of_handle", FOLDER_HANDLE),
        ("limit_dacl", FOLDER_HANDLE, USER),
        ("security_of_handle", FOLDER_HANDLE),
        ("close", FOLDER_HANDLE),
    ]
    # Every inherited entry goes; only the account's own full control is left.
    assert api.limited == [Ace(0, 0x3, USER)]
    assert json.loads(result.out) == {
        "owner": USER,
        "dacl": f"D:PAI(A;OICI;FA;;;{USER})",
        "grants_others": False,
        "sid": USER,
        "admin": False,
    }


@pytest.mark.parametrize(
    ("label", "attributes", "reason"),
    [
        ("a junction", 0x10 | 0x400, "a reparse point"),
        ("a symbolic link to a file", 0x20 | 0x400, "a file, not a folder"),
        ("a file", 0x20, "a file, not a folder"),
    ],
)
def test_limit_refuses_anything_but_a_plain_folder(label, attributes, reason):
    api = FakeApi(folder_identity=FileIdentity(volume=1, file_id=2, attributes=attributes))

    result = run(["limit", FOLDER_PATH], api)

    assert result.code == winacl.EXIT_ERROR, label
    assert result.out == ""
    assert "limit_dacl" not in api.names()
    assert api.calls[-1] == ("close", FOLDER_HANDLE)
    assert f"step check folder: {reason}" in result.err


@pytest.mark.parametrize("failing", ["identity_of_handle", "limit_dacl", "security_of_handle"])
def test_a_failing_limit_step_closes_the_handle_and_says_which(failing):
    api = FakeApi(fail={failing: Win32Error(f"call {failing}", 1307)})

    result = run(["limit", FOLDER_PATH], api)

    assert result.code == winacl.EXIT_ERROR
    assert result.out == ""
    assert api.calls[-1] == ("close", FOLDER_HANDLE)
    assert f"call {failing} failed (win32 error 1307)" in result.err


def test_a_folder_that_cannot_be_opened_exits_2_without_its_path():
    api = FakeApi(fail={"open_folder": Win32Error("CreateFileW", 5)})

    result = run(["limit", "C:\\secret-name\\data"], api)  # hygiene: allow

    assert result.code == winacl.EXIT_ERROR
    assert "CreateFileW failed (win32 error 5)" in result.err
    assert "secret-name" not in result.err
    assert api.names() == ["current_sid", "administrators_member", "open_folder"]


@pytest.mark.parametrize(
    ("label", "ace", "kept"),
    [
        ("an inherited entry", Ace(0, 0x10, OTHER), False),
        ("an inherited deny entry", Ace(1, 0x10, OTHER), False),
        ("SYSTEM (Python's mkdir)", Ace(0, 0x3, SYSTEM), False),
        ("Administrators (Python's mkdir)", Ace(0, 0x3, ADMINISTRATORS), False),
        ("OWNER RIGHTS (Python's mkdir)", Ace(0, 0x3, OWNER_RIGHTS), False),
        ("the account's own grant, replaced", Ace(0, 0x0, USER.lower()), False),
        ("a deny entry for SYSTEM", Ace(1, 0x0, SYSTEM), True),
        ("an explicit grant for another account", Ace(0, 0x3, OTHER), True),
        ("an explicit grant for CREATOR OWNER", Ace(0, 0xB, CREATOR_OWNER), True),
        ("an explicit object entry", Ace(5, 0x0, None), True),
    ],
)
def test_limit_keeps_what_icacls_owner_only_keeps(label, ace, kept):
    assert winacl.limit_keeps(ace, USER) is kept, label


@pytest.mark.parametrize("sid", [USER, SYSTEM])
def test_limit_removes_exactly_the_accounts_icacls_owner_only_removes(sid):
    """The same accounts as ``runfile.icacls_owner_only``'s ``/remove:g``, never the account's
    own grant (Polder as SYSTEM keeps full control, as ``/grant:r`` gives it)."""
    argv = runfile.icacls_owner_only(Path("d"), sid, folder=True, program="icacls")
    removed = argv[argv.index("/remove:g") + 1 : argv.index("/grant:r")]
    assert argv[-1] == f"*{sid}:(OI)(CI)F"
    dropped = [
        other
        for other in (*runfile.MKDIR_TRUSTEES, OTHER, AUTHENTICATED_USERS)
        if other != sid and not winacl.limit_keeps(Ace(0, 0x3, other), sid)
    ]
    assert [f"*{other}" for other in dropped] == removed
    api = FakeApi(
        folder_aces=(Ace(0, 0x3, SYSTEM), Ace(1, 0, OTHER), Ace(0, 0x3, OTHER)),
    )
    api.current_sid = lambda: sid  # type: ignore[method-assign]
    assert run(["limit", FOLDER_PATH], api).code == winacl.EXIT_OK
    assert api.limited == [Ace(1, 0, OTHER), Ace(0, 0x3, OTHER), Ace(0, 0x3, sid)]


def test_grants_others_with_more_accounts_allowed():
    aces = ((0, SYSTEM), (0, USER))
    assert winacl.grants_others(aces, USER) is True
    assert winacl.grants_others(aces, USER, winacl.FOLDER_ALSO_ALLOWED) is False
    assert winacl.grants_others(((1, OTHER), (0, USER)), USER) is False
    assert winacl.grants_others(None, USER, winacl.FOLDER_ALSO_ALLOWED) is True


# --- private_administrators_file ------------------------------------------------------------


def _elevated(*aces: tuple[int, str | None], owner: str = ADMINISTRATORS) -> Security:
    return Security(owner, aces, f"O:{owner}D:P")


def test_a_private_file_an_elevated_run_wrote_is_this_accounts():
    api = FakeApi(path_security=_elevated((0, USER)), admin=True)

    assert winacl.private_administrators_file(PureWindowsPath(TARGET), api) is True
    assert api.calls[-1] == ("close", READ_HANDLE)


#: Owner, access list, and membership that are not a private one of an elevated run.
not_private_administrators = pytest.mark.parametrize(
    ("security", "admin"),
    [
        (_elevated((0, USER)), False),  # not a member of Administrators
        (_elevated((0, USER), owner=OTHER), True),
        (_elevated((0, USER), owner=SYSTEM), True),
        (_elevated((0, USER), (0, OTHER)), True),
        (_elevated((0, USER), (0, ADMINISTRATORS)), True),
        (_elevated((0, USER), (5, None)), True),  # an entry that cannot be checked
        (Security(ADMINISTRATORS, None, "O:BAD:NO_ACCESS_CONTROL"), True),  # everyone
    ],
)


@not_private_administrators
def test_any_other_owner_member_or_access_list_is_not(security, admin):
    api = FakeApi(path_security=security, admin=admin)

    assert winacl.private_administrators_file(PureWindowsPath(TARGET), api) is False


def test_a_link_or_an_unreadable_administrators_file_is_not():
    link = FileIdentity(volume=1, file_id=2, attributes=winacl.FILE_ATTRIBUTE_REPARSE_POINT)
    good = _elevated((0, USER))

    for api in (
        FakeApi(path_security=good, admin=True, identity=link),
        FakeApi(path_security=good, admin=True, fail={"open_existing": OSError("denied")}),
        FakeApi(path_security=good, admin=True, fail={"administrators_member": OSError("no")}),
    ):
        assert winacl.private_administrators_file(PureWindowsPath(TARGET), api) is False


# --- private_administrators_folder ----------------------------------------------------------


def test_a_private_folder_an_elevated_run_made_is_this_accounts():
    api = FakeApi(unfollowed_security=_elevated((0, USER)), admin=True)

    assert winacl.private_administrators_folder(PureWindowsPath(TARGET), api) is True
    # One handle, no link followed, nothing changed.
    assert api.calls == [
        ("current_sid",),
        ("administrators_member",),
        ("open_folder", PureWindowsPath(TARGET), False, False),
        ("identity_of_handle", UNFOLLOWED_HANDLE),
        ("security_of_handle", UNFOLLOWED_HANDLE),
        ("close", UNFOLLOWED_HANDLE),
    ]


@not_private_administrators
def test_a_folder_of_any_other_owner_member_or_access_list_is_not(security, admin):
    api = FakeApi(unfollowed_security=security, admin=admin)

    assert winacl.private_administrators_folder(PureWindowsPath(TARGET), api) is False


@pytest.mark.parametrize("identity", [LINK, PLAIN])
def test_a_link_or_a_file_is_not_a_private_folder(identity):
    api = FakeApi(
        unfollowed_security=_elevated((0, USER)), unfollowed_identity=identity, admin=True
    )

    assert winacl.private_administrators_folder(PureWindowsPath(TARGET), api) is False
    assert api.calls[-1] == ("close", UNFOLLOWED_HANDLE)


@pytest.mark.parametrize(
    "failing",
    [
        "current_sid",
        "administrators_member",
        "open_folder",
        "identity_of_handle",
        "security_of_handle",
    ],
)
def test_a_folder_that_cannot_be_read_is_not_private(failing):
    api = FakeApi(
        unfollowed_security=_elevated((0, USER)), admin=True, fail={failing: OSError("denied")}
    )

    assert winacl.private_administrators_folder(PureWindowsPath(TARGET), api) is False


# --- folder_writers / folder_write_access ----------------------------------------------------

READ_EXECUTE = 0x1200A9  # FILE_GENERIC_READ | FILE_GENERIC_EXECUTE: what Users get by default
MODIFY = 0x1301BF  # the "Modify" permission
FULL = 0x1F01FF
LIST_AND_ADD_SUBFOLDER = 0x0004 | 0x0001  # (CI)(AD): what Users get on a drive root
EXTENDED_ATTRIBUTES_ONLY = 0x0010  # FILE_WRITE_EA
SYSTEM_ADMINS_USER = ((0, SYSTEM), (0, ADMINISTRATORS), (0, USER))
TRUSTED_INSTALLER = "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464"
INHERIT = 0x01 | 0x02  # OBJECT_INHERIT_ACE | CONTAINER_INHERIT_ACE
INHERIT_ONLY = INHERIT | 0x08  # ... and INHERIT_ONLY_ACE: not for the folder itself


def _dacl(
    *entries: tuple[int, str | None, int] | tuple[int, str | None, int, int], owner: str = USER
) -> Security:
    """A DACL of ``(type, trustee, mask)`` or ``(type, trustee, mask, flags)`` entries."""
    return Security(
        owner,
        tuple((entry[0], entry[1]) for entry in entries),
        f"O:{owner}D:AI",
        tuple(entry[2] for entry in entries),
        tuple(entry[3] if len(entry) == 4 else 0 for entry in entries),
    )


def test_a_per_user_folder_has_no_writers():
    security = _dacl(
        (0, SYSTEM, FULL), (0, ADMINISTRATORS, FULL), (0, USER, FULL), (0, CREATOR_OWNER, FULL)
    )

    assert winacl.folder_writers(security, USER) == []


@pytest.mark.parametrize(
    ("label", "mask"),
    [
        ("Modify", MODIFY),
        ("Full control", FULL),
        ("create files", 0x0002),
        ("create folders", 0x0004),
        ("delete subfolders and files", 0x0040),
        ("delete", 0x00010000),
        ("change permissions", 0x00040000),
        ("take ownership", 0x00080000),
        ("write attributes (a reparse point)", 0x0100),
        ("generic write", 0x40000000),
        ("generic all", 0x10000000),
    ],
)
def test_write_type_rights_make_an_account_a_writer(label, mask):
    security = _dacl((0, USER, FULL), (0, AUTHENTICATED_USERS, mask))

    assert winacl.folder_writers(security, USER) == [AUTHENTICATED_USERS], label


@pytest.mark.parametrize(
    ("label", "mask"),
    [
        ("Read and execute", READ_EXECUTE),
        ("list and read", 0x0001 | 0x0080 | 0x00020000),
        ("write extended attributes", EXTENDED_ATTRIBUTES_ONLY),
        ("nothing", 0),
    ],
)
def test_read_only_and_attribute_rights_are_not_writers(label, mask):
    security = _dacl((0, USER, FULL), (0, "S-1-5-32-545", mask))

    assert winacl.folder_writers(security, USER) == [], label
    # grants_others counts the same entry: that is why it cannot answer this question.
    assert winacl.grants_others(security.aces, USER) is True


def test_a_deny_entry_before_an_allow_entry_takes_those_rights_away():
    security = _dacl(
        (1, AUTHENTICATED_USERS, MODIFY),  # deny, canonical order: first
        (0, AUTHENTICATED_USERS, MODIFY),
        (0, OTHER, MODIFY),
        (0, USER, FULL),
    )

    assert winacl.folder_writers(security, USER) == [OTHER]


def test_a_deny_entry_takes_away_only_the_rights_it_names():
    security = _dacl((1, OTHER, 0x0002), (0, OTHER, MODIFY), (0, USER, FULL))

    assert winacl.folder_writers(security, USER) == [OTHER]


def test_an_inherit_only_deny_entry_takes_nothing_away_from_the_folder():
    # (D;OICIIO;...) reaches only what is made in the folder: on the folder itself the allow
    # entry still grants the rights.
    security = _dacl(
        (1, AUTHENTICATED_USERS, MODIFY, INHERIT_ONLY),
        (0, AUTHENTICATED_USERS, MODIFY),
        (0, USER, FULL),
    )

    assert winacl.folder_writers(security, USER) == [AUTHENTICATED_USERS]
    # The same deny entry for the folder itself does take them away.
    security = _dacl(
        (1, AUTHENTICATED_USERS, MODIFY, INHERIT),
        (0, AUTHENTICATED_USERS, MODIFY),
        (0, USER, FULL),
    )
    assert winacl.folder_writers(security, USER) == []


def test_without_flags_a_deny_entry_takes_nothing_away():
    security = Security(
        USER,
        ((1, AUTHENTICATED_USERS), (0, AUTHENTICATED_USERS), (0, USER)),
        f"O:{USER}D:AI",
        (MODIFY, MODIFY, FULL),
    )

    assert winacl.folder_writers(security, USER) == [AUTHENTICATED_USERS]


def test_a_deny_entry_after_the_allow_entry_does_not_count():
    security = _dacl((0, OTHER, MODIFY), (1, OTHER, MODIFY), (0, USER, FULL))

    assert winacl.folder_writers(security, USER) == [OTHER]


def test_a_deny_entry_for_one_account_leaves_another_alone():
    security = _dacl((1, OTHER, MODIFY), (0, AUTHENTICATED_USERS, MODIFY), (0, USER, FULL))

    assert winacl.folder_writers(security, USER) == [AUTHENTICATED_USERS]


def test_the_default_drive_root_grants_are_found():
    # What a folder made directly under C:\ inherits: Authenticated Users may modify.
    security = _dacl(
        (0, SYSTEM, FULL),
        (0, ADMINISTRATORS, FULL),
        (0, AUTHENTICATED_USERS, MODIFY),
        (0, "S-1-5-32-545", READ_EXECUTE),
    )

    assert winacl.folder_writers(security, USER) == [AUTHENTICATED_USERS]


def test_a_writer_is_listed_once_in_the_order_of_the_list():
    security = _dacl(
        (0, OTHER, 0x0002),
        (0, AUTHENTICATED_USERS, MODIFY),
        (0, OTHER, MODIFY),
        (0, USER, FULL),
    )

    assert winacl.folder_writers(security, USER) == [OTHER, AUTHENTICATED_USERS]


def test_the_accounts_allowed_to_write_are_not_listed():
    security = _dacl((0, SYSTEM, FULL), (0, ADMINISTRATORS, FULL), (0, CREATOR_OWNER, FULL))

    assert winacl.folder_writers(security, USER) == []
    # ... unless the caller allows fewer.
    assert winacl.folder_writers(security, USER, also=(SYSTEM,)) == [ADMINISTRATORS, CREATOR_OWNER]
    assert winacl.WRITERS_ALLOWED == (SYSTEM, ADMINISTRATORS, CREATOR_OWNER, TRUSTED_INSTALLER)


def test_trusted_installer_may_own_and_write():
    security = _dacl((0, TRUSTED_INSTALLER, FULL), (0, USER, FULL), owner=TRUSTED_INSTALLER)

    assert winacl.folder_writers(security, USER) == []


@pytest.mark.parametrize(("owner", "expected"), [(USER, []), (OTHER, [OTHER])])
def test_owner_rights_stands_for_the_owner(owner, expected):
    security = _dacl((0, OWNER_RIGHTS, MODIFY), (0, USER, FULL), owner=owner)

    assert winacl.folder_writers(security, USER) == expected


def test_a_folder_above_counts_only_rights_that_rename_what_is_in_it():
    # The system drive's root: Authenticated Users may add a folder (AD) and get Modify on what
    # is made in it (inherit only); neither lets them rename a folder that is there.
    drive_root = _dacl(
        (0, SYSTEM, FULL, INHERIT),
        (0, ADMINISTRATORS, FULL, INHERIT),
        (0, "S-1-5-32-545", READ_EXECUTE, INHERIT),
        (0, AUTHENTICATED_USERS, MODIFY, INHERIT_ONLY),
        (0, AUTHENTICATED_USERS, LIST_AND_ADD_SUBFOLDER),
        (0, CREATOR_OWNER, FULL, INHERIT_ONLY),
        owner=TRUSTED_INSTALLER,
    )
    above = {"rights": winacl.PARENT_WRITE_RIGHTS, "inherit_only": False}

    assert winacl.folder_writers(drive_root, USER, **above) == []
    # As the folder that holds the installation itself, the inherit-only Modify counts.
    assert winacl.folder_writers(drive_root, USER) == [AUTHENTICATED_USERS]


@pytest.mark.parametrize(
    ("label", "mask"),
    [
        ("delete subfolders and files", 0x0040),
        ("delete (rename the folder itself)", 0x00010000),
        ("change permissions", 0x00040000),
        ("take ownership", 0x00080000),
        ("generic all", 0x10000000),
        ("Modify (holds delete)", MODIFY),
    ],
)
def test_rights_on_a_folder_above_that_rename_or_replace(label, mask):
    security = _dacl((0, USER, FULL), (0, AUTHENTICATED_USERS, mask, INHERIT))

    writers = winacl.folder_writers(
        security, USER, rights=winacl.PARENT_WRITE_RIGHTS, inherit_only=False
    )

    assert writers == [AUTHENTICATED_USERS], label


@pytest.mark.parametrize("mask", [0x0002, 0x0004, 0x0100, READ_EXECUTE])
def test_adding_to_a_folder_above_is_no_finding(mask):
    security = _dacl((0, USER, FULL), (0, AUTHENTICATED_USERS, mask))

    assert (
        winacl.folder_writers(security, USER, rights=winacl.PARENT_WRITE_RIGHTS, inherit_only=False)
        == []
    )


def test_without_flags_an_entry_on_a_folder_above_counts():
    security = Security(
        USER, ((0, USER), (0, AUTHENTICATED_USERS)), f"O:{USER}D:AI", (FULL, MODIFY)
    )

    assert winacl.folder_writers(
        security, USER, rights=winacl.PARENT_WRITE_RIGHTS, inherit_only=False
    ) == [AUTHENTICATED_USERS]


def test_an_owner_who_is_not_the_account_may_change_the_list():
    security = _dacl((0, USER, FULL), owner=OTHER)

    assert winacl.folder_writers(security, USER) == [OTHER]
    assert winacl.folder_writers(_dacl((0, USER, FULL), owner=ADMINISTRATORS), USER) == []


def test_a_null_dacl_lets_everyone_write():
    security = Security(USER, None, f"O:{USER}D:", None)

    assert winacl.folder_writers(security, USER) == [winacl.EVERYONE_SID]


@pytest.mark.parametrize("kind", [5, 9, 11])
def test_an_allow_entry_of_another_form_fails_closed(kind):
    security = _dacl((0, USER, FULL), (kind, None, 0))

    assert winacl.folder_writers(security, USER) == [winacl.UNREADABLE_ENTRY]


def test_object_deny_entries_grant_nothing_and_limit_nothing():
    security = _dacl((6, None, 0), (0, USER, FULL))

    assert winacl.folder_writers(security, USER) == []


def test_a_dacl_without_masks_cannot_be_judged():
    security = Security(USER, ((0, USER), (0, OTHER)), f"O:{USER}D:AI")

    assert winacl.folder_writers(security, USER) == [winacl.UNREADABLE_ENTRY]


def test_account_name_names_well_known_groups_only():
    assert (
        winacl.account_name(AUTHENTICATED_USERS) == f"Authenticated Users ({AUTHENTICATED_USERS})"
    )
    assert winacl.account_name("s-1-1-0") == "Everyone (s-1-1-0)"
    assert winacl.account_name(OTHER) == OTHER


@pytest.mark.parametrize(
    ("sid", "app"),
    [
        ("S-1-15-2-1", True),
        ("S-1-15-3-1", True),
        ("s-1-15-3-1024-1", True),
        ("S-1-15-20-1", False),
        ("S-1-1-0", False),
        (USER, False),
        (ADMINISTRATORS, False),
    ],
)
def test_app_sids_are_packages_and_capabilities_only(sid, app):
    assert winacl.is_app_sid(sid) is app


def test_folder_write_access_reads_one_handle_and_changes_nothing():
    security = _dacl(
        (0, SYSTEM, FULL), (0, AUTHENTICATED_USERS, MODIFY), (0, USER, FULL), owner=ADMINISTRATORS
    )
    api = FakeApi(folder_security=security)

    answer = winacl.folder_write_access(PureWindowsPath(FOLDER_PATH), api, winacl.Steps())

    assert answer == {"sid": USER, "owner": ADMINISTRATORS, "writers": [AUTHENTICATED_USERS]}
    assert api.calls == [
        ("current_sid",),
        ("open_folder", PureWindowsPath(FOLDER_PATH), True, False),
        ("identity_of_handle", FOLDER_HANDLE),
        ("security_of_handle", FOLDER_HANDLE),
        ("close", FOLDER_HANDLE),
    ]


def test_folder_write_access_passes_rights_on_for_a_folder_above():
    security = _dacl((0, USER, FULL), (0, AUTHENTICATED_USERS, MODIFY, INHERIT_ONLY))
    api = FakeApi(folder_security=security)

    answer = winacl.folder_write_access(
        PureWindowsPath(FOLDER_PATH),
        api,
        winacl.Steps(),
        rights=winacl.PARENT_WRITE_RIGHTS,
        inherit_only=False,
    )

    assert answer["writers"] == []


def test_folder_write_access_reads_a_file_and_refuses_a_folder():
    security = _dacl((0, USER, FULL), (0, AUTHENTICATED_USERS, MODIFY))
    api = FakeApi(folder_identity=PLAIN, folder_security=security)

    answer = winacl.folder_write_access(PureWindowsPath(TARGET), api, winacl.Steps(), file=True)

    assert answer["writers"] == [AUTHENTICATED_USERS]
    api = FakeApi(folder_security=security)  # a folder
    steps = winacl.Steps()
    with pytest.raises(winacl.StepFailed):
        winacl.folder_write_access(PureWindowsPath(TARGET), api, steps, file=True)
    assert any("a folder, not a file" in line for line in steps.lines)
    assert api.calls[-1] == ("close", FOLDER_HANDLE)


def test_folder_write_access_refuses_a_file_and_closes_the_handle():
    api = FakeApi(folder_identity=FileIdentity(volume=1, file_id=2, attributes=0x20))
    steps = winacl.Steps()

    with pytest.raises(winacl.StepFailed):
        winacl.folder_write_access(PureWindowsPath(FOLDER_PATH), api, steps)

    assert api.calls[-1] == ("close", FOLDER_HANDLE)
    assert any("a file, not a folder" in line for line in steps.lines)


@pytest.mark.parametrize("failing", ["open_folder", "security_of_handle"])
def test_folder_write_access_fails_with_the_failing_step(failing):
    api = FakeApi(fail={failing: Win32Error(failing, 5)})
    steps = winacl.Steps()

    with pytest.raises(OSError, match=failing):
        winacl.folder_write_access(PureWindowsPath(FOLDER_PATH), api, steps)

    assert ("close", FOLDER_HANDLE) in api.calls or failing == "open_folder"


def test_folder_write_access_rejects_a_descriptor_in_another_form():
    api = FakeApi(folder_security=Security(USER, ((0, USER),), "nonsense", (FULL,)))

    with pytest.raises(OSError, match="expected form"):
        winacl.folder_write_access(PureWindowsPath(FOLDER_PATH), api, winacl.Steps())

    assert api.calls[-1] == ("close", FOLDER_HANDLE)


@windows_only
def test_on_this_host_a_new_private_folder_has_no_writers(tmp_path):
    path = tmp_path / "private"
    assert winacl.main(["mkdir", str(path)]) == winacl.EXIT_OK

    answer = winacl.folder_write_access(
        PureWindowsPath(str(path)), winacl.WindowsApi(), winacl.Steps()
    )

    assert answer["writers"] == []
    # The reader passes on each entry's mask and flags: (A;OICI;FA;;;<sid>).
    api = winacl.WindowsApi()
    handle = api.open_folder(PureWindowsPath(str(path)), follow=True)
    try:
        security = api.security_of_handle(handle)
    finally:
        api.close(handle)
    assert security.masks == (FULL,)
    assert security.flags == (INHERIT,)


def test_folder_reads_the_owner_of_a_link_or_junction_at_the_path():
    """Whoever owns a junction at the data folder's place can point it elsewhere."""
    api = FakeApi(
        unfollowed_identity=LINK,
        unfollowed_security=Security(OTHER, ((0, OTHER),), f"O:{OTHER}D:(A;;FA;;;{OTHER})"),
    )

    result = run(["folder", FOLDER_PATH], api)

    assert result.code == winacl.EXIT_OK, result.err
    assert api.calls[2:6] == [
        ("open_folder", PureWindowsPath(FOLDER_PATH), False, False),
        ("identity_of_handle", UNFOLLOWED_HANDLE),
        ("security_of_handle", UNFOLLOWED_HANDLE),
        ("close", UNFOLLOWED_HANDLE),
    ]
    answer = json.loads(result.out)
    assert answer["link_owner"] == OTHER
    # The folder it leads to is what owner and grants_others describe.
    assert answer["owner"] == USER
    assert answer["grants_others"] is False


def test_folder_fails_when_the_owner_of_a_link_cannot_be_read():
    api = FakeApi(unfollowed_identity=LINK, fail={"security_of_handle": Win32Error("x", 5)})

    result = run(["folder", FOLDER_PATH], api)

    assert result.code == winacl.EXIT_ERROR
    assert result.out == ""
    assert "step read the owner of the link: x failed (win32 error 5)" in result.err
    assert api.calls[-1] == ("close", UNFOLLOWED_HANDLE)


@pytest.mark.parametrize("command", ["folder", "mkdir", "limit"])
def test_folder_commands_take_a_unc_path(command):
    unc = "\\\\server.example.test\\share\\Polder\\data"
    api = FakeApi(folders={PureWindowsPath("\\\\server.example.test\\share\\Polder")})

    result = run([command, unc], api)

    assert result.code == winacl.EXIT_OK, result.err
    assert ("open_folder", PureWindowsPath(unc)) in [call[:2] for call in api.calls]


def test_limit_says_when_only_the_read_back_failed():
    api = FakeApi(fail={"security_of_handle": Win32Error("GetSecurityInfo", 1)})

    result = run(["limit", FOLDER_PATH], api)

    assert result.code == winacl.EXIT_ERROR
    assert "step limit the access list to this account (protected): ok" in result.err
    assert "note: the access list was limited; only reading it back failed" in result.err


def test_a_failing_folder_check_has_no_such_note():
    api = FakeApi(fail={"security_of_handle": Win32Error("GetSecurityInfo", 1)})

    result = run(["folder", FOLDER_PATH], api)

    assert result.code == winacl.EXIT_ERROR
    assert "note:" not in result.err


# --- mkdir ---------------------------------------------------------------------------------------


def test_mkdir_creates_a_private_folder_and_reads_it_back_unfollowed():
    api = FakeApi()

    result = run(["mkdir", FOLDER_PATH], api)

    assert result.code == winacl.EXIT_OK, result.err
    assert api.calls == [
        ("current_sid",),
        ("administrators_member",),
        ("create_folder", PureWindowsPath(FOLDER_PATH), USER),
        ("open_folder", PureWindowsPath(FOLDER_PATH), False, False),
        ("identity_of_handle", UNFOLLOWED_HANDLE),
        ("security_of_handle", UNFOLLOWED_HANDLE),
        ("close", UNFOLLOWED_HANDLE),
    ]
    assert json.loads(result.out) == {
        "owner": USER,
        "dacl": f"D:P(A;OICI;FA;;;{USER})",
        "grants_others": False,
        "sid": USER,
        "admin": False,
    }
    assert result.err == ""


@pytest.mark.parametrize("admin", [True, False])
def test_mkdir_says_whether_the_account_is_in_administrators(admin):
    result = run(["mkdir", FOLDER_PATH], FakeApi(admin=admin))
    assert json.loads(result.out)["admin"] is admin


@pytest.mark.parametrize("code", [winacl.ERROR_ALREADY_EXISTS, winacl.ERROR_FILE_EXISTS])
def test_mkdir_never_takes_over_an_existing_folder_file_or_link(code):
    api = FakeApi(fail={"create_folder": Win32Error("CreateDirectoryW", code)})

    result = run(["mkdir", FOLDER_PATH], api)

    assert result.code == winacl.EXIT_EXISTS
    assert result.out == ""
    # Nothing is opened, read or changed.
    assert api.names() == ["current_sid", "administrators_member", "create_folder"]
    assert f"win32 error {code}" in result.err


def test_mkdir_creates_each_missing_folder_above_private_from_the_top():
    api = FakeApi(folders=set())
    path = "C:\\Users\\alex\\Polder\\data"  # hygiene: allow

    result = run(["mkdir", path], api)

    assert result.code == winacl.EXIT_OK, result.err
    created = [call[1] for call in api.calls if call[0] == "create_folder"]
    # Tried from the bottom until one fits, then created from the top, each for this account.
    leaf = PureWindowsPath(path)
    assert created == [
        leaf,
        leaf.parent,
        leaf.parent.parent,
        leaf.parent.parent.parent,
        leaf.parent.parent,
        leaf.parent,
        leaf,
    ]
    assert {call[2] for call in api.calls if call[0] == "create_folder"} == {USER}
    assert api.folders == {leaf, leaf.parent, leaf.parent.parent, leaf.parent.parent.parent}


def test_mkdir_uses_a_folder_above_that_appeared_meanwhile():
    leaf = PureWindowsPath(FOLDER_PATH)
    api = FakeApi(folders=set())
    real = api.create_folder

    def racing(path: PureWindowsPath, sid: str) -> None:
        if path == leaf.parent and path not in api.folders:
            api.folders.add(path)  # another process makes it between the two calls
        real(path, sid)

    api.create_folder = racing  # type: ignore[method-assign]

    result = run(["mkdir", FOLDER_PATH], api)

    assert result.code == winacl.EXIT_OK, result.err
    assert leaf in api.folders


def test_mkdir_does_not_climb_above_the_drive():
    api = FakeApi(folders=set())
    api.fail["create_folder"] = Win32Error("CreateDirectoryW", winacl.ERROR_PATH_NOT_FOUND)

    result = run(["mkdir", "Q:\\Polder\\data"], api)  # hygiene: allow

    assert result.code == winacl.EXIT_ERROR
    # The folder, then the one above it; never the drive root.
    assert [call[1] for call in api.calls if call[0] == "create_folder"] == [
        PureWindowsPath("Q:\\Polder\\data"),  # hygiene: allow
        PureWindowsPath("Q:\\Polder"),  # hygiene: allow
    ]
    assert "open_folder" not in api.names()


@pytest.mark.parametrize(
    ("label", "security", "reason"),
    [
        (
            "owned by Administrators",
            Security(ADMINISTRATORS, ((0, USER),), f"O:BAD:P(A;OICI;FA;;;{USER})"),
            "owned by S-1-5-32-544",
        ),
        (
            "an inherited entry for SYSTEM",
            Security(USER, ((0, USER), (0, SYSTEM)), f"O:{USER}D:AI(A;OICI;FA;;;{USER})"),
            f"an allow entry for {SYSTEM}",
        ),
        ("a null DACL", Security(USER, None, f"O:{USER}D:NO_ACCESS_CONTROL"), "a null DACL"),
    ],
)
def test_mkdir_fails_when_the_new_folder_is_not_private(label, security, reason):
    """A file system without access lists (FAT, exFAT) or a server that ignores them."""
    api = FakeApi(unfollowed_security=security)

    result = run(["mkdir", FOLDER_PATH], api)

    assert result.code == winacl.EXIT_ERROR, label
    assert result.out == ""
    assert f"winacl mkdir: new folder: {security.sddl}" in result.err
    assert f"step check private: {reason}" in result.err
    assert api.calls[-1] == ("close", UNFOLLOWED_HANDLE)


def test_mkdir_refuses_a_link_found_in_place_of_the_new_folder():
    api = FakeApi(unfollowed_identity=LINK)

    result = run(["mkdir", FOLDER_PATH], api)

    assert result.code == winacl.EXIT_ERROR
    assert "step check folder: a reparse point" in result.err
    assert "security_of_handle" not in api.names()


def test_mkdir_says_when_only_the_read_back_failed():
    api = FakeApi(fail={"security_of_handle": Win32Error("GetSecurityInfo", 1)})

    result = run(["mkdir", FOLDER_PATH], api)

    assert result.code == winacl.EXIT_ERROR
    assert "note: the folder was created private; only reading it back failed" in result.err
    assert api.calls[-1] == ("close", UNFOLLOWED_HANDLE)


# --- arguments and platform -----------------------------------------------------------------------


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["read"],
        ["read", ""],
        ["read", TARGET, "extra"],
        ["delete", TARGET],
        ["read", "admin-token"],
        ["read", "C:admin-token"],
        ["read", "\\\\server.example.test\\share\\admin-token"],
        ["read", "\\\\?\\C:\\Polder\\admin-token"],  # hygiene: allow
        ["write", "C:\\Polder\\..\\admin-token"],  # hygiene: allow
        ["write", "C:\\"],  # hygiene: allow
        ["limit", "C:\\"],  # hygiene: allow
        ["mkdir", "C:\\"],  # hygiene: allow
        ["read", "\\\\server.example.test\\share\\data"],
        ["write", "\\\\server.example.test\\share\\admin-token"],
        ["mkdir", "\\\\server.example.test\\share"],
        ["folder", "\\\\server.example.test\\share\\"],
        ["folder", "\\\\?\\C:\\Polder\\data"],  # hygiene: allow
        ["folder", "\\\\.\\C:\\Polder\\data"],  # hygiene: allow
        ["mkdir", "\\\\?\\UNC\\server.example.test\\share\\data"],
        ["limit", "\\\\server.example.test\\share\\..\\data"],
        ["read", "C:\\Polder\\admin-token:stream"],  # hygiene: allow
        ["mkdir", "C:\\Polder\\data:stream"],  # hygiene: allow
        ["folder", "\\\\server.example.test\\share\\data:stream"],
        ["chmod", TARGET],
    ],
)
def test_anything_but_a_command_and_one_drive_letter_path_exits_2(argv):
    api = FakeApi()

    result = run(argv, api)

    assert result.code == winacl.EXIT_ERROR
    assert api.calls == []
    assert result.err.startswith("usage:")


def test_off_windows_it_exits_2():
    out, err = io.StringIO(), io.StringIO()
    api = FakeApi()

    code = winacl.main(["read", TARGET], windows=False, api=api, stdout=out, stderr=err)

    assert code == winacl.EXIT_ERROR
    assert api.calls == []
    assert "Windows only" in err.getvalue()


@pytest.mark.skipif(sys.platform == "win32", reason="the real calls work on Windows")
def test_the_real_calls_refuse_off_windows():
    assert winacl.main(["read", TARGET]) == winacl.EXIT_ERROR
    with pytest.raises(OSError, match="Windows only"):
        winacl.WindowsApi().current_sid()


# --- on a Windows host ----------------------------------------------------------------------------


def _module(command: str, path: Path, token: str = TOKEN) -> subprocess.CompletedProcess[str]:
    """The way the gateway calls it: isolated, a minimal environment, the token on stdin."""
    return subprocess.run(
        [sys.executable, "-I", "-m", "polder_sdk.winacl", command, str(path)],
        input=f"{token}\n" if command in ("write", "replace") else "",
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        env={"SystemRoot": os.environ.get("SYSTEMROOT", "C:\\Windows")},  # hygiene: allow
        check=False,
    )


@windows_only
def test_on_this_host_write_then_read_an_owner_only_file(tmp_path):
    path = tmp_path / "admin-token"

    written = _module("write", path)

    assert written.returncode == 0, written.stderr
    assert path.read_text(encoding="utf-8") == f"{TOKEN}\n"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["admin-token"]
    answer = json.loads(written.stdout)
    sid = winacl.WindowsApi().current_sid()
    assert answer["owner"] == sid
    assert answer["sid"] == sid
    assert answer["grants_others"] is False
    read = _module("read", path)
    assert read.returncode == 0, read.stderr
    checked = json.loads(read.stdout)
    # A read also names the file it checked (volume and file id), which a write does not.
    assert {key: checked[key] for key in answer if key != "dacl"} == {
        key: value for key, value in answer.items() if key != "dacl"
    }
    assert checked["grants_others"] is False
    assert isinstance(checked["admin"], bool)


@windows_only
def test_on_this_host_write_never_overwrites_and_replace_does(tmp_path):
    path = tmp_path / "admin-token"
    path.write_text("old\n", encoding="utf-8")

    refused = _module("write", path)
    assert refused.returncode == winacl.EXIT_EXISTS, refused.stderr
    assert path.read_text(encoding="utf-8") == "old\n"

    replaced = _module("replace", path)
    assert replaced.returncode == 0, replaced.stderr
    assert path.read_text(encoding="utf-8") == f"{TOKEN}\n"
    assert json.loads(_module("read", path).stdout)["grants_others"] is False
    # No temporary file is left either way.
    assert sorted(p.name for p in tmp_path.iterdir()) == ["admin-token"]


@windows_only
def test_on_this_host_replace_fails_while_the_old_file_is_held_open(tmp_path):
    path = tmp_path / "admin-token"
    path.write_text("old\n", encoding="utf-8")

    with path.open("rb"):  # Python opens without FILE_SHARE_DELETE
        held = _module("replace", path)

    # Exit 4 only for a sharing violation; access denied (what a rename over an open file
    # typically gets) is a plain failure with its code in the diagnosis.
    if held.returncode == winacl.EXIT_IN_USE:
        assert "win32 error 32" in held.stderr
    else:
        assert held.returncode == winacl.EXIT_ERROR, held.stderr
        assert "win32 error 5" in held.stderr
    assert path.read_text(encoding="utf-8") == "old\n"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["admin-token"]


@windows_only
def test_on_this_host_a_file_others_can_read_says_so(tmp_path):
    path = tmp_path / "inherited"
    path.write_text("x", encoding="utf-8")  # inherits the temp folder's entries (SYSTEM, ...)

    answer = json.loads(_module("read", path).stdout)

    assert answer["grants_others"] is True
    assert answer["owner"].startswith("S-1-")


@windows_only
def test_on_this_host_read_names_the_file_as_os_stat_does(tmp_path):
    path = tmp_path / "admin-token"
    assert _module("write", path).returncode == 0

    answer = json.loads(_module("read", path).stdout)

    stat = os.stat(path)
    assert int(answer["file_id"]) == stat.st_ino
    assert int(answer["volume"]) == stat.st_dev & 0xFFFFFFFF


@windows_only
def test_on_this_host_read_refuses_a_symbolic_link(tmp_path):
    target = tmp_path / "admin-token"
    assert _module("write", target).returncode == 0
    link = tmp_path / "link"
    try:
        link.symlink_to(target)
    except OSError as exc:  # no SeCreateSymbolicLinkPrivilege and no Developer Mode
        pytest.skip(f"cannot create a symbolic link here: {exc}")

    result = _module("read", link)

    assert result.returncode == winacl.EXIT_ERROR
    assert result.stdout == ""
    assert "a reparse point" in result.stderr


@windows_only
def test_on_this_host_read_refuses_a_junction(tmp_path):
    winapi = importlib.import_module("_winapi")  # Windows only

    folder = tmp_path / "folder"
    folder.mkdir()
    junction = tmp_path / "junction"
    winapi.CreateJunction(str(folder), str(junction))

    result = _module("read", junction)

    assert result.returncode == winacl.EXIT_ERROR
    assert result.stdout == ""


@windows_only
def test_on_this_host_a_missing_file_exits_2(tmp_path):
    result = _module("read", tmp_path / "missing")
    assert result.returncode == winacl.EXIT_ERROR
    assert "win32 error 2" in result.stderr


@windows_only
@pytest.mark.parametrize("mode", [0o777, 0o700])
def test_on_this_host_limit_leaves_a_new_folder_to_this_account(tmp_path, mode):
    """0o777: a folder that inherits the temp folder's entries (as Node.js makes one); 0o700:
    the explicit SYSTEM, Administrators and OWNER RIGHTS entries Python 3.12.4+ gives it."""
    folder = tmp_path / "data"
    folder.mkdir(mode=mode)
    assert json.loads(_module("folder", folder).stdout)["sid"].startswith("S-1-")

    limited = _module("limit", folder)

    assert limited.returncode == 0, limited.stderr
    answer = json.loads(limited.stdout)
    assert answer["sid"] == winacl.WindowsApi().current_sid()
    assert answer["grants_others"] is False
    # Protected, and one entry: this account's full control, inherited by files and folders.
    assert answer["dacl"].startswith("D:P"), answer["dacl"]
    assert answer["dacl"].count("(") == 1, answer["dacl"]
    assert "(A;OICI;FA;;;" in answer["dacl"], answer["dacl"]
    # The same through a check (no link at the path), and a file made in it lets nobody else in
    # either.
    assert json.loads(_module("folder", folder).stdout) == {**answer, "link_owner": None}
    (folder / "file").write_text("x", encoding="utf-8")
    inside = _module("read", folder / "file")
    assert inside.returncode == 0, inside.stderr
    assert json.loads(inside.stdout)["grants_others"] is False


@windows_only
def test_on_this_host_limit_refuses_a_junction_and_folder_follows_it(tmp_path):
    winapi = importlib.import_module("_winapi")  # Windows only

    target = tmp_path / "target"
    target.mkdir()
    junction = tmp_path / "junction"
    winapi.CreateJunction(str(target), str(junction))
    before = _module("folder", target)
    assert before.returncode == 0, before.stderr

    refused = _module("limit", junction)

    assert refused.returncode == winacl.EXIT_ERROR
    assert refused.stdout == ""
    assert "a reparse point" in refused.stderr
    # The folder it leads to is unchanged, and a check of the junction reads that folder.
    assert _module("folder", target).stdout == before.stdout
    followed = _module("folder", junction)
    assert followed.returncode == 0, followed.stderr
    checked = json.loads(followed.stdout)
    # The folder it leads to, and the owner of the junction itself: this account made it.
    sid = winacl.WindowsApi().current_sid()
    assert checked == {**json.loads(before.stdout), "link_owner": checked["link_owner"]}
    assert json.loads(before.stdout)["link_owner"] is None
    assert checked["link_owner"] in (sid, ADMINISTRATORS)


@windows_only
def test_on_this_host_folder_and_limit_refuse_a_file(tmp_path):
    path = tmp_path / "file"
    path.write_text("x", encoding="utf-8")
    for command in ("folder", "limit"):
        result = _module(command, path)
        assert result.returncode == winacl.EXIT_ERROR, command
        assert "a file, not a folder" in result.stderr, command


@windows_only
def test_on_this_host_mkdir_makes_a_folder_private_from_the_start(tmp_path):
    folder = tmp_path / "new" / "data"  # the folder above is missing too

    made = _module("mkdir", folder)

    assert made.returncode == 0, made.stderr
    answer = json.loads(made.stdout)
    sid = winacl.WindowsApi().current_sid()
    # Owned by this account (also when elevated), protected, one entry: its own full control,
    # inherited by files and folders.
    assert answer["owner"] == sid
    assert answer["sid"] == sid
    assert answer["grants_others"] is False
    assert isinstance(answer["admin"], bool)
    for created in (folder, folder.parent):
        checked = json.loads(_module("folder", created).stdout)
        assert checked["owner"] == sid
        assert checked["link_owner"] is None
        assert checked["dacl"].startswith("D:P"), checked
        assert checked["dacl"].count("(") == 1, checked
        assert "(A;OICI;FA;;;" in checked["dacl"], checked
        assert checked["grants_others"] is False
    (folder / "file").write_text("x", encoding="utf-8")
    inside = json.loads(_module("read", folder / "file").stdout)
    assert inside["grants_others"] is False


@windows_only
def test_on_this_host_mkdir_refuses_an_existing_folder_and_leaves_it(tmp_path):
    folder = tmp_path / "data"
    folder.mkdir()
    before = _module("folder", folder).stdout

    refused = _module("mkdir", folder)

    assert refused.returncode == winacl.EXIT_EXISTS, refused.stderr
    assert refused.stdout == ""
    assert "win32 error 183" in refused.stderr
    assert _module("folder", folder).stdout == before


@windows_only
def test_on_this_host_mkdir_refuses_a_junction_in_place_of_the_folder(tmp_path):
    winapi = importlib.import_module("_winapi")  # Windows only

    target = tmp_path / "target"
    target.mkdir()
    junction = tmp_path / "junction"
    winapi.CreateJunction(str(target), str(junction))
    before = _module("folder", target).stdout

    refused = _module("mkdir", junction)

    assert refused.returncode == winacl.EXIT_EXISTS, refused.stderr
    assert _module("folder", target).stdout == before
