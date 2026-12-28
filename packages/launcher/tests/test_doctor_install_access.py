"""`polder doctor` on an install folder that other local accounts may change (rc.1 finding 20).

The gateway trusts ``agents/*/agent.yaml`` like code (ADR 0025), so an install folder that
another account may write in lets that account run code as the user. Windows: the access list
(a fake of ``polder_sdk.winacl`` stands in for the Windows calls); macOS and Linux: mode bits
and owner (a fake ``stat``). Offline; folders live in tmp_path.

    uv run pytest packages/launcher/tests/test_doctor_install_access.py -q
"""

from __future__ import annotations

import errno
import json
import os
import shlex
import stat
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path, PureWindowsPath

import pytest

from polder_launcher import doctor
from polder_launcher.layout import Installation
from polder_sdk import winacl

USER_ID = 1000
AUTHENTICATED_USERS = "S-1-5-11"
OTHER = "S-1-5-21-1000-1000-1000-1002"
CAPABILITY = "S-1-15-3-1024-1"
ALL_APP_PACKAGES = "S-1-15-2-1"
USER = "S-1-5-21-1000-1000-1000-1001"
SYSTEM = "S-1-5-18"
ADMINISTRATORS = "S-1-5-32-544"
MODIFY = 0x1301BF
FULL = 0x1F01FF
READ_EXECUTE = 0x1200A9


def _installation(
    tmp_path: Path,
    *,
    bundle: bool = True,
    agents: bool = True,
    agent_ids: tuple[str, ...] = ("files",),
    name: str = "polder",
) -> Installation:
    root = tmp_path / name
    (root / "tools").mkdir(parents=True)
    (root / "tools" / "run-all.py").write_text("# stub\n", encoding="utf-8")
    if bundle:
        marker = {
            "version": 1,
            "release": "0.1.0b1",
            "os": sys.platform,
            "arch": "arm64",
            "runtime": {
                "python": "runtime/python",
                "node": "runtime/node",
                "llama_cpp": "runtime/llama.cpp",
            },
        }
        (root / "bundle.json").write_text(json.dumps(marker), encoding="utf-8")
    if agents:
        (root / "agents").mkdir()
        for agent in agent_ids:
            (root / "agents" / agent).mkdir()
            (root / "agents" / agent / "agent.yaml").write_text("id: x\n", encoding="utf-8")
    return Installation(root=root, env={})


# --- Windows ---------------------------------------------------------------------------------

#: Where the fixture below puts tmp_path on a (pretend) Windows computer.
BASE = "C:\\Users\\someone\\Polder"  # hygiene: allow
ROOT = BASE + "\\polder"
FILE_ATTRIBUTES = 0x20  # FILE_ATTRIBUTE_ARCHIVE: a file
INHERIT = 0x03  # (OI)(CI)
INHERIT_ONLY = 0x0B  # (OI)(CI)(IO)


def _security(
    *entries: tuple[int, str, int] | tuple[int, str, int, int], owner: str = USER
) -> winacl.Security:
    return winacl.Security(
        owner,
        tuple((entry[0], entry[1]) for entry in entries),
        f"O:{owner}D:AI",
        tuple(entry[2] for entry in entries),
        tuple(entry[3] if len(entry) == 4 else 0 for entry in entries),
    )


#: What a folder made directly under a drive root inherits (Authenticated Users: Modify).
DRIVE_ROOT = _security(
    (0, SYSTEM, FULL), (0, ADMINISTRATORS, FULL), (0, USER, FULL), (0, AUTHENTICATED_USERS, MODIFY)
)
#: What a folder in the user's profile has: SYSTEM, Administrators and the user.
PER_USER = _security((0, SYSTEM, FULL), (0, ADMINISTRATORS, FULL), (0, USER, FULL))
#: The system drive's root itself: Authenticated Users may add a folder and get Modify on what is
#: made in it (inherit only); owned by TrustedInstaller.
SYSTEM_DRIVE = _security(
    (0, SYSTEM, FULL, INHERIT),
    (0, ADMINISTRATORS, FULL, INHERIT),
    (0, "S-1-5-32-545", READ_EXECUTE, INHERIT),
    (0, AUTHENTICATED_USERS, MODIFY, INHERIT_ONLY),
    (0, AUTHENTICATED_USERS, 0x0004),
    owner=winacl.TRUSTED_INSTALLER_SID,
)

#: The folders above ROOT as a per-user installation has them.
SAFE_ABOVE = {
    BASE: PER_USER,
    "C:\\Users\\someone": PER_USER,  # hygiene: allow
    "C:\\Users": PER_USER,  # hygiene: allow
    "C:\\": SYSTEM_DRIVE,
}


class FakeWindows:
    """The Windows calls ``folder_write_access`` makes. ``securities`` maps a Windows path (as a
    string) to its access list; any other path has ``default``. A path ending in ``.yaml`` is a
    file."""

    def __init__(
        self,
        default: winacl.Security = PER_USER,
        securities: dict[str, winacl.Security] | None = None,
        *,
        attributes: int | None = None,
    ) -> None:
        self.default = default
        self.securities = securities or {}
        self.attributes = attributes
        self.opened: list[str] = []

    def current_sid(self) -> str:
        return USER

    def open_folder(self, path: PureWindowsPath, *, follow: bool, write_dac: bool = False) -> int:
        assert follow
        assert not write_dac  # read only
        self.opened.append(str(path))
        return len(self.opened)

    def identity_of_handle(self, handle: int) -> winacl.FileIdentity:
        path = self.opened[handle - 1]
        attributes = self.attributes
        if attributes is None:
            attributes = FILE_ATTRIBUTES if path.endswith(".yaml") else 0x10
        return winacl.FileIdentity(volume=1, file_id=handle, attributes=attributes)

    def security_of_handle(self, handle: int) -> winacl.Security:
        return self.securities.get(self.opened[handle - 1], self.default)

    def close(self, handle: int) -> None:
        pass


def _windows(monkeypatch: pytest.MonkeyPatch, api: FakeWindows) -> FakeWindows:
    monkeypatch.setattr(winacl, "WindowsApi", lambda: api)
    return api


@pytest.fixture
def windows_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Read a tmp_path path as one under BASE (the test host may not be Windows)."""

    def convert(text: str) -> PureWindowsPath:
        relative = Path(text).relative_to(tmp_path)
        return PureWindowsPath(BASE, *relative.parts)

    monkeypatch.setattr(doctor, "PureWindowsPath", convert)


def _access(installation: Installation, platform: str) -> list[doctor.Check]:
    return doctor._install_access(installation, platform)


def test_windows_a_folder_that_authenticated_users_may_modify_is_one_warning(
    tmp_path, monkeypatch, windows_path
):
    installation = _installation(tmp_path, agent_ids=("files", "mail"))
    api = _windows(monkeypatch, FakeWindows(DRIVE_ROOT, SAFE_ABOVE))

    [check] = _access(installation, "win32")

    assert check.level == doctor.WARN
    # Every path with the same finding, in one warning (five by name, the rest counted).
    assert check.text == (
        "other accounts on this computer may change the installation folder, agents/, tools/, "
        "agents/files/, agents/files/agent.yaml and 2 more: "
        f"Authenticated Users ({AUTHENTICATED_USERS})."
    )
    assert "%LOCALAPPDATA%\\Programs\\Polder" in check.fix
    assert "remove the write permission" in check.fix
    assert str(installation.root) in check.fix
    assert "folders above it" not in check.fix
    assert "like code" in check.fix
    assert api.opened == [
        ROOT,
        ROOT + "\\agents",
        ROOT + "\\tools",
        ROOT + "\\agents\\files",
        ROOT + "\\agents\\files\\agent.yaml",
        ROOT + "\\agents\\mail",
        ROOT + "\\agents\\mail\\agent.yaml",
        BASE,
        "C:\\Users\\someone",  # hygiene: allow
        "C:\\Users",  # hygiene: allow
        "C:\\",
    ]


def test_windows_a_per_user_folder_says_nothing(tmp_path, monkeypatch, windows_path):
    installation = _installation(tmp_path)
    _windows(monkeypatch, FakeWindows(PER_USER, {"C:\\": SYSTEM_DRIVE}))

    assert _access(installation, "win32") == []


def test_windows_read_only_access_for_others_is_no_finding(tmp_path, monkeypatch, windows_path):
    installation = _installation(tmp_path)
    readable = _security((0, USER, FULL), (0, AUTHENTICATED_USERS, READ_EXECUTE))
    _windows(monkeypatch, FakeWindows(readable))

    assert _access(installation, "win32") == []


def test_windows_writable_agents_under_a_safe_root_names_only_agents(
    tmp_path, monkeypatch, windows_path
):
    installation = _installation(tmp_path)
    _windows(monkeypatch, FakeWindows(PER_USER, {ROOT + "\\agents": DRIVE_ROOT}))

    [check] = _access(installation, "win32")

    assert check.text.startswith("other accounts on this computer may change agents/:")
    assert "the installation folder" not in check.text


@pytest.mark.parametrize(
    ("path", "name"),
    [
        ("\\tools", "tools/"),
        ("\\agents\\files", "agents/files/"),
        ("\\agents\\files\\agent.yaml", "agents/files/agent.yaml"),
    ],
)
def test_windows_tools_and_each_agent_and_manifest_are_read(
    tmp_path, monkeypatch, windows_path, path, name
):
    installation = _installation(tmp_path)
    _windows(monkeypatch, FakeWindows(PER_USER, {ROOT + path: DRIVE_ROOT}))

    [check] = _access(installation, "win32")

    assert check.text == (
        f"other accounts on this computer may change {name}: "
        f"Authenticated Users ({AUTHENTICATED_USERS})."
    )


def test_windows_different_writers_are_named_in_one_warning(tmp_path, monkeypatch, windows_path):
    installation = _installation(tmp_path, agent_ids=())
    other = _security((0, USER, FULL), (0, OTHER, FULL))
    _windows(monkeypatch, FakeWindows(PER_USER, {ROOT: DRIVE_ROOT, ROOT + "\\agents": other}))

    [check] = _access(installation, "win32")

    assert check.text == (
        "other accounts on this computer may change the installation folder: "
        f"Authenticated Users ({AUTHENTICATED_USERS}); agents/: {OTHER}."
    )


def test_windows_a_folder_owned_by_another_account_is_a_warning(
    tmp_path, monkeypatch, windows_path
):
    installation = _installation(tmp_path, agents=False)
    owned = _security((0, USER, FULL), owner=OTHER)
    _windows(monkeypatch, FakeWindows(PER_USER, {ROOT: owned}))

    [check] = _access(installation, "win32")

    assert OTHER in check.text


def test_windows_a_folder_above_that_others_may_modify_is_named(
    tmp_path, monkeypatch, windows_path
):
    # The old advice: a Polder folder on the system drive. It grants Modify, which holds DELETE.
    installation = _installation(tmp_path)
    _windows(monkeypatch, FakeWindows(PER_USER, {BASE: DRIVE_ROOT, "C:\\": SYSTEM_DRIVE}))

    [check] = _access(installation, "win32")

    assert check.text == (
        f"other accounts on this computer may change {BASE} (above the installation folder): "
        f"Authenticated Users ({AUTHENTICATED_USERS}) may rename what is in it."
    )
    assert "and the folders above it named here" in check.fix


@pytest.mark.parametrize("app", [CAPABILITY, ALL_APP_PACKAGES])
def test_windows_an_app_sandbox_is_a_warning_of_its_own(tmp_path, monkeypatch, windows_path, app):
    installation = _installation(tmp_path, agents=False)
    sandboxed = _security((0, USER, FULL), (0, app, MODIFY))
    _windows(monkeypatch, FakeWindows(PER_USER, {ROOT: sandboxed, BASE: sandboxed}))

    [check] = _access(installation, "win32")

    assert check.level == doctor.WARN
    assert check.text == (
        f"apps in a Windows sandbox may change the installation folder: {app}; "
        f"{BASE} (above the installation folder): {app} may rename what is in it. "
        "No other account gets access through this."
    )
    assert "remove the entry" in check.fix
    assert "like code" in check.fix
    assert "move the installation" not in check.fix


def test_windows_an_app_sandbox_does_not_hide_an_account(tmp_path, monkeypatch, windows_path):
    installation = _installation(tmp_path, agents=False)
    both = _security((0, USER, FULL), (0, CAPABILITY, MODIFY), (0, AUTHENTICATED_USERS, MODIFY))
    _windows(monkeypatch, FakeWindows(PER_USER, {ROOT: both}))

    accounts, apps = _access(installation, "win32")

    assert (accounts.level, apps.level) == (doctor.WARN, doctor.WARN)
    assert accounts.text == (
        "other accounts on this computer may change the installation folder: "
        f"Authenticated Users ({AUTHENTICATED_USERS})."
    )
    assert apps.text.startswith(
        f"apps in a Windows sandbox may change the installation folder: {CAPABILITY}."
    )


def test_windows_the_system_drive_root_is_no_finding(tmp_path, monkeypatch, windows_path):
    """Adding a folder and inherit-only Modify do not let anyone rename what is there."""
    installation = _installation(tmp_path)
    api = _windows(monkeypatch, FakeWindows(PER_USER, {"C:\\": SYSTEM_DRIVE}))

    assert _access(installation, "win32") == []
    assert api.opened[-1] == "C:\\"


def test_windows_no_agents_folder_is_not_looked_at(tmp_path, monkeypatch, windows_path):
    installation = _installation(tmp_path, agents=False)
    api = _windows(monkeypatch, FakeWindows(DRIVE_ROOT))

    [check] = _access(installation, "win32")

    assert "agents/" not in check.text
    assert not any("agents" in path for path in api.opened)


def test_windows_agent_folders_are_bounded(tmp_path, monkeypatch, windows_path):
    installation = _installation(tmp_path, agent_ids=("a", "b", "c"))
    monkeypatch.setattr(doctor, "_ACCESS_MAX_AGENTS", 2)
    api = _windows(monkeypatch, FakeWindows(PER_USER))

    assert _access(installation, "win32") == [
        doctor.Check(doctor.OK, "the access of 1 more agent folder(s) was not checked")
    ]
    assert ROOT + "\\agents\\b\\agent.yaml" in api.opened
    assert not any("agents\\c" in path for path in api.opened)


def test_windows_folders_above_are_bounded(tmp_path, monkeypatch, windows_path):
    installation = _installation(tmp_path)
    monkeypatch.setattr(doctor, "_ACCESS_MAX_PARENTS", 1)
    api = _windows(monkeypatch, FakeWindows(PER_USER))

    _access(installation, "win32")

    assert api.opened[-1] == BASE


def test_windows_a_checkout_is_checked_too(tmp_path, monkeypatch, windows_path):
    installation = _installation(tmp_path, bundle=False)
    _windows(monkeypatch, FakeWindows(DRIVE_ROOT))

    [check] = _access(installation, "win32")

    assert check.level == doctor.WARN


def test_windows_an_unreadable_access_list_says_so(tmp_path, monkeypatch, windows_path):
    installation = _installation(tmp_path, agent_ids=())

    class Failing(FakeWindows):
        def security_of_handle(self, handle: int) -> winacl.Security:
            if self.opened[handle - 1] == ROOT + "\\agents":
                raise winacl.Win32Error("GetSecurityInfo", 5)
            return super().security_of_handle(handle)

    _windows(monkeypatch, Failing(PER_USER))

    assert _access(installation, "win32") == [
        doctor.Check(doctor.OK, "could not check the access of agents/")
    ]


def test_windows_a_file_in_place_of_a_folder_says_so(tmp_path, monkeypatch, windows_path):
    installation = _installation(tmp_path, agents=False)
    _windows(monkeypatch, FakeWindows(DRIVE_ROOT, attributes=FILE_ATTRIBUTES))

    [check] = _access(installation, "win32")

    assert check.level == doctor.OK
    assert check.text.startswith("could not check the access of the installation folder, tools/")


def test_windows_a_failing_check_never_stops_the_doctor(tmp_path):
    installation = _installation(tmp_path)

    def broken(path: PureWindowsPath, kind: str) -> list[str] | None:
        raise RuntimeError("unexpected")

    [check] = doctor._install_access(installation, "win32", writers=broken)

    assert check.level == doctor.OK
    assert check.text.startswith("could not check the access of the installation folder")
    assert "unexpected" in check.text


@pytest.mark.skipif(sys.platform == "win32", reason="a POSIX path is no Windows path")
def test_windows_a_path_that_is_not_a_windows_path_is_not_read(tmp_path, monkeypatch):
    installation = _installation(tmp_path)
    api = _windows(monkeypatch, FakeWindows(DRIVE_ROOT))

    assert doctor._windows_writers(PureWindowsPath(str(installation.root)), "folder") is None
    assert api.opened == []


def test_windows_a_drive_root_is_read_only_as_a_folder_above(monkeypatch):
    api = _windows(monkeypatch, FakeWindows(SYSTEM_DRIVE))

    assert doctor._windows_writers(PureWindowsPath("C:\\"), "folder") is None
    assert doctor._windows_writers(PureWindowsPath("C:\\"), "parent") == []
    assert api.opened == ["C:\\"]


def test_windows_off_windows_the_real_calls_fail_and_say_so(tmp_path, monkeypatch, windows_path):
    if sys.platform == "win32":
        pytest.skip("this host is Windows")
    installation = _installation(tmp_path)

    [check] = _access(installation, "win32")

    assert check.level == doctor.OK
    assert check.text.startswith("could not check the access of")


def test_run_checks_includes_the_finding(tmp_path, monkeypatch):
    installation = _installation(tmp_path)
    seen: list[str] = []

    def access(inst: Installation, platform: str) -> list[doctor.Check]:
        seen.append(platform)
        return [doctor.Check(doctor.WARN, "writable", "fix it")]

    def run(cmd, **kwargs):
        report = {"profile": "cpu-16gb", "gateway_url": "http://127.0.0.1:3000/", "services": []}
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(report), stderr="")

    monkeypatch.setattr(doctor, "_install_access", access)

    checks = doctor.run_checks(installation, [], run=run, which=lambda name: None, platform="win32")

    assert checks[-1] == doctor.Check(doctor.WARN, "writable", "fix it")
    assert seen == ["win32"]


# --- macOS and Linux -------------------------------------------------------------------------


def _info(mode: int, uid: int = USER_ID, gid: int = 20) -> os.stat_result:
    return os.stat_result((stat.S_IFDIR | mode, 0, 0, 2, uid, gid, 0, 0, 0, 0))


def _not_private(gid: int) -> bool:
    return False


def _private(gid: int) -> bool:
    return True


def _no_acl(path: Path, kind: str) -> str | None:
    return ""


@pytest.mark.parametrize("mode", [0o700, 0o750, 0o755, 0o500])
def test_posix_a_folder_only_the_user_may_write_is_fine(mode):
    assert doctor._posix_exposure(_info(mode), USER_ID, _not_private) == ""


def test_posix_a_root_owned_folder_nobody_else_writes_is_fine():
    assert doctor._posix_exposure(_info(0o755, uid=0), USER_ID, _not_private) == ""


@pytest.mark.parametrize(
    ("mode", "uid", "private", "expected"),
    [
        (0o777, USER_ID, _not_private, "everyone may write in it (mode 0777)"),
        (0o757, USER_ID, _private, "everyone may write in it (mode 0757)"),
        (0o775, USER_ID, _not_private, "its group may write in it (mode 0775)"),
        (0o1777, USER_ID, _not_private, "everyone may write in it (mode 1777)"),
        (0o755, 1001, _not_private, "it belongs to another user (uid 1001) (mode 0755)"),
        (
            0o777,
            1001,
            _not_private,
            "everyone may write in it and it belongs to another user (uid 1001) (mode 0777)",
        ),
    ],
)
def test_posix_who_may_change_the_folder(mode, uid, private, expected):
    assert doctor._posix_exposure(_info(mode, uid=uid), USER_ID, private) == expected


@pytest.mark.parametrize(
    ("mode", "uid", "expected"),
    [
        (0o777, 0, "everyone may rename what is in it (mode 0777)"),
        (0o775, 0, "its group may rename what is in it (mode 0775)"),
        (0o1777, 0, ""),  # /tmp: the sticky bit keeps others from renaming what is not theirs
        (0o1775, 0, ""),
        (0o1755, 1001, "it belongs to another user (uid 1001) (mode 1755)"),
        (0o755, 0, ""),
    ],
)
def test_posix_a_folder_above_matters_for_renaming(mode, uid, expected):
    info = _info(mode, uid=uid)

    assert doctor._posix_exposure(info, USER_ID, _not_private, parent=True) == expected


def test_posix_a_group_only_the_user_is_in_is_no_finding():
    assert doctor._posix_exposure(_info(0o775), USER_ID, _private) == ""


posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX account database")


@posix_only
def test_posix_the_private_group_check_reads_the_group_database():
    import grp
    import pwd

    uid = os.geteuid()
    gid = pwd.getpwuid(uid).pw_gid
    # Whatever the host's convention, the answer follows the account database.
    group = grp.getgrgid(gid)
    user = pwd.getpwuid(uid)
    expected = (
        group.gr_name == user.pw_name
        and set(group.gr_mem) <= {user.pw_name}
        and not any(entry.pw_gid == gid and entry.pw_uid != uid for entry in pwd.getpwall())
    )
    assert doctor._group_is_private(gid, uid) is expected
    assert doctor._group_is_private(2**31 - 2, uid) is False  # no such group


def _accounts(monkeypatch: pytest.MonkeyPatch, *others: tuple[str, int, int]) -> None:
    """An account database with "me" (uid 1000, group "me", gid 1000) and ``others``."""
    import grp
    import pwd

    def entry(name: str, uid: int, gid: int) -> pwd.struct_passwd:
        return pwd.struct_passwd((name, "x", uid, gid, "", "/nonexistent", "/bin/sh"))

    accounts = [entry("me", 1000, 1000), *(entry(*other) for other in others)]
    monkeypatch.setattr(pwd, "getpwuid", lambda uid: next(a for a in accounts if a.pw_uid == uid))
    monkeypatch.setattr(pwd, "getpwall", lambda: accounts)
    monkeypatch.setattr(grp, "getgrgid", lambda gid: grp.struct_group(("me", "x", 1000, [])))


@posix_only
def test_posix_a_group_that_is_another_accounts_primary_group_is_not_private(monkeypatch):
    _accounts(monkeypatch)
    assert doctor._group_is_private(1000, 1000) is True

    _accounts(monkeypatch, ("backup", 1001, 1000))
    assert doctor._group_is_private(1000, 1000) is False


@posix_only
def test_posix_an_account_database_that_cannot_be_listed_is_not_private(monkeypatch):
    import pwd

    _accounts(monkeypatch)

    def fails() -> list[pwd.struct_passwd]:
        raise OSError("the directory service does not answer")

    monkeypatch.setattr(pwd, "getpwall", fails)

    assert doctor._group_is_private(1000, 1000) is False


@pytest.mark.parametrize(
    ("names", "kind", "expected"),
    [
        ([], "folder", ""),
        (["user.note", "security.selinux"], "folder", ""),
        (["system.posix_acl_access"], "folder", doctor._HAS_ACL),
        (["system.posix_acl_access"], "file", doctor._HAS_ACL),
        (["system.posix_acl_access"], "parent", doctor._HAS_ACL),
        (["system.posix_acl_default"], "folder", doctor._HAS_ACL),
        (["system.posix_acl_default"], "parent", ""),  # passes on only, to what is made there
    ],
)
@pytest.mark.skipif(sys.platform != "linux", reason="POSIX access lists as Linux shows them")
def test_linux_an_access_list_is_a_finding(monkeypatch, tmp_path, names, kind, expected):
    monkeypatch.setattr(os, "listxattr", lambda path: names)

    assert doctor._posix_acl(tmp_path, kind) == expected


@pytest.mark.parametrize(("code", "expected"), [(errno.ENOTSUP, ""), (errno.EACCES, None)])
@pytest.mark.skipif(sys.platform != "linux", reason="POSIX access lists as Linux shows them")
def test_linux_extended_attributes_that_cannot_be_listed(monkeypatch, tmp_path, code, expected):
    def fails(path: Path) -> list[str]:
        raise OSError(code, os.strerror(code))

    monkeypatch.setattr(os, "listxattr", fails)

    assert doctor._posix_acl(tmp_path, "folder") == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # A home folder's default list (acl_to_text).
        ("!#acl 1\ngroup:ABCDEFAB-CDEF-ABCD-EFAB-CDEF0000000C:everyone:12:deny:delete\n", False),
        ("!#acl 1\n", False),
        ("!#acl 1\nuser:FFFFEEEE-DDDD-CCCC-BBBB-AAAA000001F5:someone:501:allow:add_file\n", True),
        (
            "!#acl 1\ngroup:ABCDEFAB-CDEF-ABCD-EFAB-CDEF0000000C:everyone:12:deny:delete\n"
            "group:ABCDEFAB-CDEF-ABCD-EFAB-CDEF0000000C:everyone:12:allow:write\n",
            True,
        ),
        ("!#acl 1\nsomething else\n", True),  # cannot be read: fail closed
    ],
)
def test_macos_an_access_list_counts_unless_it_only_denies(text, expected):
    assert doctor._macos_acl_allows(text) is expected


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS access lists")
def test_macos_on_this_host_a_new_folder_has_no_access_list(tmp_path):
    assert doctor._posix_acl(tmp_path, "folder") == ""


def _fake_stat(
    modes: dict[str, os.stat_result], default: os.stat_result | None = None
) -> Callable[[Path], os.stat_result]:
    """Mode by path name below the installation; ``default`` (root-owned 0755) elsewhere."""

    def stat_of(path: Path) -> os.stat_result:
        return modes.get(path.name, default or _info(0o755, uid=0))

    return stat_of


def _posix_access(
    installation: Installation,
    modes: dict[str, os.stat_result],
    *,
    platform: str = "linux",
    acl_of: Callable[[Path, str], str | None] = _no_acl,
) -> list[doctor.Check]:
    return doctor._install_access(
        installation,
        platform,
        stat_of=_fake_stat(modes, _info(0o755)),
        uid=lambda: USER_ID,
        acl_of=acl_of,
    )


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_posix_a_world_writable_bundle_is_one_warning(tmp_path, platform):
    installation = _installation(tmp_path, agent_ids=())
    modes = {"polder": _info(0o777), "agents": _info(0o777)}

    [check] = _posix_access(installation, modes, platform=platform)

    assert check.level == doctor.WARN
    assert check.text == (
        "other accounts on this computer may change the installation folder and agents/: "
        "everyone may write in it (mode 0777)."
    )
    assert "~/Polder" in check.fix
    assert f"chmod -R go-w {shlex.quote(str(installation.root))}" in check.fix
    assert "access lists" in check.fix
    assert "like code" in check.fix


def test_posix_the_chmod_fix_quotes_the_folder(tmp_path):
    installation = _installation(tmp_path, name="my polder")

    [check] = _posix_access(installation, {"my polder": _info(0o777)})

    assert f"`chmod -R go-w '{installation.root}'`" in check.fix


@pytest.mark.parametrize(
    ("name", "shown"),
    [
        ("agents", "agents/"),
        ("tools", "tools/"),
        ("files", "agents/files/"),
        ("agent.yaml", "agents/files/agent.yaml"),
    ],
)
def test_posix_each_path_in_the_installation_is_read(tmp_path, name, shown):
    installation = _installation(tmp_path)

    [check] = _posix_access(installation, {name: _info(0o757)})

    assert check.text == (
        f"other accounts on this computer may change {shown}: everyone may write in it (mode 0757)."
    )


def test_posix_a_folder_above_that_others_may_rename_in_is_named(tmp_path):
    installation = _installation(tmp_path)
    above = installation.root.absolute().parent

    [check] = _posix_access(installation, {above.name: _info(0o777)})

    assert check.text == (
        f"other accounts on this computer may change {above} (above the installation folder): "
        "everyone may rename what is in it (mode 0777)."
    )
    assert "folders above it" in check.fix


def test_posix_a_sticky_folder_above_is_fine(tmp_path):
    installation = _installation(tmp_path)
    above = installation.root.absolute().parent

    assert _posix_access(installation, {above.name: _info(0o1777, uid=0)}) == []


def test_posix_an_access_list_is_a_warning(tmp_path):
    installation = _installation(tmp_path, agent_ids=())
    seen: list[tuple[str, str]] = []

    def acl_of(path: Path, kind: str) -> str | None:
        seen.append((path.name, kind))
        return doctor._HAS_ACL if path.name == "agents" else ""

    [check] = _posix_access(installation, {}, acl_of=acl_of)

    assert check.text == (
        "other accounts on this computer may change agents/: it has an access list (check who "
        "may write in it)."
    )
    assert seen[:3] == [("polder", "folder"), ("agents", "folder"), ("tools", "folder")]
    assert seen[3][1] == "parent"


def test_posix_an_access_list_that_cannot_be_read_says_so_but_keeps_the_mode_finding(tmp_path):
    installation = _installation(tmp_path, agents=False)

    def unknown(path: Path, kind: str) -> str | None:
        return None if path.name in ("polder", "tools") else ""

    finding, unchecked = _posix_access(installation, {"polder": _info(0o777)}, acl_of=unknown)

    assert finding.text.endswith(
        "may change the installation folder: everyone may write in it (mode 0777)."
    )
    assert unchecked == doctor.Check(doctor.OK, "could not check the access of tools/")


def test_posix_a_safe_bundle_says_nothing(tmp_path):
    installation = _installation(tmp_path)

    assert _posix_access(installation, {}) == []


def test_posix_a_checkout_is_not_looked_at(tmp_path):
    installation = _installation(tmp_path, bundle=False)

    assert _posix_access(installation, {"polder": _info(0o777), "agents": _info(0o777)}) == []


def test_posix_a_folder_that_cannot_be_read_says_so(tmp_path):
    installation = _installation(tmp_path, agents=False)

    def broken(path: Path) -> os.stat_result:
        if path.name == "tools":
            raise PermissionError(path)
        return _info(0o755)

    checks = doctor._install_access(
        installation, "linux", stat_of=broken, uid=lambda: USER_ID, acl_of=_no_acl
    )

    assert checks == [doctor.Check(doctor.OK, "could not check the access of tools/")]


@pytest.mark.skipif(sys.platform == "win32", reason="mode bits are POSIX")
def test_posix_on_this_host_a_world_writable_bundle_is_a_warning(tmp_path):
    installation = _installation(tmp_path)
    inside = [
        installation.root,
        installation.root / "agents",
        installation.root / "tools",
        installation.root / "agents" / "files",
    ]
    for folder in inside:
        folder.chmod(0o777)

    checks = doctor._install_access(installation, sys.platform)

    [check] = [check for check in checks if check.level == doctor.WARN]
    assert "the installation folder, agents/, tools/" in check.text
    assert "everyone may write in it" in check.text

    for folder in inside:
        folder.chmod(0o700)
    # The folders above tmp_path belong to the host: only what is inside is asserted.
    checks = doctor._install_access(installation, sys.platform)
    assert not any("the installation folder" in check.text for check in checks)
    assert not any("agents/" in check.text for check in checks)


def test_another_system_says_nothing(tmp_path):
    installation = _installation(tmp_path)

    assert doctor._install_access(installation, "freebsd14") == []
