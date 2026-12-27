"""Detection, validation and the stored choice of an installed LibreOffice (issue #239).

Offline: ``soffice`` is a small script the test writes into a temporary folder (POSIX only for
the tests that run it), and the machine is described by an injected environment, home folder
and directory listing. Nothing here needs LibreOffice. Where this machine can block a program's
network (macOS ``sandbox-exec``, Linux ``bwrap``), the scripts run behind that block, as
LibreOffice would; elsewhere the tests inject a block that adds nothing (``_confined``), and the
network tests say why they skip.

    uv run pytest packages/sdk/tests/test_libreoffice.py -q
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from xml.etree import ElementTree

import pytest

from polder_sdk import libreoffice
from polder_sdk.libreoffice import Choice, LibreOfficeError

posix_only = pytest.mark.skipif(os.name == "nt", reason="the fake soffice is a shell script")

ANSWER = "LibreOffice 24.8.2.1 480(Build:1)"


def _script(folder: Path, body: str, name: str = "soffice", mode: int = 0o755) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    program = folder / name
    program.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    program.chmod(mode)
    return program


def _good(folder: Path, name: str = "soffice") -> Path:
    return _script(folder, f'echo "{ANSWER}"\n', name)


#: :func:`libreoffice.confinement_status` itself, before ``_confined`` may replace it.
REAL_STATUS = libreoffice.confinement_status
#: A block that adds nothing, for machines without a working one (the tests' own stand-in).
PASS_THROUGH = libreoffice.Confinement(True, "test", None, ())


@pytest.fixture(autouse=True)
def _confined(monkeypatch):
    """The real network block where it works on this machine, else :data:`PASS_THROUGH`."""
    if not libreoffice.confinement_status().enforced:
        monkeypatch.setattr(libreoffice, "confinement_status", lambda **_k: PASS_THROUGH)


def _unconfined(monkeypatch, problem: str = "bwrap is missing") -> None:
    status = libreoffice.Confinement(False, "bwrap", problem)
    monkeypatch.setattr(libreoffice, "confinement_status", lambda **_k: status)


# ---------------------------------------------------------------------------
# Detection per operating system
# ---------------------------------------------------------------------------


def test_macos_looks_in_applications_and_the_users_applications():
    found = libreoffice.candidate_paths("Darwin", {}, "/Users/jan.example")
    assert found == [
        "/Applications/LibreOffice.app/Contents/MacOS/soffice",
        "/Users/jan.example/Applications/LibreOffice.app/Contents/MacOS/soffice",
    ]


def test_windows_looks_in_every_program_files_and_on_the_path():
    env = {
        "ProgramFiles": "C:\\Program Files",  # hygiene: allow
        "ProgramFiles(x86)": "C:\\Program Files (x86)",  # hygiene: allow
        "ProgramW6432": "C:\\Program Files",  # hygiene: allow
        "PATH": "C:\\Tools;relative\\bin;;D:\\LO\\program",  # hygiene: allow
    }
    found = libreoffice.candidate_paths("Windows", env, None)
    assert found[:2] == [
        "C:\\Program Files\\LibreOffice\\program\\soffice.exe",  # hygiene: allow
        "C:\\Program Files (x86)\\LibreOffice\\program\\soffice.exe",  # hygiene: allow
    ]
    assert "C:\\Tools\\soffice.exe" in found  # hygiene: allow
    assert "D:\\LO\\program\\soffice.exe" in found  # hygiene: allow
    assert not any(item.startswith("relative") for item in found)


def test_windows_without_program_files_variables_uses_the_default_folder():
    found = libreoffice.candidate_paths("Windows", {}, None)
    assert found == ["C:\\Program Files\\LibreOffice\\program\\soffice.exe"]  # hygiene: allow


def test_linux_looks_on_the_path_then_in_the_usual_folders_then_opt():
    env = {"PATH": "/usr/local/bin:relative:/usr/bin:"}
    found = libreoffice.candidate_paths(
        "Linux", env, None, glob=lambda pattern: ["/opt/libreoffice24.8"]
    )
    assert found == [
        "/usr/local/bin/soffice",
        "/usr/bin/soffice",
        "/usr/lib/libreoffice/program/soffice",
        "/usr/lib64/libreoffice/program/soffice",
        "/opt/libreoffice24.8/program/soffice",
    ]


def test_linux_asks_for_opt_libreoffice_only():
    asked: list[str] = []
    libreoffice.candidate_paths("Linux", {"PATH": ""}, None, glob=lambda p: asked.append(p) or [])
    assert asked == ["/opt/libreoffice*"]


def _only_under(folder: Path):
    """The real checks, but only for files under ``folder``: the test machine may have its own."""

    def check(path: str) -> Path:
        if not path.startswith(str(folder)):
            raise LibreOfficeError("outside the test")
        return libreoffice.check_binary(path)

    return check


@posix_only
def test_detect_keeps_what_passes_the_checks_and_resolves_links(tmp_path):
    bin_dir = tmp_path / "bin"
    real = _good(tmp_path / "opt" / "libreoffice24.8" / "program")
    bin_dir.mkdir()
    (bin_dir / "soffice").symlink_to(real)
    _good(tmp_path / "other", "not-soffice")  # wrong name: never a candidate
    found = libreoffice.detect(
        "Linux",
        {"PATH": f"{bin_dir}:{tmp_path / 'empty'}"},
        tmp_path,
        glob=lambda pattern: [str(real.parent.parent)],
        check=_only_under(tmp_path),
    )
    assert found == [os.path.realpath(real)]  # the link and the opt entry are one installation


def test_detect_finds_nothing_on_a_machine_without_libreoffice(tmp_path):
    found = libreoffice.detect(
        "Linux", {"PATH": str(tmp_path)}, tmp_path, glob=lambda p: [], check=_only_under(tmp_path)
    )
    assert found == []


def test_detect_uses_the_injected_check_for_another_operating_system():
    seen: list[str] = []

    def check(path: str) -> Path:
        seen.append(path)
        raise LibreOfficeError("no")

    assert libreoffice.detect("Darwin", {}, "/Users/jan.example", check=check) == []
    assert len(seen) == 2


# ---------------------------------------------------------------------------
# Static validation
# ---------------------------------------------------------------------------


@posix_only
def test_a_good_program_is_accepted_as_its_real_path(tmp_path):
    program = _good(tmp_path / "program")
    assert libreoffice.check_binary(str(program)) == Path(os.path.realpath(program))


@posix_only
@pytest.mark.parametrize("name", ["soffice", "soffice.bin"])
def test_the_accepted_names(tmp_path, name):
    assert libreoffice.check_binary(str(_good(tmp_path, name))).name == name


def test_an_empty_path_is_refused():
    for raw in ("", "   "):
        with pytest.raises(LibreOfficeError, match="no path"):
            libreoffice.check_binary(raw)


@pytest.mark.parametrize("raw", ["soffice", "./soffice", "program/soffice"])
def test_a_path_that_is_not_absolute_is_refused(raw):
    with pytest.raises(LibreOfficeError, match="absolute"):
        libreoffice.check_binary(raw)


@posix_only
@pytest.mark.parametrize(
    "name", ["bash", "libreoffice", "soffice.sh", "SOFFICE", "soffice.exe.txt"]
)
def test_another_name_is_refused(tmp_path, name):
    with pytest.raises(LibreOfficeError, match="must be named"):
        libreoffice.check_binary(str(_good(tmp_path, name)))


def test_a_missing_file_is_refused(tmp_path):
    with pytest.raises(LibreOfficeError, match="no LibreOffice program"):
        libreoffice.check_binary(str(tmp_path / "soffice"))


def test_a_folder_named_soffice_is_refused(tmp_path):
    (tmp_path / "soffice").mkdir()
    with pytest.raises(LibreOfficeError, match="not a file"):
        libreoffice.check_binary(str(tmp_path / "soffice"))


@posix_only
def test_a_file_that_cannot_be_executed_is_refused(tmp_path):
    program = _script(tmp_path, "exit 0\n", mode=0o644)
    if os.access(program, os.X_OK):
        pytest.skip("root can execute anything")
    with pytest.raises(LibreOfficeError, match="not executable"):
        libreoffice.check_binary(str(program))


@posix_only
@pytest.mark.parametrize("mode", [0o775, 0o757, 0o777])
def test_a_program_that_others_can_write_is_refused(tmp_path, mode):
    program = _good(tmp_path)
    program.chmod(mode)
    with pytest.raises(LibreOfficeError, match="changed by other users"):
        libreoffice.check_binary(str(program))


@posix_only
def test_a_folder_that_others_can_write_is_refused(tmp_path):
    folder = tmp_path / "shared"
    program = _good(folder)
    folder.chmod(0o777)
    try:
        with pytest.raises(LibreOfficeError, match="changed by other users"):
            libreoffice.check_binary(str(program))
    finally:
        folder.chmod(0o755)


@posix_only
def test_a_program_that_belongs_to_another_user_is_refused(tmp_path, monkeypatch):
    program = _good(tmp_path)
    if os.getuid() == 0:
        pytest.skip("root owns everything it is allowed to use")
    monkeypatch.setattr(os, "getuid", lambda: os.stat(program).st_uid + 1)
    with pytest.raises(LibreOfficeError, match="another user"):
        libreoffice.check_binary(str(program))


@posix_only
def test_a_link_to_a_file_with_another_name_is_refused(tmp_path):
    other = _good(tmp_path / "real", "bash")
    link = tmp_path / "soffice"
    link.symlink_to(other)
    with pytest.raises(LibreOfficeError, match="after its links are followed"):
        libreoffice.check_binary(str(link))


@posix_only
def test_a_link_to_soffice_bin_is_accepted_as_the_real_file(tmp_path):
    real = _good(tmp_path / "real", "soffice.bin")
    link = tmp_path / "soffice"
    link.symlink_to(real)
    assert libreoffice.check_binary(str(link)) == Path(os.path.realpath(real))


@posix_only
def test_a_bare_name_is_looked_up_on_the_path_only_when_allowed(tmp_path, monkeypatch):
    program = _good(tmp_path / "bin")
    monkeypatch.setenv("PATH", str(program.parent))
    assert libreoffice.check_binary("soffice", allow_bare=True) == Path(os.path.realpath(program))
    with pytest.raises(LibreOfficeError, match="absolute"):
        libreoffice.check_binary("soffice")
    monkeypatch.setenv("PATH", str(tmp_path / "nowhere"))
    with pytest.raises(LibreOfficeError, match="not found on the PATH"):
        libreoffice.check_binary("soffice", allow_bare=True)


@pytest.mark.skipif(os.name != "nt", reason="UNC paths")
@pytest.mark.parametrize("raw", ["\\\\files.example.test\\share\\soffice.exe"])
def test_a_network_share_is_refused(raw):
    with pytest.raises(LibreOfficeError, match="network share"):
        libreoffice.check_binary(raw)


def test_a_control_character_in_the_path_is_refused():
    with pytest.raises(LibreOfficeError, match="usable"):
        libreoffice.check_binary("/usr/bin/soffice\n--evil")


# ---------------------------------------------------------------------------
# The version
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("output", "version"),
    [
        ("LibreOffice 24.8.2.1 480(Build:1)\n", "24.8.2.1"),
        ("LibreOffice 7.6.4.1 60(Build:1)", "7.6.4.1"),
        ("warning: x\nLibreOffice 25.2.0 \n", "25.2.0"),
    ],
)
def test_the_version_is_read_from_the_answer(output, version):
    assert libreoffice.parse_version(output) == version


@pytest.mark.parametrize(
    "output", ["", "OpenOffice 4.1.15", "LibreOffice", "hello LibreOffice 7.6"]
)
def test_an_answer_that_is_not_libreoffice_is_refused(output):
    with pytest.raises(LibreOfficeError, match="did not answer like LibreOffice"):
        libreoffice.parse_version(output)


def test_versions_compare_as_numbers():
    assert libreoffice.version_tuple("24.8.2.1") > libreoffice.version_tuple("7.6.10")


@posix_only
def test_read_version_runs_the_program_with_a_private_profile_and_a_clean_environment(
    tmp_path, monkeypatch
):
    record = tmp_path / "record"
    program = _script(
        tmp_path / "program",
        f'echo "$@" > {record}\n'
        f'echo "py=${{PYTHONHOME}}${{PYTHONPATH}}" >> {record}\n'
        f"pwd >> {record}\n"
        f'echo "{ANSWER}"\n',
    )
    monkeypatch.setenv("PYTHONHOME", "/venv")
    monkeypatch.setenv("PYTHONPATH", "/venv/lib")
    assert libreoffice.read_version(program) == "24.8.2.1"
    args, python, cwd = record.read_text(encoding="utf-8").splitlines()
    assert "--version" in args.split()
    assert "--headless" in args.split()
    profile = [a for a in args.split() if a.startswith("-env:UserInstallation=file://")]
    assert len(profile) == 1
    assert str(tmp_path) not in profile[0]  # a throwaway folder
    assert python == "py="
    assert "polder-lo-check-" in cwd
    assert not Path(cwd).exists()  # removed again


@posix_only
def test_read_version_writes_the_hardening_settings_and_passes_only_allowed_variables(
    tmp_path, monkeypatch
):
    record = tmp_path / "record"
    program = _script(
        tmp_path / "program",
        'profile="${1#-env:UserInstallation=file://}"\n'
        f'cp "$profile/user/registrymodifications.xcu" {tmp_path / "xcu"}\n'
        f"env > {record}\n"
        f'echo "{ANSWER}"\n',
    )
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example.test:3128")
    monkeypatch.setenv("NO_PROXY", "localhost")
    monkeypatch.setenv("POLDER_ADMIN_TOKEN", "not-a-real-token")  # hygiene: allow
    assert libreoffice.read_version(program) == "24.8.2.1"
    names = {line.split("=", 1)[0] for line in record.read_text(encoding="utf-8").splitlines()}
    assert not [n for n in names if "PROXY" in n.upper() or "TOKEN" in n.upper()]
    assert "MacroSecurityLevel" in (tmp_path / "xcu").read_text(encoding="utf-8")


def test_the_profile_settings_turn_macros_links_and_recalculation_off(tmp_path):
    target = libreoffice.write_profile_settings(tmp_path / "profile")
    assert target == tmp_path / "profile" / "user" / "registrymodifications.xcu"
    xml = target.read_text(encoding="utf-8")
    ElementTree.fromstring(xml)  # well-formed
    settings = set(
        re.findall(
            r'oor:path="/org\.openoffice\.([^"]+)"><prop oor:name="(\w+)"[^>]*>'
            r"<value>(\w+)</value>",
            xml,
        )
    )
    assert {
        ("Office.Common/Security/Scripting", "MacroSecurityLevel", "3"),
        ("Office.Common/Security/Scripting", "DisableMacrosExecution", "true"),
        ("Office.Common/Security/Scripting", "BlockUntrustedRefererLinks", "true"),
        ("Office.Writer/Content/Update", "Link", "2"),
        ("Office.Calc/Content/Update", "Link", "2"),
        ("Office.Calc/Formula/Load", "OOXMLRecalcMode", "1"),
        ("Office.Calc/Formula/Load", "ODFRecalcMode", "1"),
    } <= settings


def test_the_profile_sends_every_proxied_request_to_a_closed_local_port(tmp_path):
    xml = libreoffice.write_profile_settings(tmp_path / "profile").read_text(encoding="utf-8")
    root = ElementTree.fromstring(xml)
    oor = "{http://openoffice.org/2001/registry}"
    inet = {
        prop.get(f"{oor}name"): (prop.findtext("value"), prop.get(f"{oor}op"))
        for item in root
        if item.get(f"{oor}path") == "/org.openoffice.Inet/Settings"
        for prop in item
    }
    assert inet == {
        "ooInetProxyType": ("1", "fuse"),  # manual
        "ooInetHTTPProxyName": ("127.0.0.1", "fuse"),
        "ooInetHTTPProxyPort": ("9", "fuse"),
        "ooInetHTTPSProxyName": ("127.0.0.1", "fuse"),
        "ooInetHTTPSProxyPort": ("9", "fuse"),
        "ooInetNoProxy": ("", "fuse"),  # empty: no host bypasses the proxy
    }


def test_the_conversion_environment_is_an_allowlist():
    base = {
        "PATH": "/usr/bin",
        "HOME": "/home/jan.example",
        "TMPDIR": "/tmp",  # hygiene: allow
        "LANG": "C.UTF-8",
        "LC_ALL": "C",
        "SystemRoot": "C:\\Windows",  # hygiene: allow
        "HTTP_PROXY": "http://proxy.example.test",
        "https_proxy": "http://proxy.example.test",
        "ALL_PROXY": "x",
        "NO_PROXY": "x",
        "PYTHONHOME": "/venv",
        "PYTHONPATH": "/venv/lib",
        "GITHUB_TOKEN": "not-a-real-token",  # hygiene: allow
    }
    assert libreoffice.conversion_env(base) == {
        k: base[k] for k in ("PATH", "HOME", "TMPDIR", "LANG", "LC_ALL", "SystemRoot")
    }


def _alive(pid: int) -> bool:
    """True while ``pid`` runs (a zombie that waits to be reaped counts as ended)."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    stat = Path(f"/proc/{pid}/stat")
    try:
        # The process can end between the kill above and here: /proc then answers ESRCH, which
        # Path.exists() raises as ProcessLookupError instead of returning False.
        if not stat.exists():
            return True
        state = stat.read_text(encoding="utf-8").rsplit(")", 1)[1].split()[0]
    except (OSError, IndexError):
        return False
    return state != "Z"


def _gone(pid: int, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _alive(pid):
            return True
        time.sleep(0.05)
    return False


def _wait_for(path: Path, timeout: float = 10.0) -> str:
    """The text of ``path`` once a process wrote it; fails the test after ``timeout``."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists() and (text := path.read_text(encoding="utf-8").strip()):
            return text
        time.sleep(0.02)
    raise AssertionError(f"{path.name} was not written within {timeout:g} s")


@posix_only
def test_end_process_tree_sends_sigterm_first_and_sigkill_after_the_grace(tmp_path):
    marker = tmp_path / "term"
    ready = tmp_path / "ready"
    # A group that notes SIGTERM and keeps running: only SIGKILL ends it.
    script = (
        f"trap 'echo term >> {marker}' TERM; echo ready > {ready}; while :; do sleep 0.05; done"
    )
    process = subprocess.Popen(["/bin/sh", "-c", script], **libreoffice.spawn_options())
    _wait_for(ready)  # the shell has set its trap
    started = time.monotonic()
    libreoffice.end_process_tree(process, grace_s=1.0)
    process.wait(10)
    assert marker.read_text(encoding="utf-8").strip() == "term"
    assert time.monotonic() - started >= 1.0
    assert process.returncode == -9


@posix_only
def test_end_process_tree_never_signals_the_callers_own_group(monkeypatch):
    """A process whose id names this process's group is killed alone (#396 review)."""
    signalled: list[tuple[int, int]] = []
    monkeypatch.setattr(libreoffice.os, "killpg", lambda pgid, sig: signalled.append((pgid, sig)))

    class Leader:
        pid = os.getpgrp()
        killed = False

        def kill(self) -> None:
            self.killed = True

    leader = Leader()
    libreoffice.end_process_tree(leader, grace_s=0.1)  # type: ignore[arg-type]
    assert signalled == []
    assert leader.killed


SYSTEM_TASKKILL = "fake-system-directory\\taskkill.exe"


class _Leader:
    pid = 4242

    def __init__(self) -> None:
        self.killed = False

    def kill(self) -> None:
        self.killed = True


def test_end_process_tree_runs_taskkill_by_absolute_path_on_windows(monkeypatch):
    """The Windows tool comes from the system directory, never from PATH (#453)."""
    ran: list[list[str]] = []
    monkeypatch.setattr(libreoffice.sys, "platform", "win32")
    monkeypatch.setattr(libreoffice, "system_taskkill", lambda: SYSTEM_TASKKILL)
    monkeypatch.setattr(
        libreoffice.subprocess,
        "run",
        lambda argv, **kwargs: ran.append(argv),  # type: ignore[arg-type]
    )
    leader = _Leader()

    libreoffice.end_process_tree(leader)  # type: ignore[arg-type]

    assert ran == [[SYSTEM_TASKKILL, "/PID", "4242", "/T", "/F"]]
    assert leader.killed


def test_end_process_tree_kills_alone_when_the_system_directory_is_unknown(monkeypatch):
    """No taskkill is run from PATH instead: the process itself is killed."""

    def unknown() -> str:
        raise OSError("no system directory")

    def must_not_run(*args: object, **kwargs: object) -> None:
        raise AssertionError("no program may be started without its absolute path")

    monkeypatch.setattr(libreoffice.sys, "platform", "win32")
    monkeypatch.setattr(libreoffice, "system_taskkill", unknown)
    monkeypatch.setattr(libreoffice.subprocess, "run", must_not_run)
    leader = _Leader()

    libreoffice.end_process_tree(leader)  # type: ignore[arg-type]

    assert leader.killed


@pytest.mark.skipif(sys.platform != "win32", reason="the system directory is Windows-only")
def test_the_system_taskkill_is_the_one_in_the_system_directory():
    found = Path(libreoffice.system_taskkill())

    assert found.is_absolute()
    assert found.name.lower() == "taskkill.exe"
    assert found.is_file()


@posix_only
def test_end_process_tree_stops_waiting_once_the_group_has_ended(tmp_path):
    process = subprocess.Popen(["sleep", "60"], **libreoffice.spawn_options())
    started = time.monotonic()
    libreoffice.end_process_tree(process, grace_s=30.0)
    assert time.monotonic() - started < 10.0
    assert process.wait(10) == -15


@posix_only
def test_end_live_trees_ends_running_conversions_and_nothing_else(tmp_path):
    import threading

    bystander = subprocess.Popen(["sleep", "60"], start_new_session=True)
    pid_file = tmp_path / "child.pid"
    results: list[object] = []
    worker = threading.Thread(
        target=lambda: results.append(
            libreoffice.run_tree(
                ["/bin/sh", "-c", f"sleep 60 & echo $! > {pid_file}; wait"],
                cwd=tmp_path,
                env={},
                timeout_s=60,
            )
        )
    )
    worker.start()
    try:
        for _ in range(100):
            if pid_file.exists() and pid_file.read_text(encoding="utf-8").strip():
                break
            time.sleep(0.05)
        child = int(pid_file.read_text(encoding="utf-8").strip())
        libreoffice.end_live_trees()
        worker.join(10)
        assert not worker.is_alive()
        assert results[0].returncode == -9  # type: ignore[attr-defined]
        assert _gone(child), "the program the conversion started was left running"
        assert bystander.poll() is None
        assert libreoffice._LIVE_TREES == {}
    finally:
        bystander.kill()
        bystander.wait()


@posix_only
def test_end_live_trees_ends_a_group_whose_leader_was_already_reaped(tmp_path):
    """A wrapper such as bwrap can end, and be reaped, while the program it started still runs."""
    pid_file = tmp_path / "child.pid"
    leader = subprocess.Popen(
        ["/bin/sh", "-c", f"sleep 60 & echo $! > {pid_file}"], **libreoffice.spawn_options()
    )
    child = int(_wait_for(pid_file))
    try:
        assert leader.wait(10) == 0  # reaped: returncode is set, the group still has a member
        assert _alive(child)
        libreoffice._LIVE_TREES[leader.pid] = leader
        libreoffice.end_live_trees()
        assert _gone(child), "the program left in the group was not ended"
    finally:
        libreoffice._LIVE_TREES.pop(leader.pid, None)
        with contextlib.suppress(ProcessLookupError):
            os.kill(child, signal.SIGKILL)


#: Runs a program through ``run_tree`` that reports its ids and whether it can open the terminal.
#: With an argument this process first gets that terminal as its controlling terminal.
_WHERE_IT_RUNS = """
import fcntl, os, sys, termios
from polder_sdk import libreoffice
if len(sys.argv) > 1:
    fcntl.ioctl(os.open(sys.argv[1], os.O_RDWR), termios.TIOCSCTTY, 0)
program = (
    "import os\\n"
    "try:\\n    os.open('/dev/tty', os.O_RDWR)\\n    terminal = 'terminal'\\n"
    "except OSError:\\n    terminal = 'none'\\n"
    "print(os.getpgrp() == os.getpid(), os.getsid(0) == os.getppid(), terminal)\\n"
)
done = libreoffice.run_tree([sys.executable, "-c", program], cwd=None, env={}, timeout_s=30)
print(done.stdout.decode().strip())
"""


@posix_only
@pytest.mark.parametrize("from_a_terminal", [False, True])
def test_a_conversion_leads_its_group_and_never_shares_a_terminal(from_a_terminal):
    """In the caller's session (ADR 0016), unless the caller has a terminal (#459).

    A program that shares the terminal could type a command into it and so leave its network block.
    """
    argv = [sys.executable, "-c", _WHERE_IT_RUNS]
    fds: tuple[int, ...] = ()
    if from_a_terminal:
        import pty

        fds = pty.openpty()
        argv.append(os.ttyname(fds[1]))
    try:
        done = subprocess.run(
            argv, start_new_session=True, capture_output=True, text=True, timeout=60, check=True
        )
    finally:
        for fd in fds:
            os.close(fd)
    leads_group, in_callers_session, terminal = done.stdout.split()
    assert leads_group == "True"
    assert in_callers_session == str(not from_a_terminal)
    assert terminal == "none"


@posix_only
def test_run_tree_captures_output_and_ends_the_whole_tree_on_a_timeout(tmp_path):
    result = libreoffice.run_tree(
        ["/bin/sh", "-c", "echo out; echo err >&2; exit 3"], cwd=tmp_path, env={}, timeout_s=10
    )
    assert (result.returncode, result.stdout, result.stderr) == (3, b"out\n", b"err\n")
    pid_file = tmp_path / "child.pid"
    with pytest.raises(subprocess.TimeoutExpired):
        libreoffice.run_tree(
            ["/bin/sh", "-c", f"sleep 60 & echo $! > {pid_file}; wait"],
            cwd=tmp_path,
            env={},
            timeout_s=0.5,
        )
    child = int(pid_file.read_text(encoding="utf-8").strip())
    for _ in range(50):
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    else:
        os.kill(child, 9)
        pytest.fail("the process the conversion started was left running")


@posix_only
def test_a_program_that_fails_or_answers_otherwise_is_refused(tmp_path):
    failing = _script(tmp_path / "a", f'echo "{ANSWER}"\nexit 3\n')
    with pytest.raises(LibreOfficeError, match="status 3"):
        libreoffice.read_version(failing)
    other = _script(tmp_path / "b", 'echo "something else"\n')
    with pytest.raises(LibreOfficeError, match="did not answer like LibreOffice"):
        libreoffice.read_version(other)


@posix_only
def test_a_program_that_does_not_answer_is_stopped_with_everything_it_started(tmp_path):
    pid_file = tmp_path / "child.pid"
    program = _script(tmp_path / "program", f"sleep 60 &\necho $! > {pid_file}\nwait\n")
    started = time.monotonic()
    with pytest.raises(LibreOfficeError, match=r"did not answer within 0\.5 s"):
        libreoffice.read_version(program, timeout_s=0.5)
    assert time.monotonic() - started < 10
    child = int(pid_file.read_text(encoding="utf-8").strip())
    for _ in range(50):
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    else:
        os.kill(child, 9)
        pytest.fail("the process the program started was left running")


@posix_only
def test_validate_checks_before_it_runs(tmp_path):
    marker = tmp_path / "ran"
    program = _script(tmp_path / "program", f'touch {marker}\necho "{ANSWER}"\n', "not-soffice")
    with pytest.raises(LibreOfficeError):
        libreoffice.validate(str(program))
    assert not marker.exists()
    good = _good(tmp_path / "ok")
    assert libreoffice.validate(str(good)) == libreoffice.Validated(
        os.path.realpath(good), "24.8.2.1"
    )


# ---------------------------------------------------------------------------
# No network (ADR 0022)
# ---------------------------------------------------------------------------


@posix_only
def test_read_version_starts_the_program_behind_the_network_block(tmp_path, monkeypatch):
    record = tmp_path / "record"
    marker = libreoffice.Confinement(
        True, "test", None, ("/bin/sh", "-c", 'echo "$@" > "$0"; exec "$@"', str(record))
    )
    monkeypatch.setattr(libreoffice, "confinement_status", lambda **_k: marker)
    program = _good(tmp_path / "program")
    assert libreoffice.read_version(program) == "24.8.2.1"
    seen = record.read_text(encoding="utf-8").split()
    assert seen[0] == str(program)  # the block ran the program, and nothing else first
    assert "--version" in seen


def test_without_a_network_block_nothing_is_started(tmp_path, monkeypatch):
    _unconfined(monkeypatch)

    def no_start(*_a, **_k):
        raise AssertionError("LibreOffice must not start without a network block")

    monkeypatch.setattr(libreoffice.subprocess, "Popen", no_start)
    with pytest.raises(LibreOfficeError, match="cannot block LibreOffice's network access"):
        libreoffice.read_version(Path(sys.executable))
    with pytest.raises(LibreOfficeError, match="bwrap is missing"):
        libreoffice.confine(["/opt/lo/program/soffice", "--version"])


@posix_only
def test_switching_on_is_refused_without_a_network_block(tmp_path, monkeypatch):
    _unconfined(monkeypatch)
    marker = tmp_path / "ran"
    program = _script(tmp_path / "program", f'touch {marker}\necho "{ANSWER}"\n')
    file = tmp_path / "libreoffice.json"
    with pytest.raises(LibreOfficeError, match="so it cannot be switched on"):
        libreoffice.enable(file, str(program))
    assert not marker.exists()
    assert not file.exists()


def test_windows_has_no_network_block():
    status = libreoffice.self_test("win32")
    assert (status.enforced, status.method) == (False, "none")
    assert "Windows" in (status.problem or "")
    with pytest.raises(LibreOfficeError, match="Windows"):
        libreoffice.wrapper("win32")


def test_the_reasons_have_codes_for_a_page_in_another_language(tmp_path):
    """Each refusal names its reason as a code, so the setup pages can translate it (#261)."""
    with pytest.raises(LibreOfficeError) as caught:
        libreoffice.check_binary(str(tmp_path / "soffice"))
    assert (caught.value.code, caught.value.params) == ("libreoffice_not_found", {})
    with pytest.raises(LibreOfficeError) as caught:
        libreoffice.check_binary(str(tmp_path / "word.exe"))
    assert caught.value.code == "libreoffice_wrong_name"
    assert caught.value.params == {
        "names": ", ".join(libreoffice.BINARY_NAMES),
        "name": "word.exe",
    }
    with pytest.raises(LibreOfficeError) as caught:
        libreoffice.parse_version("nothing")
    assert caught.value.code == "libreoffice_not_libreoffice"


def test_a_missing_block_names_its_problem_as_a_code(monkeypatch):
    assert libreoffice.self_test("win32").problem_code == "windows"
    assert libreoffice.self_test("win32").to_dict()["problem_code"] == "windows"
    monkeypatch.setattr(libreoffice, "_trusted_tool", lambda _candidates: None)
    assert libreoffice.self_test("linux").problem_code == "bwrap_missing"
    assert libreoffice.self_test("darwin").problem_code == "sandbox_exec_missing"
    assert libreoffice.self_test("sunos5").problem_code == "unsupported_system"
    for code in ("windows", "bwrap_missing", "sandbox_exec_missing", "unsupported_system"):
        assert code in libreoffice.CONFINEMENT_PROBLEM_CODES
    # An enforced block says nothing about a problem.
    assert "problem_code" not in libreoffice.Confinement(True, "bwrap").to_dict()


@posix_only
def test_a_refusal_without_a_block_carries_the_blocks_problem_code(tmp_path, monkeypatch):
    status = libreoffice.Confinement(
        False, "bwrap", "bwrap is missing", problem_code="bwrap_missing"
    )
    monkeypatch.setattr(libreoffice, "confinement_status", lambda **_k: status)
    program = _script(tmp_path / "program", f'echo "{ANSWER}"\n')
    with pytest.raises(LibreOfficeError) as caught:
        libreoffice.validate(str(program))
    assert caught.value.code == "libreoffice_unconfined"
    assert caught.value.params == {"problem_code": "bwrap_missing"}
    with pytest.raises(LibreOfficeError) as caught:
        libreoffice.confine(["soffice"])
    assert caught.value.code == "libreoffice_unconfined_not_started"


def test_linux_runs_bwrap_with_a_new_network_namespace_and_no_new_session(monkeypatch):
    monkeypatch.setattr(libreoffice, "_trusted_tool", lambda candidates: candidates[0])
    method, prefix = libreoffice.wrapper("linux")
    assert method == "bwrap"
    assert prefix[0] == "/usr/bin/bwrap"
    assert "--unshare-net" in prefix
    assert "--die-with-parent" in prefix
    assert "--new-session" not in prefix  # the process group must stay killable
    assert prefix[prefix.index("--tmpfs") + 1] == "/run"


def test_linux_without_bwrap_fails_closed(monkeypatch):
    monkeypatch.setattr(libreoffice, "_trusted_tool", lambda _candidates: None)
    status = libreoffice.self_test("linux")
    assert (status.enforced, status.method) == (False, "bwrap")
    assert "bwrap" in (status.problem or "")


def test_macos_denies_the_network_and_the_name_resolver(monkeypatch):
    monkeypatch.setattr(libreoffice, "_trusted_tool", lambda candidates: candidates[0])
    method, prefix = libreoffice.wrapper("darwin")
    assert (method, prefix[:2]) == ("sandbox-exec", ("/usr/bin/sandbox-exec", "-p"))
    profile = prefix[2]
    assert "(deny network*)" in profile
    assert '(path-literal "/private/var/run/mDNSResponder")' in profile
    assert '(global-name "com.apple.dnssd.service")' in profile
    # The last matching rule wins: the resolver is denied after unix sockets are allowed.
    assert profile.index("mDNSResponder") > profile.index("(allow network* (remote unix-socket))")


def test_macos_denies_starting_programs_outside_the_sandbox(monkeypatch):
    """``open``/LSOpen and Apple events would start a program that has network."""
    monkeypatch.setattr(libreoffice, "_trusted_tool", lambda candidates: candidates[0])
    profile = libreoffice.wrapper("darwin")[1][2]
    assert "(deny lsopen)" in profile
    assert "(deny appleevent-send)" in profile
    assert "launchservicesd" not in profile  # LibreOffice aborts without that lookup


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS sandbox rules")
@pytest.mark.parametrize(
    "rule",
    [
        "(deny lsopen)",
        "(deny appleevent-send)",
        '(deny mach-lookup (global-name "com.apple.dnssd.service"))',
        '(deny network* (remote unix-socket (path-literal "/private/var/run/mDNSResponder")))',
    ],
)
def test_the_self_test_notices_each_missing_macos_rule(monkeypatch, rule):
    status = libreoffice.self_test()
    if not status.enforced:
        pytest.skip(f"no network block on this machine: {status.problem}")
    monkeypatch.setattr(libreoffice, "MACOS_PROFILE", libreoffice.MACOS_PROFILE.replace(rule, ""))
    weakened = libreoffice.self_test()
    assert not weakened.enforced
    assert "still had network" in (weakened.problem or "")


def test_a_wrapper_that_does_not_run_the_check_is_not_enforced(monkeypatch):
    monkeypatch.setattr(
        libreoffice, "wrapper", lambda _platform=None: ("bwrap", (sys.executable, "-c", "exit(3)"))
    )
    status = libreoffice.self_test("linux")
    assert not status.enforced
    assert "status 3" in (status.problem or "")


def test_a_wrapper_that_leaves_the_network_open_is_not_enforced(monkeypatch):
    # No block at all: the probe reaches the listener.
    monkeypatch.setattr(libreoffice, "wrapper", lambda _platform=None: ("bwrap", ()))
    status = libreoffice.self_test("linux")
    assert not status.enforced
    assert "still had network" in (status.problem or "")


def test_the_self_test_runs_once_per_process(monkeypatch):
    calls: list[int] = []
    monkeypatch.setattr(libreoffice, "_STATUS", None)
    monkeypatch.setattr(libreoffice, "self_test", lambda: calls.append(1) or PASS_THROUGH)
    assert REAL_STATUS() is REAL_STATUS() is PASS_THROUGH
    assert len(calls) == 1
    REAL_STATUS(refresh=True)
    assert len(calls) == 2


def test_the_confinement_reported_to_setup_has_the_contract_fields():
    assert libreoffice.Confinement(True, "sandbox-exec").to_dict() == {
        "enforced": True,
        "method": "sandbox-exec",
    }
    assert libreoffice.Confinement(False, "none", "no block").to_dict() == {
        "enforced": False,
        "method": "none",
        "problem": "no block",
    }


def test_this_machine_blocks_the_network_of_a_confined_program(tmp_path):
    """The real block, with Python as the confined program; skips where there is none."""
    status = libreoffice.self_test()
    if not status.enforced:
        pytest.skip(f"no network block on this machine: {status.problem}")
    assert status.method in ("sandbox-exec", "bwrap")
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        probe = (
            "import socket, sys\n"
            "try:\n"
            f"    socket.create_connection(('127.0.0.1', {port}), timeout=5)\n"
            "except OSError as error:\n"
            "    print('refused', type(error).__name__)\n"
            "else:\n"
            "    print('connected')\n"
        )
        result = libreoffice.run_tree(
            [*status.prefix, sys.executable, "-I", "-c", probe],
            cwd=tmp_path,
            env=libreoffice.conversion_env(),
            timeout_s=30,
        )
        listener.setblocking(False)
        with pytest.raises(BlockingIOError):
            listener.accept()
    assert result.returncode == 0, result.stderr
    assert result.stdout.decode().startswith("refused")


@posix_only
def test_a_confined_program_that_hangs_is_stopped_with_everything_it_started(tmp_path):
    """The block execs in place (macOS) or stays in the group (bwrap): the tree kill still works."""
    status = libreoffice.self_test()
    if not status.enforced:
        pytest.skip(f"no network block on this machine: {status.problem}")
    pid_file = tmp_path / "child.pid"
    with pytest.raises(subprocess.TimeoutExpired):
        libreoffice.run_tree(
            [*status.prefix, "/bin/sh", "-c", f"sleep 60 & echo $! > {pid_file}; wait"],
            cwd=tmp_path,
            env=libreoffice.conversion_env(),
            timeout_s=2,
        )
    child = int(pid_file.read_text(encoding="utf-8").strip())
    for _ in range(50):
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    else:
        os.kill(child, 9)
        pytest.fail("the process the confined program started was left running")


# ---------------------------------------------------------------------------
# The stored choice
# ---------------------------------------------------------------------------


def test_the_choice_file_sits_next_to_the_agent_config(tmp_path):
    assert libreoffice.choice_file(tmp_path / "x" / "config.yaml") == (
        tmp_path / "x" / "libreoffice.json"
    )


def test_where_the_agent_config_is(tmp_path):
    root = tmp_path / "checkout"
    assert libreoffice.agent_config_path({}, root) == root / "agents/filesystem/config.yaml"
    data = tmp_path / "data"
    assert libreoffice.agent_config_path({"POLDER_DATA_DIR": str(data)}, root) == (
        data / "config/agents/filesystem/config.yaml"
    )
    named = tmp_path / "mine" / "c.yaml"
    env = {"POLDER_DATA_DIR": str(data), "POLDER_FILESYSTEM_CONFIG": str(named)}
    assert libreoffice.agent_config_path(env, root) == named


def test_a_failed_write_keeps_the_old_choice_and_leaves_no_temporary_file(tmp_path, monkeypatch):
    file = tmp_path / "libreoffice.json"
    libreoffice.write_choice(file, Choice(enabled=False))

    def broken(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(libreoffice.os, "fsync", broken)
    with pytest.raises(OSError, match="disk full"):
        libreoffice.write_choice(file, Choice(enabled=True, path="/x/soffice", version="1.2"))
    monkeypatch.undo()
    assert libreoffice.read_choice(file) == Choice(enabled=False)
    assert [p.name for p in tmp_path.iterdir()] == ["libreoffice.json"]


def test_a_choice_survives_a_round_trip_and_is_private(tmp_path):
    file = tmp_path / "new-folder" / "libreoffice.json"
    choice = Choice(enabled=True, path="/opt/lo/program/soffice", version="24.8.2.1")
    libreoffice.write_choice(file, choice)
    assert libreoffice.read_choice(file) == choice
    assert not list(file.parent.glob(".*tmp"))
    if os.name != "nt":
        assert file.stat().st_mode & 0o077 == 0
    libreoffice.write_choice(file, Choice(enabled=False))
    assert libreoffice.read_choice(file) == Choice(enabled=False)


def test_no_file_means_no_choice(tmp_path):
    assert libreoffice.read_choice(tmp_path / "libreoffice.json") is None


@pytest.mark.parametrize(
    "content",
    [
        "{not json",
        "[]",
        json.dumps({"schema_version": 2, "enabled": False}),
        json.dumps({"schema_version": 1, "enabled": "yes", "path": "/x"}),
        json.dumps({"schema_version": 1, "enabled": True, "path": ""}),
        json.dumps({"schema_version": 1, "enabled": True, "path": 3}),
        json.dumps({"schema_version": 1, "enabled": False, "path": "x" * 10_000}),
    ],
)
def test_a_damaged_choice_raises(tmp_path, content):
    file = tmp_path / "libreoffice.json"
    file.write_text(content, encoding="utf-8")
    with pytest.raises(LibreOfficeError, match="not a valid LibreOffice choice"):
        libreoffice.read_choice(file)


@posix_only
def test_enable_stores_the_validated_real_path_and_version(tmp_path):
    program = _good(tmp_path / "program")
    file = tmp_path / "cfg" / "libreoffice.json"
    choice = libreoffice.enable(file, str(program))
    assert choice == Choice(True, os.path.realpath(program), "24.8.2.1")
    assert libreoffice.read_choice(file) == choice


@posix_only
def test_enable_stores_nothing_for_a_path_that_is_refused(tmp_path):
    file = tmp_path / "libreoffice.json"
    libreoffice.write_choice(file, Choice(enabled=False))
    with pytest.raises(LibreOfficeError):
        libreoffice.enable(file, str(_good(tmp_path / "p", "not-soffice")))
    assert libreoffice.read_choice(file) == Choice(enabled=False)


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------


@posix_only
def test_the_command_line_enables_shows_and_disables(tmp_path, capsys):
    config = tmp_path / "cfg" / "config.yaml"
    program = _good(tmp_path / "program")
    args = ["--config", str(config), "--json"]
    assert libreoffice.main([*args, "enable", str(program)]) == 0
    assert json.loads(capsys.readouterr().out)["version"] == "24.8.2.1"
    assert libreoffice.main([*args, "status"]) == 0
    assert json.loads(capsys.readouterr().out)["enabled"] is True
    assert libreoffice.main([*args, "disable"]) == 0
    capsys.readouterr()
    assert libreoffice.read_choice(libreoffice.choice_file(config)) == Choice(enabled=False)


def test_the_command_line_reports_a_refused_path(tmp_path, capsys):
    config = tmp_path / "config.yaml"
    assert libreoffice.main(["--config", str(config), "enable", "soffice"]) == 1
    assert "absolute" in capsys.readouterr().err
    assert not libreoffice.choice_file(config).exists()


def test_a_damaged_choice_has_a_code_with_the_file(tmp_path):
    file = tmp_path / "libreoffice.json"
    file.write_text("{", encoding="utf-8")

    with pytest.raises(LibreOfficeError) as damaged:
        libreoffice.read_choice(file)

    assert damaged.value.code == "libreoffice_choice_damaged"
    assert damaged.value.params == {"path": str(file)}


def test_a_choice_that_cannot_be_read_has_a_code_with_the_file(tmp_path, monkeypatch):
    file = tmp_path / "libreoffice.json"
    file.write_text("{}", encoding="utf-8")

    def refuse(self, *args, **kwargs):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(Path, "open", refuse)

    with pytest.raises(LibreOfficeError) as unreadable:
        libreoffice.read_choice(file)

    assert unreadable.value.code == "libreoffice_choice_unreadable"
    assert unreadable.value.params == {"path": str(file)}
