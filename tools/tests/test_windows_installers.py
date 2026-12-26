"""The Windows scripts do not locate themselves in a ``param()`` default.

Windows PowerShell 5.1 can leave ``$PSScriptRoot`` empty while it evaluates the defaults of a
script's ``param()`` block, so ``powershell -File deploy\\windows\\install-as-task.ps1`` died in
``Join-Path`` before it did anything. The scripts resolve such paths after the block instead.
Windows PowerShell 5.1 also reads a script without a byte order mark as ANSI, so such a script
holds ASCII only.

Offline: reads the files in the repository. On Windows, PowerShell also parses them; no script
is started.

    uv run pytest tools/tests/test_windows_installers.py -q
"""

from __future__ import annotations

import codecs
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
WINDOWS_DIR = REPO_ROOT / "deploy" / "windows"
SCRIPTS = sorted(WINDOWS_DIR.glob("*.ps1"))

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
