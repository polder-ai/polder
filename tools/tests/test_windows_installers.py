"""The Windows scripts do not locate themselves in a ``param()`` default.

Windows PowerShell 5.1 can leave ``$PSScriptRoot`` empty while it evaluates the defaults of a
script's ``param()`` block, so ``powershell -File deploy\\windows\\install-as-task.ps1`` died in
``Join-Path`` before it did anything. The scripts resolve such paths after the block instead.
Windows PowerShell 5.1 also reads a script without a byte order mark as ANSI, so such a script
holds ASCII only.

``install-as-task.ps1`` also checks, before it creates the API key, that the task account can read
what the task needs, and gives it access to llama-server.

Offline: reads the files in the repository. On Windows, PowerShell also parses them, and runs the
access check of that script on temporary files; no script is started.

    uv run pytest tools/tests/test_windows_installers.py -q
"""

from __future__ import annotations

import codecs
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from polder_sdk import runfile

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
WINDOWS_DIR = REPO_ROOT / "deploy" / "windows"
SCRIPTS = sorted(WINDOWS_DIR.glob("*.ps1"))
TASK_SCRIPT = WINDOWS_DIR / "install-as-task.ps1"

# Automatic variables that describe the running script.
SELF_LOCATION = ("$PSScriptRoot", "$MyInvocation")


def _param_block(script: str) -> str:
    """The script-level ``param(...)`` block: it opens and closes at the start of a line."""
    block = re.search(r"^param\s*\((.*?)^\)", script, re.M | re.S | re.I)
    assert block, "no script-level param(...) block"
    return block.group(1)


def test_there_are_windows_scripts_to_check():
    assert SCRIPTS


@pytest.mark.parametrize("path", SCRIPTS, ids=lambda p: p.name)
def test_param_defaults_do_not_use_the_script_location(path: Path):
    block = _param_block(path.read_text(encoding="utf-8")).lower()

    for variable in SELF_LOCATION:
        assert variable.lower() not in block, f"{path.name} uses {variable} inside param()"


@pytest.mark.parametrize("path", SCRIPTS, ids=lambda p: p.name)
def test_a_script_is_pure_ascii_or_has_a_byte_order_mark(path: Path):
    content = path.read_bytes()

    assert content.isascii() or content.startswith(codecs.BOM_UTF8)


def test_the_task_script_checks_access_before_the_key_and_grants_it_before_the_tasks():
    script = TASK_SCRIPT.read_text(encoding="utf-8")

    check = script.index("Test-AccountCanRead -Path $file")
    key = script.index("& $Python @keyArgs")
    grant = script.index('/grant "*${taskSid}:(OI)(CI)RX"')
    assert check < key < grant < script.index("Register-InferenceTier -Name")


def _icacls(path: Path, *args: str) -> None:
    program = Path(os.environ["SYSTEMROOT"]) / "System32" / "icacls.exe"
    done = subprocess.run(
        [str(program), str(path), *args],
        capture_output=True,
        text=True,
        errors="replace",
        timeout=60,
        check=False,
    )

    assert done.returncode == 0, done.stdout + done.stderr


@pytest.mark.skipif(sys.platform != "win32", reason="needs Windows access lists")
def test_the_access_check_of_the_task_script_reads_the_access_list(tmp_path: Path):
    script = TASK_SCRIPT.read_text(encoding="utf-8")
    function = re.search(r"^function Test-AccountCanRead \{.*?^\}", script, re.M | re.S)
    assert function, "no Test-AccountCanRead in install-as-task.ps1"
    me = runfile.current_user_sid()
    other = "S-1-5-21-1-2-3-1001"
    users = "S-1-5-32-545"

    shared = tmp_path / "shared"
    shared.mkdir()
    _icacls(shared, "/inheritance:r", "/grant:r", f"*{me}:(OI)(CI)F", f"*{users}:(OI)(CI)R")
    inherited, denied = shared / "inherited.py", shared / "denied.py"
    private = tmp_path / "private.py"
    for file in (inherited, denied, private):
        file.write_text("", encoding="utf-8")
    _icacls(denied, "/deny", f"*{users}:(RD)")
    _icacls(private, "/inheritance:r", "/grant:r", f"*{me}:F")
    cases = [
        (inherited, other, "", True),
        (inherited, other, "-Execute", False),
        (denied, other, "", False),
        (private, other, "", False),
        (private, me, "", True),
    ]

    lines = ["$ErrorActionPreference = 'Stop'", function.group(0)]
    for file, sid, switch, _ in cases:
        quoted = str(file).replace("'", "''")
        lines.append(f"Test-AccountCanRead -Path '{quoted}' -Sid '{sid}' {switch}")
    check = tmp_path / "check.ps1"
    check.write_text("\n".join(lines), encoding="utf-8-sig")
    powershell = shutil.which("powershell")
    assert powershell
    done = subprocess.run(
        [powershell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", check],
        # Windows PowerShell cannot load Get-Acl with the module path of PowerShell 7.
        env={k: v for k, v in os.environ.items() if k.upper() != "PSMODULEPATH"},
        capture_output=True,
        text=True,
        errors="replace",
        timeout=120,
        check=False,
    )

    assert done.stdout.split() == [str(case[-1]) for case in cases], done.stderr


@pytest.mark.skipif(sys.platform != "win32", reason="needs Windows PowerShell")
@pytest.mark.parametrize("path", SCRIPTS, ids=lambda p: p.name)
def test_windows_powershell_parses_the_script(path: Path):
    powershell = shutil.which("powershell")
    assert powershell
    quoted = str(path).replace("'", "''")
    command = (
        "$errors = $null; [void][System.Management.Automation.Language.Parser]::ParseFile("
        f"'{quoted}', [ref]$null, [ref]$errors); $errors | ForEach-Object {{ $_.ToString() }}; "
        "exit $errors.Count"
    )
    done = subprocess.run(
        [powershell, "-NoProfile", "-NonInteractive", "-Command", command],
        capture_output=True,
        text=True,
        errors="replace",
        timeout=120,
        check=False,
    )

    assert done.returncode == 0, done.stdout + done.stderr
