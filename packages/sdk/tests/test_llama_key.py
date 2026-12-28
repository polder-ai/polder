"""The API key file of the installed inference tiers: ``polder_sdk.llama_key`` (ADR 0026).

Where the file is, which files are refused (and that no message quotes one), and that a new file
is protected before the key is written to it. The clients' side is in test_llama_api_key.py.
"""

from __future__ import annotations

import os
import secrets
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from polder_sdk import llama_key, runfile
from polder_sdk.llama_key import KeyFileError, key_file, read_key, write_key

KEY = "test-key-not-a-secret"
READER = "S-1-5-21-1-2-3-1001"
posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX modes")
windows_only = pytest.mark.skipif(sys.platform != "win32", reason="Windows access lists")


@pytest.fixture
def path(tmp_path: Path) -> Path:
    """A key file as ``write_key`` leaves it, readable by this account only."""
    file = tmp_path / "keys" / "llama-api-key"
    write_key(file, KEY, readers=_me())
    return file


def _overwrite(path: Path, content: bytes) -> None:
    """Replace what is in the key file and keep who may read it. On Windows its readers may not
    write to it, so the account that owns it takes that right first."""
    if sys.platform == "win32":
        grant = f"*{runfile.current_user_sid()}:F"
        command = [runfile.system_icacls(), str(path), "/grant", grant]
        subprocess.run(command, capture_output=True, timeout=60, check=True)
    with path.open("wb") as out:
        out.write(content)


def _me() -> list[str]:
    return [runfile.current_user_sid()] if sys.platform == "win32" else []


# --- Where ------------------------------------------------------------------------------------


def test_the_default_file_per_platform(tmp_path: Path) -> None:
    assert key_file({}, tmp_path, windows=False) == Path("/etc/polder/llama-api-key")
    assert key_file({}, tmp_path, windows=True) == tmp_path / "runtime" / "llama-api-key"
    assert key_file({llama_key.ENV_KEY_FILE: " "}, tmp_path, windows=True).parent.name == "runtime"


def test_the_variable_names_another_file(tmp_path: Path) -> None:
    other = tmp_path / "general-key"

    assert key_file({llama_key.ENV_KEY_FILE: str(other)}) == other


def test_a_relative_file_is_refused() -> None:
    with pytest.raises(KeyFileError, match="must be an absolute path"):
        key_file({llama_key.ENV_KEY_FILE: "keys/llama-api-key"})


# --- Reading ----------------------------------------------------------------------------------


def test_a_missing_file_is_no_key(tmp_path: Path) -> None:
    assert read_key(tmp_path / "llama-api-key") == ""


def test_a_written_key_is_read_back(path: Path) -> None:
    assert read_key(path) == KEY

    write_key(path, "another-key-not-a-secret", readers=_me())

    assert read_key(path) == "another-key-not-a-secret"
    assert os.listdir(path.parent) == [path.name]


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"\n\n",
        b"# comment-without-a-key\n",
        b"SECRETPART-0123456789\nSECRETPART-9876543210\n",
        b"SECRETPART-" + b"a" * 2000,
        b"SECRETPART-" + b"a" * 600,
        "SECRETPART-é-0123456789\n".encode(),
        b"SECRETPART",
    ],
)
def test_a_file_without_exactly_one_key_is_refused(path: Path, content: bytes) -> None:
    _overwrite(path, content)

    with pytest.raises(KeyFileError) as raised:
        read_key(path)

    assert str(path) in str(raised.value)
    assert "SECRETPART" not in str(raised.value)
    assert "comment" not in str(raised.value)


def test_a_folder_is_refused(tmp_path: Path) -> None:
    with pytest.raises(KeyFileError):
        read_key(tmp_path)


@posix_only
def test_a_symbolic_link_is_refused(path: Path, tmp_path: Path) -> None:
    link = tmp_path / "link"
    link.symlink_to(path)

    with pytest.raises(KeyFileError, match="cannot be read by this account"):
        read_key(link)


@posix_only
@pytest.mark.parametrize(
    ("mode", "accepted"),
    [(0o600, True), (0o640, True), (0o400, True), (0o644, False), (0o660, False), (0o604, False)],
)
def test_the_mode_decides_who_may_read(path: Path, mode: int, accepted: bool) -> None:
    path.chmod(mode)

    if accepted:
        assert read_key(path) == KEY
    else:
        with pytest.raises(KeyFileError, match="open to other accounts"):
            read_key(path)


@posix_only
def test_a_file_of_another_account_is_refused(path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = os.fstat

    def owned_by_someone_else(fd: int) -> os.stat_result:
        fields = list(real(fd))
        fields[stat.ST_UID] = os.geteuid() + 4321
        return os.stat_result(fields)

    monkeypatch.setattr(llama_key.os, "fstat", owned_by_someone_else)

    with pytest.raises(KeyFileError, match="belongs to another account"):
        read_key(path)


@pytest.mark.parametrize(
    ("sddl", "problem"),
    [
        (f"D:P(A;;FA;;;BA)(A;;FA;;;SY)(A;;FR;;;{READER})", ""),
        (f"D:P(A;;FA;;;BA)(A;;FR;;;{READER})(A;;FR;;;BU)", "is open to Users"),
        ("D:P(A;;FA;;;SY)(A;;FR;;;WD)", "is open to Everyone"),
        ("D:AI(A;ID;0x1301bf;;;AU)", "is open to Authenticated Users"),
        ("D:NO_ACCESS_CONTROL", "is open to Everyone"),
        ("not an access list", "cannot be understood"),
    ],
)
def test_the_access_list_decides_who_may_read(
    monkeypatch: pytest.MonkeyPatch, sddl: str, problem: str
) -> None:
    monkeypatch.setattr(runfile, "_dacl_sddl", lambda path: sddl)

    found = llama_key._windows_access_problem(Path("llama-api-key"))

    assert (problem in found) if problem else (found == "")


def test_an_unreadable_access_list_is_a_problem(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(path: Path) -> str:
        raise OSError("win32 error 5")

    monkeypatch.setattr(runfile, "_dacl_sddl", refuse)

    assert "win32 error 5" in llama_key._windows_access_problem(Path("llama-api-key"))


# --- Writing ----------------------------------------------------------------------------------


@posix_only
def test_the_new_file_is_for_its_owner_or_one_group(tmp_path: Path) -> None:
    import grp

    path = tmp_path / "llama-api-key"
    write_key(path, KEY)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600

    write_key(path, KEY, group=grp.getgrgid(os.getegid()).gr_name)
    assert stat.S_IMODE(path.stat().st_mode) == 0o640
    assert path.stat().st_gid == os.getegid()
    assert read_key(path) == KEY


@posix_only
def test_a_new_folder_lets_the_readers_through_whatever_the_umask(tmp_path: Path) -> None:
    path = tmp_path / "etc-polder" / "llama-api-key"
    before = os.umask(0o077)
    try:
        write_key(path, KEY)
    finally:
        os.umask(before)

    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o755


@posix_only
def test_an_unknown_group_changes_nothing(path: Path) -> None:
    with pytest.raises(KeyFileError, match="no group"):
        write_key(path, "another-key-not-a-secret", group="no-such-group-here")

    assert read_key(path) == KEY
    assert os.listdir(path.parent) == [path.name]


def test_an_invalid_key_is_refused_without_quoting_it(tmp_path: Path) -> None:
    with pytest.raises(KeyFileError) as raised:
        write_key(tmp_path / "llama-api-key", "two words")

    assert "two words" not in str(raised.value)
    assert os.listdir(tmp_path) == []


class _Icacls:
    """Stands in for icacls: records its argv and what the file held at that moment."""

    def __init__(self, returncode: int = 0) -> None:
        self.returncode = returncode
        self.argv: list[str] = []
        self.content = b"not called"

    def __call__(self, argv: list[str], **_options: Any) -> subprocess.CompletedProcess[str]:
        self.argv = argv
        self.content = Path(argv[1]).read_bytes()
        return subprocess.CompletedProcess(argv, self.returncode, "", "")


@pytest.fixture
def fake_icacls(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(llama_key, "system_icacls", lambda: "icacls")


def test_on_windows_the_access_list_is_set_before_the_key_is_written(
    tmp_path: Path, fake_icacls: None
) -> None:
    path = tmp_path / "llama-api-key"
    icacls = _Icacls()

    write_key(path, KEY, readers=[READER], run=icacls, windows=True)

    assert icacls.content == b""
    assert icacls.argv[-1] == f"*{READER}:R"
    assert Path(icacls.argv[1]).parent != tmp_path, "made where other accounts cannot open it"
    assert path.read_bytes() == f"{KEY}\n".encode()


def test_a_failing_icacls_changes_nothing(tmp_path: Path, fake_icacls: None) -> None:
    path = tmp_path / "llama-api-key"
    path.write_bytes(b"the old file\n")

    with pytest.raises(KeyFileError, match="exit 5"):
        write_key(path, KEY, readers=[READER], run=_Icacls(5), windows=True)

    assert path.read_bytes() == b"the old file\n"
    assert os.listdir(tmp_path) == [path.name]


def test_the_icacls_command(tmp_path: Path) -> None:
    path = tmp_path / "llama-api-key"
    sids = [READER, "S-1-5-18", READER, "S-1-5-32-544", "S-1-5-19"]

    assert llama_key.icacls_readers(path, sids, program="icacls") == [
        "icacls",
        str(path),
        "/inheritance:r",
        "/grant:r",
        "*S-1-5-32-544:F",
        "*S-1-5-18:F",
        f"*{READER}:R",
        "*S-1-5-19:R",
    ]


@pytest.mark.parametrize(
    "sid",
    [
        "polder",
        "",
        "S-1-5-18:F",
        "/reset",
        "S-1-1-0",
        "S-1-5-32-545",
        "S-1-5-113",
        "S-1-5-21-1-2-3-513",
    ],
)
def test_a_reader_that_is_no_single_account_is_refused(sid: str) -> None:
    with pytest.raises(KeyFileError):
        llama_key.icacls_readers(Path("llama-api-key"), [sid], program="icacls")


@pytest.mark.skipif(sys.platform == "win32", reason="named pipes in the file system are POSIX")
def test_a_named_pipe_is_refused_without_waiting(tmp_path: Path) -> None:
    path = tmp_path / "llama-api-key"
    os.mkfifo(path)

    with pytest.raises(KeyFileError, match="not a regular file"):
        read_key(path)


@windows_only
def test_on_windows_the_real_access_list(tmp_path: Path) -> None:
    path = tmp_path / "llama-api-key"
    key = secrets.token_urlsafe(32)
    write_key(path, key, readers=_me())
    assert read_key(path) == key

    subprocess.run(
        [runfile.system_icacls(), str(path), "/grant", "*S-1-1-0:R"],
        check=True,
        capture_output=True,
    )

    with pytest.raises(KeyFileError, match="open to Everyone"):
        read_key(path)
