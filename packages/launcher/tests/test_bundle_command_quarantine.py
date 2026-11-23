"""The bundle's Polder.command explains a macOS quarantine kill and never removes the mark.

uv run pytest packages/launcher/tests/test_bundle_command_quarantine.py -q

The script runs for real, in every POSIX shell found on the machine, against a fake bundled
Python and fake `uname` and `xattr` commands (the script's test-only POLDER_TEST_ONLY_XATTR).
Nothing here needs macOS or Gatekeeper.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell")

SCRIPT = Path(__file__).resolve().parents[3] / "deploy" / "bundle" / "Polder.command"
SHELLS = [
    pytest.param(path, id=name)
    for name in ("sh", "dash", "bash")
    if (path := shutil.which(name)) is not None
]
HINT = "macOS stopped the Python that comes with Polder"
OWN_FOLDER = "Polder is not in a folder of its own"
RENAME = "Its folder name contains control characters: rename the folder"
PROMPT = "Press Return to close this window."
COMMAND = "  /usr/bin/xattr -dr com.apple.quarantine "

KILLED = "kill -KILL $$\n"
# Only the launcher (`-I -m ...`) dies; the probe (`-I -c pass`) runs fine.
KILLED_LAUNCHER_ONLY = 'case "$2" in -m) kill -KILL $$ ;; esac\nexit 0\n'


@dataclass
class Bundle:
    root: Path
    script: Path
    home: Path
    fakebin: Path
    log: Path

    @property
    def python(self) -> Path:
        return self.root / "runtime" / "python" / "bin" / "python3"

    def env(self) -> dict[str, str]:
        return {
            "PATH": f"{self.fakebin}:/usr/bin:/bin",
            "HOME": str(self.home),
            "POLDER_TEST_ONLY_XATTR": str(self.fakebin / "xattr"),
        }

    def run(self, shell: str, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [shell, str(self.script), *args],
            input="\n",
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=self.env(),
            cwd=self.root.parent,
            timeout=60,
            check=False,
        )

    def xattr_calls(self) -> list[list[str]]:
        if not self.log.exists():
            return []
        data = self.log.read_bytes().decode("utf-8", "replace")
        return [record.split("\0") for record in data.split("\0\0") if record]


def _executable(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + text, encoding="utf-8")
    path.chmod(0o755)


def make_bundle(
    tmp_path: Path,
    python_body: str,
    *,
    folder: str = "polder-bundle",
    uname: str = "Darwin",
    marked: bool = True,
    in_home: bool = False,
    parent: Path | None = None,
) -> Bundle:
    home = (tmp_path / "home").resolve()
    home.mkdir(exist_ok=True)
    if parent is not None:
        root = parent
    else:
        root = home if in_home else home / "Downloads-extract" / folder
    root.mkdir(parents=True, exist_ok=True)
    script = root / "Polder.command"
    shutil.copyfile(SCRIPT, script)
    script.chmod(0o755)
    _executable(root / "runtime" / "python" / "bin" / "python3", python_body)

    fakebin = tmp_path / "fakebin"
    log = tmp_path / "xattr.log"
    _executable(fakebin / "uname", f"echo {uname}\n")
    probe_status = 0 if marked else 1
    _executable(
        fakebin / "xattr",
        f"printf '%s\\0' \"$@\" >> {shlex.quote(str(log))}\n"
        f"printf '\\0' >> {shlex.quote(str(log))}\n"
        f'if [ "$1" = -p ]; then exit {probe_status}; fi\n'
        "exit 0\n",
    )
    return Bundle(root=root.resolve(), script=script, home=home, fakebin=fakebin, log=log)


def _only_reads_the_mark(bundle: Bundle) -> None:
    for call in bundle.xattr_calls():
        assert call == ["-p", "com.apple.quarantine", str(bundle.python)], call


def _command_lines(stdout: str) -> list[str]:
    return [line for line in stdout.splitlines() if "xattr -dr" in line]


def _no_control_characters(text: str) -> bool:
    return all(ch == "\n" or not (ord(ch) < 32 or ord(ch) == 127) for ch in text)


@pytest.mark.parametrize("shell", SHELLS)
def test_a_killed_python_with_the_mark_gets_the_hint_and_keeps_status_137(tmp_path, shell):
    bundle = make_bundle(tmp_path, KILLED)

    result = bundle.run(shell)

    assert result.returncode == 137
    assert HINT in result.stdout
    assert _command_lines(result.stdout) == [f"{COMMAND}'{bundle.root}'"]
    assert PROMPT in result.stdout
    assert bundle.xattr_calls(), "the script reads the mark"
    _only_reads_the_mark(bundle)


HOSTILE_FOLDER = 'it\'s a "test" $(touch injected) `touch injected` \\z  $HOME'


@pytest.mark.parametrize("shell", SHELLS)
def test_the_printed_command_names_exactly_this_folder(tmp_path, shell):
    bundle = make_bundle(tmp_path, KILLED, folder=HOSTILE_FOLDER)

    result = bundle.run(shell)

    assert result.returncode == 137
    lines = _command_lines(result.stdout)
    assert len(lines) == 1, result.stdout
    assert lines[0].startswith(COMMAND), "the system xattr, whatever PATH holds"
    # Run what the user would paste, in this shell and in zsh (Terminal's default), with the
    # fake standing in for /usr/bin/xattr.
    fake = shlex.quote(str(bundle.fakebin / "xattr"))
    pasted = fake + lines[0].strip().removeprefix("/usr/bin/xattr")
    marker = bundle.root.parent / "injected"
    for runner in [shell, *filter(None, [shutil.which("zsh")])]:
        bundle.log.unlink(missing_ok=True)
        run = subprocess.run(
            [runner, "-c", pasted],
            env=bundle.env(),
            cwd=bundle.root.parent,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        assert run.returncode == 0, run.stderr
        assert not marker.exists(), runner
        assert bundle.xattr_calls() == [["-dr", "com.apple.quarantine", str(bundle.root)]]


def test_the_hostile_folder_name_creates_the_marker_when_quoted_naively(tmp_path):
    marker = tmp_path / "injected"

    subprocess.run(["/bin/sh", "-c", f': "{HOSTILE_FOLDER}"'], cwd=tmp_path, check=False)

    assert marker.exists(), "the injection payloads must be able to create the marker"


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("folder", ["esc\x1b]0;PWNED\x07name", "line\nbreak"])
def test_a_control_character_in_the_path_gets_a_sentence_and_no_command(tmp_path, shell, folder):
    bundle = make_bundle(tmp_path, KILLED, folder=folder)

    result = bundle.run(shell)

    assert result.returncode == 137
    assert HINT in result.stdout
    assert RENAME in result.stdout
    assert "xattr" not in result.stdout
    assert "<" not in result.stdout
    assert _no_control_characters(result.stdout)
    _only_reads_the_mark(bundle)


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("python_body", [KILLED, KILLED_LAUNCHER_ONLY], ids=["probe", "no-probe"])
def test_a_kill_reports_nothing_on_stderr_however_the_folder_is_named(tmp_path, shell, python_body):
    # bash (macOS /bin/sh) reports "<script path>: line N: PID Killed: 9" for a killed job,
    # with the path raw; dash says "Killed: 9". Neither may reach the terminal.
    bundle = make_bundle(tmp_path, python_body, folder="esc\x1b]0;PWNED\x07name")

    result = bundle.run(shell)

    assert result.returncode == 137
    assert "\x1b" not in result.stderr
    assert result.stderr == ""


@pytest.mark.parametrize("shell", SHELLS)
def test_a_bundle_in_the_home_folder_is_told_to_use_a_folder_of_its_own(tmp_path, shell):
    bundle = make_bundle(tmp_path, KILLED, in_home=True)

    result = bundle.run(shell)

    assert result.returncode == 137
    assert OWN_FOLDER in result.stdout
    assert "xattr" not in result.stdout
    _only_reads_the_mark(bundle)


@pytest.mark.parametrize("shell", SHELLS)
def test_a_bundle_in_downloads_is_told_to_use_a_folder_of_its_own(tmp_path, shell):
    (tmp_path / "home" / "Downloads").mkdir(parents=True)
    bundle = make_bundle(tmp_path, KILLED)
    target = bundle.home / "Downloads"
    for item in bundle.root.iterdir():
        shutil.move(str(item), target / item.name)
    bundle.script = target / "Polder.command"

    result = bundle.run(shell)

    assert result.returncode == 137
    assert OWN_FOLDER in result.stdout
    assert "xattr" not in result.stdout


@pytest.mark.parametrize("shell", SHELLS)
def test_a_desktop_that_is_a_link_still_counts_as_the_desktop(tmp_path, shell):
    # iCloud Drive or OneDrive: ~/Desktop links to a folder elsewhere, and the ZIP was
    # extracted straight into it, so the script runs from the link's target.
    synced = (tmp_path / "cloud" / "Desktop").resolve()
    synced.mkdir(parents=True)
    bundle = make_bundle(tmp_path, KILLED, parent=synced)
    (bundle.home / "Desktop").symlink_to(synced, target_is_directory=True)

    result = bundle.run(shell)

    assert result.returncode == 137
    assert OWN_FOLDER in result.stdout
    assert "xattr" not in result.stdout
    _only_reads_the_mark(bundle)


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("extra", ["notes.txt", ".hidden", "..twodots", "link"])
def test_a_folder_with_other_files_is_told_to_use_a_folder_of_its_own(tmp_path, shell, extra):
    # The ZIP has no folder of its own: extracted into a project folder or onto a USB disk, the
    # command would remove the mark from files that are not Polder's.
    bundle = make_bundle(tmp_path, KILLED)
    if extra == "link":
        (bundle.root / extra).symlink_to(tmp_path / "missing")
    else:
        (bundle.root / extra).write_text("not Polder's\n", encoding="utf-8")

    result = bundle.run(shell)

    assert result.returncode == 137
    assert OWN_FOLDER in result.stdout
    assert "xattr" not in result.stdout
    _only_reads_the_mark(bundle)


@pytest.mark.parametrize("shell", SHELLS)
def test_finder_and_appledouble_files_do_not_count_as_other_files(tmp_path, shell):
    bundle = make_bundle(tmp_path, KILLED)
    for name in ("bundle.json", "LICENSE", "THIRD-PARTY-LICENSES.md", "polder.example.yaml"):
        (bundle.root / name).write_text("{}\n", encoding="utf-8")
    for name in ("apps", "tools", "profiles", "examples", "agents"):
        (bundle.root / name).mkdir()
    # Finder's folder settings, and what macOS writes for extended attributes on FAT or exFAT.
    for name in (".DS_Store", "._Polder.command", "._runtime"):
        (bundle.root / name).write_bytes(b"\0")

    result = bundle.run(shell)

    assert result.returncode == 137
    assert _command_lines(result.stdout) == [f"{COMMAND}'{bundle.root}'"]


@pytest.mark.parametrize("shell", SHELLS)
def test_a_launcher_killed_for_another_reason_gets_no_hint(tmp_path, shell):
    bundle = make_bundle(tmp_path, KILLED_LAUNCHER_ONLY)

    result = bundle.run(shell)

    assert result.returncode == 137
    assert HINT not in result.stdout
    assert "xattr" not in result.stdout
    _only_reads_the_mark(bundle)


@pytest.mark.parametrize("shell", SHELLS)
def test_no_quarantine_mark_means_no_hint(tmp_path, shell):
    bundle = make_bundle(tmp_path, KILLED, marked=False)

    result = bundle.run(shell)

    assert result.returncode == 137
    assert HINT not in result.stdout
    _only_reads_the_mark(bundle)


@pytest.mark.parametrize("shell", SHELLS)
def test_outside_macos_the_script_never_calls_xattr(tmp_path, shell):
    bundle = make_bundle(tmp_path, KILLED, uname="Linux")

    result = bundle.run(shell)

    assert result.returncode == 137
    assert HINT not in result.stdout
    assert bundle.xattr_calls() == []


@pytest.mark.parametrize("shell", SHELLS)
def test_an_xattr_on_path_is_never_used(tmp_path, shell):
    # A Python package named xattr installs a command with another command line; the script
    # reads the mark with /usr/bin/xattr (absent outside macOS) and only tests replace it.
    bundle = make_bundle(tmp_path, KILLED)
    env = bundle.env()
    del env["POLDER_TEST_ONLY_XATTR"]

    result = subprocess.run(
        [shell, str(bundle.script)],
        input="\n",
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        cwd=bundle.root.parent,
        timeout=60,
        check=False,
    )

    assert result.returncode == 137
    assert bundle.xattr_calls() == []


@pytest.mark.parametrize("shell", SHELLS)
def test_success_closes_without_a_prompt(tmp_path, shell):
    bundle = make_bundle(tmp_path, "exit 0\n")

    result = bundle.run(shell, "status")

    assert result.returncode == 0
    assert PROMPT not in result.stdout
    assert bundle.xattr_calls() == []


@pytest.mark.parametrize("shell", SHELLS)
def test_an_ordinary_failure_keeps_the_prompt_and_gets_no_hint(tmp_path, shell):
    bundle = make_bundle(tmp_path, "exit 1\n")

    result = bundle.run(shell)

    assert result.returncode == 1
    assert PROMPT in result.stdout
    assert HINT not in result.stdout
    assert bundle.xattr_calls() == []


@pytest.mark.parametrize("shell", SHELLS)
def test_the_launcher_keeps_its_own_stderr_and_no_extra_descriptor(tmp_path, shell):
    body = (
        "echo 'the launcher says no' >&2\n"
        "if (: >&3) 2>/dev/null; then echo 'descriptor 3 leaked' >&2; fi\n"
        "exit 1\n"
    )
    bundle = make_bundle(tmp_path, body)

    result = bundle.run(shell)

    assert result.returncode == 1
    assert result.stderr == "the launcher says no\n"


@pytest.mark.parametrize("shell", SHELLS)
def test_ctrl_c_still_stops_the_script(tmp_path, shell):
    # Ctrl-C signals the whole foreground process group: the script, its subshells, Python.
    ready = tmp_path / "ready"
    bundle = make_bundle(tmp_path, f"echo started > {shlex.quote(str(ready))}\nexec sleep 30\n")
    process = subprocess.Popen(
        [shell, str(bundle.script)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=bundle.env(),
        cwd=bundle.root.parent,
        start_new_session=True,
    )
    try:
        deadline = time.monotonic() + 30
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert ready.exists(), "the fake Python never started"
        time.sleep(0.2)  # into `sleep` itself
        os.killpg(process.pid, signal.SIGINT)
        stdout, _stderr = process.communicate(timeout=20)
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
            process.communicate()

    assert process.returncode == -signal.SIGINT
    assert PROMPT.encode() not in stdout


@pytest.mark.parametrize("shell", SHELLS)
def test_a_missing_python_is_named_as_text(tmp_path, shell):
    # bash as macOS /bin/sh and dash turn "\\033" into ESC in an echo argument.
    bundle = make_bundle(tmp_path, "exit 0\n", folder="back\\033[31mslash")
    bundle.python.unlink()

    result = bundle.run(shell)

    assert result.returncode == 1
    assert f"Polder is incomplete: {bundle.python} is missing." in result.stdout
    assert "\x1b" not in result.stdout


@pytest.mark.parametrize("shell", SHELLS)
def test_a_missing_python_in_a_folder_with_a_control_character_is_not_named(tmp_path, shell):
    bundle = make_bundle(tmp_path, "exit 0\n", folder="esc\x1b]0;PWNED\x07name")
    bundle.python.unlink()

    result = bundle.run(shell)

    assert result.returncode == 1
    assert "Polder is incomplete: its Python is missing. Install Polder again." in result.stdout
    assert _no_control_characters(result.stdout)


def test_the_script_never_removes_the_mark_itself():
    text = SCRIPT.read_text(encoding="utf-8")
    code = [ln for ln in text.splitlines() if not ln.lstrip().startswith("#")]

    for line in code:
        if re.search(r"xattr\"?\s+-[a-z]*[cdw]", line):
            # Only the text printed for the user, never a command the script runs.
            assert line.lstrip().startswith(f'"{COMMAND}'), line
    assert '"$xattr" -p com.apple.quarantine "$python"' in text
    assert '"$python" -I -S -c pass' in text, "the probe skips site and .pth files"
    assert os.access(SCRIPT, os.X_OK)
