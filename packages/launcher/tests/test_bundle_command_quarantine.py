"""The bundle's Polder.command explains a macOS quarantine kill and never removes the mark.

uv run pytest packages/launcher/tests/test_bundle_command_quarantine.py -q

The script runs for real, in every POSIX shell found on the machine, against a fake bundled
Python and fake `uname` and `xattr` commands. The shipped script names /usr/bin/xattr; the copy a
test runs names the fake instead. Nothing here needs macOS or Gatekeeper.

The window waits for Return only after a failed implied start (a double-click); a command typed
in a terminal returns at once (#214).
"""

from __future__ import annotations

import contextlib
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
WINDOWS_SCRIPT = SCRIPT.with_name("Polder.cmd")
SHELLS = [
    pytest.param(path, id=name)
    for name in ("sh", "dash", "bash")
    if (path := shutil.which(name)) is not None
]
HINT = "macOS stopped the Python that comes with Polder"
BEFORE = "Polder did not start: "
OWN_FOLDER = "Polder is not in a folder of its own"
RENAME = "The path of its folder contains control characters: move Polder to a folder whose path"
PROMPT = "Press Return to close this window."
COMMAND = "  /usr/bin/xattr -drs com.apple.quarantine "
SIGNAL = "Polder stopped unexpectedly (signal {})."
XATTR_LINE = b"xattr=/usr/bin/xattr"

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
        }

    def run(
        self, shell: str, *args: str, script: str | None = None, env: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [shell, script or str(self.script), *args],
            input="\n",
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env or self.env(),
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
    fake_xattr: bool = True,
    bundle_json: str | None = None,
) -> Bundle:
    home = (tmp_path / "home").resolve()
    home.mkdir(exist_ok=True)
    if parent is not None:
        root = parent
    else:
        root = home if in_home else home / "Downloads-extract" / folder
    root.mkdir(parents=True, exist_ok=True)
    fakebin = tmp_path / "fakebin"
    log = tmp_path / "xattr.log"
    script = root / "Polder.command"
    source = SCRIPT.read_bytes()
    if fake_xattr:
        # The copy reads the mark with the fake; the shipped script only ever with /usr/bin/xattr.
        fake = b"xattr=" + shlex.quote(str(fakebin / "xattr")).encode()
        source = source.replace(b"\n" + XATTR_LINE + b"\n", b"\n" + fake + b"\n")
        assert XATTR_LINE not in source, "the copy still names /usr/bin/xattr"
    script.write_bytes(source)
    script.chmod(0o755)
    _executable(root / "runtime" / "python" / "bin" / "python3", python_body)

    # bundle_json: None, no bundle.json (the check before the start does not apply); "marked"
    # or "clean", whether the fake finds the mark on it.
    if bundle_json is not None:
        (root / "bundle.json").write_text("{}\n", encoding="utf-8")
    json_status = 0 if bundle_json == "marked" else 1
    _executable(fakebin / "uname", f"echo {uname}\n")
    probe_status = 0 if marked else 1
    _executable(
        fakebin / "xattr",
        f"printf '%s\\0' \"$@\" >> {shlex.quote(str(log))}\n"
        f"printf '\\0' >> {shlex.quote(str(log))}\n"
        f'case "$3" in */bundle.json) exit {json_status} ;; esac\n'
        f'if [ "$1" = -p ]; then exit {probe_status}; fi\n'
        "exit 0\n",
    )
    return Bundle(root=root.resolve(), script=script, home=home, fakebin=fakebin, log=log)


def _only_reads_the_mark(bundle: Bundle) -> None:
    for call in bundle.xattr_calls():
        assert call == ["-p", "com.apple.quarantine", str(bundle.python)], call


def _command_lines(stdout: str) -> list[str]:
    return [line for line in stdout.splitlines() if "xattr -d" in line]


def _no_control_characters(text: str) -> bool:
    return all(ch == "\n" or not (ord(ch) < 32 or ord(ch) == 127) for ch in text)


@pytest.mark.parametrize("shell", SHELLS)
def test_a_killed_python_with_the_mark_gets_the_hint_and_keeps_status_137(tmp_path, shell):
    bundle = make_bundle(tmp_path, KILLED)

    result = bundle.run(shell)

    assert result.returncode == 137
    assert HINT in result.stdout
    assert _command_lines(result.stdout) == [f"{COMMAND}'{bundle.root}'"]
    assert "stopped unexpectedly" not in result.stdout
    assert PROMPT in result.stdout
    assert bundle.xattr_calls(), "the script reads the mark"
    _only_reads_the_mark(bundle)


HOSTILE_FOLDER = 'it\'s a "test" $(touch injected) `touch injected` \\z  $HOME * [x]'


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
        assert bundle.xattr_calls() == [["-drs", "com.apple.quarantine", str(bundle.root)]]


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("extra", ["notes.txt", ".notes"])
def test_a_hostile_folder_name_still_finds_the_other_files(tmp_path, shell, extra):
    # Spaces, quotes, `*` and `[x]` in the folder name are no pattern when the script lists it.
    # With the name unquoted, its lone `*` would still list this folder, but no hidden file.
    bundle = make_bundle(tmp_path, KILLED, folder=HOSTILE_FOLDER)
    (bundle.root / extra).write_text("not Polder's\n", encoding="utf-8")

    result = bundle.run(shell)

    assert result.returncode == 137
    assert OWN_FOLDER in result.stdout
    assert "xattr" not in result.stdout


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


# Unicode characters a terminal may act on (C1 controls, line and paragraph separators) or that
# make a name read differently (bidi controls). The folder name is UTF-8.
UNICODE_CONTROLS = [
    "\u0081",
    "\u0085",
    "\u009b",
    "\u2028",
    "\u2029",
    "\u202a",
    "\u202e",
    "\u2066",
    "\u2069",
    "\u061c",
    "\u200e",
    "\u200f",
]


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("char", UNICODE_CONTROLS, ids=lambda c: f"U+{ord(c):04X}")
def test_a_unicode_control_in_the_folder_name_gets_a_sentence_and_no_command(tmp_path, shell, char):
    bundle = make_bundle(tmp_path, KILLED, folder=f"a{char}b")

    result = bundle.run(shell)

    assert result.returncode == 137
    assert HINT in result.stdout
    assert RENAME in result.stdout
    assert "xattr" not in result.stdout
    assert char not in result.stdout
    _only_reads_the_mark(bundle)


#: Every code point has_control blocks beyond C0 and DEL, and the code points next to each
#: blocked range, which must pass.
BLOCKED = sorted(
    {*range(0x80, 0xA0), *range(0x2028, 0x202F), *range(0x2066, 0x206A), 0x61C, 0x200E, 0x200F}
)
NEIGHBORS = [0x7E, 0xA0, 0x61B, 0x61D, 0x2010, 0x2027, 0x202F, 0x2065, 0x206A]
#: Invisible format characters bash's [[:cntrl:]] matches in a UTF-8 locale only (also U+206A of
#: the neighbors). They pass in the C locale; in UTF-8 either outcome is fine.
FORMAT_CHARS = [
    0xAD,
    0x180E,
    *range(0x200B, 0x200E),
    0x2060,
    *range(0x206A, 0x2070),
    0xFEFF,
    0xE0001,
]


def _has_locale(name: str) -> bool:
    """Whether ``locale -a`` lists ``name`` (glibc spells en_US.UTF-8 as en_US.utf8)."""

    def key(text: str) -> str:
        return text.lower().replace("-", "")

    if shutil.which("locale") is None:
        return False
    found = subprocess.run(["locale", "-a"], capture_output=True, text=True, check=False)
    return key(name) in {key(line.strip()) for line in found.stdout.splitlines()}


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("locale", ["C", "en_US.UTF-8"])
def test_has_control_blocks_exactly_the_listed_code_points(shell, locale):
    # One run of the script's own has_control for every code point, at every offset of od's
    # 16-byte lines: "/abc/" is 5 bytes, so 0-15 bytes of padding cover each line split.
    if locale != "C" and not _has_locale(locale):
        pytest.skip(f"no {locale} locale on this machine")
    text = SCRIPT.read_text(encoding="utf-8")
    start = text.index("has_control() {\n")
    function = text[start : text.index("\n}\n", start) + 3]
    loop = 'for n in "$@"; do if has_control "$n"; then printf Y; else printf N; fi; done'
    if locale == "C":
        must_pass = [*NEIGHBORS, *FORMAT_CHARS]
    else:
        must_pass = [c for c in NEIGHBORS if c not in FORMAT_CHARS]
    expected = {**{c: "Y" for c in BLOCKED}, **{c: "N" for c in must_pass}}
    cases = [(c, k) for c in expected for k in range(16)]
    names = [f"/abc/{'x' * k}{chr(c)}y" for c, k in cases]

    result = subprocess.run(
        [shell, "-c", function + loop, "has_control", *names],
        env={"PATH": "/usr/bin:/bin", "LC_ALL": locale},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert len(result.stdout) == len(cases), result.stdout
    wrong = [
        f"U+{c:04X} after {k} x: {got}"
        for (c, k), got in zip(cases, result.stdout, strict=True)
        if got != expected[c]
    ]
    assert not wrong, wrong


# Non-ASCII names that are no control: accents, CJK, a typographic apostrophe (U+2019), a
# no-break space (U+00A0) and a narrow one (U+202F), whose UTF-8 bytes sit next to those of the
# controls above.
ORDINARY_FOLDERS = ["Café", "Jan de Vries", "日本", "Zoë\u2019s files", "a\u00a0b", "a\u202fb"]


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("folder", ORDINARY_FOLDERS)
def test_an_ordinary_non_ascii_folder_name_gets_the_command(tmp_path, shell, folder):
    bundle = make_bundle(tmp_path, KILLED, folder=folder)

    result = bundle.run(shell)

    assert result.returncode == 137
    assert RENAME not in result.stdout
    assert _command_lines(result.stdout) == [f"{COMMAND}'{bundle.root}'"]
    _only_reads_the_mark(bundle)


@pytest.mark.parametrize("shell", SHELLS)
def test_a_control_across_an_od_line_break_is_still_found(tmp_path, shell):
    # od prints 16 bytes per line. The padding puts the first byte of U+202E last on a line and
    # the other two on the next one.
    parent = (tmp_path / "home").resolve() / "Downloads-extract"
    padding = "x" * (16 + (15 - len(f"{parent}/".encode())) % 16)
    bundle = make_bundle(tmp_path, KILLED, folder=f"{padding}\u202eyy")
    assert str(bundle.root).encode().index("\u202e".encode()) % 16 == 15

    result = bundle.run(shell)

    assert result.returncode == 137
    assert RENAME in result.stdout
    assert "xattr" not in result.stdout


@pytest.mark.parametrize("shell", SHELLS)
def test_a_failing_od_counts_as_a_control_character(tmp_path, shell):
    bundle = make_bundle(tmp_path, KILLED)
    _executable(bundle.fakebin / "od", "exit 1\n")

    result = bundle.run(shell)

    assert result.returncode == 137
    assert HINT in result.stdout
    assert RENAME in result.stdout
    assert "xattr" not in result.stdout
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
@pytest.mark.parametrize(
    "entry", ["._apps-folder", ".DS_Store-folder", "._runtime-link", "._Polder.command-filelink"]
)
def test_a_finder_or_appledouble_name_that_is_no_file_counts_as_another_file(
    tmp_path, shell, entry
):
    # `._<name>` and .DS_Store are files. A folder or a link by that name is not macOS's: the
    # command would reach what is in it, or where it points.
    bundle = make_bundle(tmp_path, KILLED)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "private.txt").write_text("not Polder's\n", encoding="utf-8")
    name, kind = entry.rsplit("-", 1)
    if kind == "link":
        (bundle.root / name).symlink_to(outside, target_is_directory=True)
    elif kind == "filelink":
        (bundle.root / name).symlink_to(outside / "private.txt")
    else:
        (bundle.root / name).mkdir()
        (bundle.root / name / "private.txt").write_text("not Polder's\n", encoding="utf-8")

    result = bundle.run(shell)

    assert result.returncode == 137
    assert OWN_FOLDER in result.stdout
    assert "xattr" not in result.stdout
    _only_reads_the_mark(bundle)


@pytest.mark.parametrize("shell", SHELLS)
def test_a_launcher_killed_for_another_reason_gets_no_hint(tmp_path, shell):
    bundle = make_bundle(tmp_path, KILLED_LAUNCHER_ONLY)

    result = bundle.run(shell)

    assert result.returncode == 137
    assert HINT not in result.stdout
    assert "xattr" not in result.stdout
    assert SIGNAL.format(9) in result.stdout
    assert result.stdout.index(SIGNAL.format(9)) < result.stdout.index(PROMPT)
    _only_reads_the_mark(bundle)


@pytest.mark.parametrize("shell", SHELLS)
def test_a_crash_says_which_signal_stopped_polder(tmp_path, shell):
    bundle = make_bundle(tmp_path, "ulimit -c 0 2>/dev/null\nkill -SEGV $$\n")

    result = bundle.run(shell)

    assert result.returncode == 139
    assert SIGNAL.format(11) in result.stdout
    assert result.stdout.index(SIGNAL.format(11)) < result.stdout.index(PROMPT)
    assert HINT not in result.stdout
    assert result.stderr == ""
    assert bundle.xattr_calls() == []


@pytest.mark.parametrize("shell", SHELLS)
def test_status_130_is_ctrl_c_and_gets_no_signal_sentence(tmp_path, shell):
    bundle = make_bundle(tmp_path, "exit 130\n")

    result = bundle.run(shell)

    assert result.returncode == 130
    assert "stopped unexpectedly" not in result.stdout
    assert PROMPT in result.stdout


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
    # A Python package named xattr installs a command with another command line; the shipped
    # script reads the mark with /usr/bin/xattr (absent outside macOS, so no hint there). Only
    # the launcher dies, so the outcome is the same whether this file carries a real mark or not.
    bundle = make_bundle(tmp_path, KILLED_LAUNCHER_ONLY, fake_xattr=False)
    assert shutil.which("xattr", path=bundle.env()["PATH"]) == str(bundle.fakebin / "xattr")

    result = bundle.run(shell)

    assert result.returncode == 137
    assert HINT not in result.stdout
    assert bundle.xattr_calls() == []


@pytest.mark.parametrize("shell", SHELLS)
def test_a_relative_start_ignores_cdpath(tmp_path, shell):
    # `sh polder-bundle/Polder.command` with CDPATH set: `cd polder-bundle` must not go to a
    # folder of the same name elsewhere and run the Python found there.
    bundle = make_bundle(tmp_path, "exit 0\n")
    decoy = tmp_path / "decoy"
    _executable(
        decoy / bundle.root.name / "runtime" / "python" / "bin" / "python3",
        "echo 'the decoy ran'\nexit 42\n",
    )
    env = {**bundle.env(), "CDPATH": str(decoy)}

    result = bundle.run(shell, "status", script=f"{bundle.root.name}/Polder.command", env=env)

    assert result.returncode == 0, result.stdout
    assert "the decoy ran" not in result.stdout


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
    assert b"stopped unexpectedly" not in stdout


@pytest.mark.parametrize("shell", SHELLS)
def test_a_missing_python_is_named_as_text(tmp_path, shell):
    # bash as macOS /bin/sh and dash turn "\\033" into ESC in an echo argument.
    bundle = make_bundle(tmp_path, "exit 0\n", folder="back\\033[31mslash")
    bundle.python.unlink()

    result = bundle.run(shell)

    assert result.returncode == 1
    assert f"Polder is incomplete: {bundle.python} is missing." in result.stdout
    assert "\x1b" not in result.stdout
    assert PROMPT in result.stdout  # a double-click: the window waits (#214)


@pytest.mark.parametrize("shell", SHELLS)
def test_a_missing_python_in_a_folder_with_a_control_character_is_not_named(tmp_path, shell):
    bundle = make_bundle(tmp_path, "exit 0\n", folder="esc\x1b]0;PWNED\x07name")
    bundle.python.unlink()

    result = bundle.run(shell)

    assert result.returncode == 1
    assert "Polder is incomplete: its Python is missing. Install Polder again." in result.stdout
    assert _no_control_characters(result.stdout)


@pytest.mark.parametrize("shell", SHELLS)
def test_a_missing_python_in_a_folder_with_a_bidi_control_is_not_named(tmp_path, shell):
    bundle = make_bundle(tmp_path, "exit 0\n", folder="a\u202eb")
    bundle.python.unlink()

    result = bundle.run(shell)

    assert result.returncode == 1
    assert "Polder is incomplete: its Python is missing. Install Polder again." in result.stdout
    assert "\u202e" not in result.stdout


def test_the_script_never_removes_the_mark_itself():
    text = SCRIPT.read_text(encoding="utf-8")
    code = [ln for ln in text.splitlines() if not ln.lstrip().startswith("#")]
    # make_bundle swaps this one line for the fake; nothing else may choose the command.
    assert text.splitlines().count(XATTR_LINE.decode()) == 1
    assert [ln for ln in code if re.match(r"\s*xattr=", ln)] == [XATTR_LINE.decode()]

    for line in code:
        if re.search(r"xattr\"?\s+-[a-z]*[cdw]", line):
            # Only the text printed for the user, never a command the script runs.
            assert line.lstrip().startswith(f'"{COMMAND}'), line
    assert '"$xattr" -p com.apple.quarantine "$python"' in text
    assert '"$xattr" -p com.apple.quarantine "$POLDER_ROOT/bundle.json"' in text
    assert '"$python" -I -S -c pass' in text, "the probe skips site and .pth files"
    assert os.access(SCRIPT, os.X_OK)


# -- the check before the start (#128) -------------------------------------------------------
# On macOS 27, "Open Anyway" lets the Python run, and macOS then refuses each native library: no
# kill, so the check above never fires. A start therefore looks at the mark first.


def _ran(tmp_path: Path) -> str:
    """A fake Python that leaves a file behind when it runs, and exits 0."""
    return f"touch {shlex.quote(str(tmp_path / 'ran'))}\nexit 0\n"


def _only_reads_bundle_json(bundle: Bundle) -> None:
    for call in bundle.xattr_calls():
        assert call == ["-p", "com.apple.quarantine", str(bundle.root / "bundle.json")], call


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize(
    ("args", "waits"),
    [
        ((), True),
        (("start",), False),
        (("start", "--no-browser"), False),
        (("--no-browser",), True),
    ],
)
def test_a_marked_folder_is_explained_before_the_python_runs(tmp_path, shell, args, waits):
    # The window waits only after an implied start (#214); an explicit start returns at once.
    bundle = make_bundle(tmp_path, _ran(tmp_path), bundle_json="marked")

    result = bundle.run(shell, *args)

    assert result.returncode == 1
    assert not (tmp_path / "ran").exists(), "the Python must not run: macOS would block it"
    assert BEFORE in result.stdout
    assert '"Open Anyway" does not get past that.' in result.stdout
    assert HINT not in result.stdout
    assert _command_lines(result.stdout) == [f"{COMMAND}'{bundle.root}'"]
    assert (PROMPT in result.stdout) is waits
    assert result.stderr == ""
    assert bundle.xattr_calls(), "the script reads the mark"
    _only_reads_bundle_json(bundle)


@pytest.mark.parametrize("shell", SHELLS)
def test_a_clean_folder_starts(tmp_path, shell):
    bundle = make_bundle(tmp_path, _ran(tmp_path), bundle_json="clean")

    result = bundle.run(shell)

    assert result.returncode == 0
    assert (tmp_path / "ran").exists()
    assert BEFORE not in result.stdout
    assert PROMPT not in result.stdout
    assert bundle.xattr_calls() == [
        ["-p", "com.apple.quarantine", str(bundle.root / "bundle.json")]
    ]


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize(
    "command", ["status", "index", "logs", "doctor", "diagnostics", "backup", "tray"]
)
def test_other_commands_are_explained_before_the_python_runs_too(tmp_path, shell, command):
    # Each loads native modules of the Python, which macOS would refuse one dialog at a time.
    bundle = make_bundle(tmp_path, _ran(tmp_path), bundle_json="marked")

    result = bundle.run(shell, command)

    assert result.returncode == 1
    assert not (tmp_path / "ran").exists()
    assert BEFORE in result.stdout
    assert PROMPT not in result.stdout
    assert _command_lines(result.stdout) == [f"{COMMAND}'{bundle.root}'"]
    _only_reads_bundle_json(bundle)


def _args_of(tmp_path: Path) -> str:
    """A fake Python that writes the arguments it got, one per line, and exits 0."""
    return f"printf '%s\\n' \"$@\" > {shlex.quote(str(tmp_path / 'args'))}\nexit 0\n"


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (("tray",), ["tray"]),
        (("tray", "--autostart", "on"), ["tray", "--autostart", "on"]),
        (("diagnostics",), ["diagnostics"]),
        (("diagnostics", "--markdown"), ["diagnostics", "--markdown"]),
        (("start", "--no-tray"), ["start", "--no-tray"]),
        (("--no-tray",), ["start", "--no-tray"]),
        ((), ["start"]),
    ],
)
def test_tray_and_diagnostics_reach_the_launcher_as_commands_of_their_own(
    tmp_path, shell, args, expected
):
    # Not `start tray`: that would start Polder and then fail on an unknown argument (#236); the
    # same holds for `diagnostics` (#283).
    bundle = make_bundle(tmp_path, _args_of(tmp_path), bundle_json="clean")

    result = bundle.run(shell, *args)

    assert result.returncode == 0, result.stdout + result.stderr
    passed = (tmp_path / "args").read_text(encoding="utf-8").splitlines()
    assert passed == ["-I", "-m", "polder_launcher.cli", *expected]
    assert PROMPT not in result.stdout


def test_both_entries_pass_the_same_commands_through():
    # Polder.cmd cannot run here; a command missing from its list would run as `start <command>`.
    # `shortcut` makes a Start menu entry and exists on Windows only.
    sh = re.search(r"^  ([a-z |]+)\) ;;$", SCRIPT.read_text(encoding="utf-8"), re.MULTILINE)
    cmd = re.search(r"^for %%c in \(([a-z ]+)\) do", WINDOWS_SCRIPT.read_text("utf-8"), re.M)
    assert sh is not None
    assert cmd is not None
    assert set(cmd.group(1).split()) - {"shortcut"} == set(sh.group(1).split(" | "))


@pytest.mark.parametrize("shell", SHELLS)
def test_stop_runs_without_the_check(tmp_path, shell):
    bundle = make_bundle(tmp_path, _ran(tmp_path), bundle_json="marked")

    result = bundle.run(shell, "stop")

    assert result.returncode == 0
    assert (tmp_path / "ran").exists()
    assert BEFORE not in result.stdout
    assert bundle.xattr_calls() == []


@pytest.mark.parametrize("shell", SHELLS)
def test_a_linked_bundle_json_is_not_looked_at(tmp_path, shell):
    # The mark of a link's target says nothing about this folder; the check after a kill stays.
    bundle = make_bundle(tmp_path, _ran(tmp_path), bundle_json="marked")
    target = tmp_path / "elsewhere.json"
    (bundle.root / "bundle.json").replace(target)
    (bundle.root / "bundle.json").symlink_to(target)

    result = bundle.run(shell)

    assert result.returncode == 0
    assert (tmp_path / "ran").exists()
    assert bundle.xattr_calls() == []


@pytest.mark.parametrize("shell", SHELLS)
def test_outside_macos_a_start_does_not_check(tmp_path, shell):
    bundle = make_bundle(tmp_path, _ran(tmp_path), uname="Linux", bundle_json="marked")

    result = bundle.run(shell)

    assert result.returncode == 0
    assert (tmp_path / "ran").exists()
    assert bundle.xattr_calls() == []


@pytest.mark.parametrize("shell", SHELLS)
def test_a_marked_shared_folder_gets_no_command_before_the_start(tmp_path, shell):
    bundle = make_bundle(tmp_path, _ran(tmp_path), in_home=True, bundle_json="marked")

    result = bundle.run(shell)

    assert result.returncode == 1
    assert not (tmp_path / "ran").exists()
    assert BEFORE in result.stdout
    assert OWN_FOLDER in result.stdout
    assert "xattr" not in result.stdout


@pytest.mark.parametrize("shell", SHELLS)
def test_a_marked_folder_with_other_files_gets_no_command_before_the_start(tmp_path, shell):
    bundle = make_bundle(tmp_path, _ran(tmp_path), bundle_json="marked")
    (bundle.root / "notes.txt").write_text("not Polder's\n", encoding="utf-8")

    result = bundle.run(shell)

    assert result.returncode == 1
    assert OWN_FOLDER in result.stdout
    assert "xattr" not in result.stdout


@pytest.mark.parametrize("shell", SHELLS)
def test_a_marked_folder_with_a_control_character_gets_no_command_before_the_start(tmp_path, shell):
    bundle = make_bundle(
        tmp_path, _ran(tmp_path), folder="esc\x1b]0;PWNED\x07name", bundle_json="marked"
    )

    result = bundle.run(shell)

    assert result.returncode == 1
    assert BEFORE in result.stdout
    assert RENAME in result.stdout
    assert "xattr" not in result.stdout
    assert _no_control_characters(result.stdout)
    assert result.stderr == ""


# -- when the window waits (#214) ------------------------------------------------------------
# `./Polder.command status` exits non-zero when Polder is stopped, and a script that runs it must
# not wait for Return. stdin=DEVNULL would prove nothing: read hits end of file at once. These
# tests keep stdin open with no data, so a read blocks, and fail when the script waits.

NO_WAIT_SECONDS = 10
WAIT_SECONDS = 2


def _start(bundle: Bundle, shell: str, *args: str) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        [shell, str(bundle.script), *args],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=bundle.env(),
        cwd=bundle.root.parent,
        start_new_session=True,
    )


def _kill_group(process: subprocess.Popen[bytes]) -> None:
    # The group may be gone already (or, on macOS, be only a zombie leader): that is fine.
    if process.poll() is None:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, signal.SIGKILL)
    process.communicate()


def _run_without_input(bundle: Bundle, shell: str, *args: str) -> subprocess.CompletedProcess[str]:
    """Run the script with stdin open and empty; fail when it waits for a line."""
    process = _start(bundle, shell, *args)
    try:
        try:
            process.wait(timeout=NO_WAIT_SECONDS)
        except subprocess.TimeoutExpired:
            # The finally below kills the group.
            pytest.fail(f"the script waited on stdin for {NO_WAIT_SECONDS} s (args: {args})")
        stdout, stderr = process.communicate()  # closes stdin, then reads what was printed
    finally:
        _kill_group(process)
    return subprocess.CompletedProcess(
        process.args,
        process.returncode,
        stdout.decode("utf-8", "replace"),
        stderr.decode("utf-8", "replace"),
    )


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize(
    "command",
    [
        "status",
        "stop",
        "index",
        "logs",
        "doctor",
        "diagnostics",
        "start",
        "tray",
    ],
)
def test_a_command_from_a_terminal_returns_without_waiting(tmp_path, shell, command):
    bundle = make_bundle(tmp_path, "exit 3\n")

    result = _run_without_input(bundle, shell, command)

    assert result.returncode == 3
    assert PROMPT not in result.stdout


@pytest.mark.parametrize("shell", SHELLS)
def test_status_returns_without_waiting_when_the_python_is_missing(tmp_path, shell):
    bundle = make_bundle(tmp_path, "exit 0\n")
    bundle.python.unlink()

    result = _run_without_input(bundle, shell, "status")

    assert result.returncode == 1
    assert "Polder is incomplete" in result.stdout
    assert PROMPT not in result.stdout


@pytest.mark.parametrize("shell", SHELLS)
def test_status_in_a_marked_folder_returns_without_waiting(tmp_path, shell):
    bundle = make_bundle(tmp_path, _ran(tmp_path), bundle_json="marked")

    result = _run_without_input(bundle, shell, "status")

    assert result.returncode == 1
    assert BEFORE in result.stdout
    assert PROMPT not in result.stdout


@pytest.mark.parametrize("shell", SHELLS)
def test_status_killed_by_a_signal_says_so_without_waiting(tmp_path, shell):
    bundle = make_bundle(tmp_path, KILLED_LAUNCHER_ONLY)

    result = _run_without_input(bundle, shell, "status")

    assert result.returncode == 137
    assert SIGNAL.format(9) in result.stdout
    assert PROMPT not in result.stdout


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("args", [(), ("--no-browser",)])
def test_a_failed_implied_start_waits_for_return(tmp_path, shell, args):
    # Also proves the method of the tests above: a script that reads from an open stdin with no
    # data is still running after WAIT_SECONDS.
    bundle = make_bundle(tmp_path, "exit 1\n")
    process = _start(bundle, shell, *args)
    try:
        with pytest.raises(subprocess.TimeoutExpired):
            process.wait(timeout=WAIT_SECONDS)
        stdout, _stderr = process.communicate(input=b"\n", timeout=20)
    finally:
        _kill_group(process)

    assert process.returncode == 1
    assert PROMPT in stdout.decode("utf-8", "replace")
