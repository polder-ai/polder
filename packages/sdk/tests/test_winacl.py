"""``python -m polder_sdk.winacl``: owner-only admin token files for the gateway (#453).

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

from polder_sdk import winacl
from polder_sdk.winacl import FileIdentity, Security, Win32Error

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


@dataclass
class FakeApi:
    """Records each Windows call; ``fail`` makes the named call raise. ``security`` is what the
    handle of ``write`` reads back, ``path_security`` and ``identity`` what the handle of ``read``
    (READ_HANDLE) reads."""

    security: Security = OWNER_ONLY
    path_security: Security = OWNER_ONLY
    identity: FileIdentity = PLAIN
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
        return self.identity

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
        "volume": "2882343476",
        "file_id": "844424930206533",
    }
    assert result.out.count("\n") == 1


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
    assert api.names() == ["current_sid", "open_existing"]


def test_a_descriptor_in_another_form_exits_2():
    api = FakeApi(path_security=Security(USER, ((0, USER),), "G:SY"))
    assert run(["read", TARGET], api).code == winacl.EXIT_ERROR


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
        input=f"{token}\n" if command != "read" else "",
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
    stat = path.stat()
    assert (int(checked["volume"]), int(checked["file_id"])) == (stat.st_dev, stat.st_ino)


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
