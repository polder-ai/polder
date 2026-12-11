"""The macOS Polder.app opens the Polder.command of its folder, or says why it cannot.

uv run pytest packages/launcher/tests/test_bundle_app.py -q

The app's script runs for real, in every POSIX shell found on the machine, with fake `open` and
`osascript` commands. The shipped script names the ones in /usr/bin; the copy a test runs names
the fakes instead. Nothing here needs macOS.
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell")

APP = Path(__file__).resolve().parents[3] / "deploy" / "bundle" / "Polder.app"
SCRIPT = APP / "Contents" / "MacOS" / "Polder"
SHELLS = [
    pytest.param(path, id=name)
    for name in ("sh", "dash", "bash")
    if (path := shutil.which(name)) is not None
]


def _fake(path: Path, log: Path, status: int = 0) -> None:
    path.write_text(
        f"#!/bin/sh\nprintf '%s\\n' \"$@\" >> {shlex.quote(str(log))}\nexit {status}\n",
        encoding="utf-8",
    )
    path.chmod(0o755)


def _run(
    tmp_path: Path, shell: str, folder: Path, *, launcher: bool = True, open_status: int = 0
) -> tuple[subprocess.CompletedProcess[str], list[str], str]:
    """Run a copy of the app in ``folder``; returns the result and what each fake was given."""
    opened, alerted = tmp_path / "open.log", tmp_path / "osascript.log"
    source = SCRIPT.read_text(encoding="utf-8")
    for name, log, status in (("open", opened, open_status), ("osascript", alerted, 0)):
        fake = tmp_path / f"fake-{name}"
        _fake(fake, log, status)
        line = f"\n{name}=/usr/bin/{name}\n"
        assert line in source
        source = source.replace(line, f"\n{name}={shlex.quote(str(fake))}\n")
    script = folder / "Polder.app" / "Contents" / "MacOS" / "Polder"
    script.parent.mkdir(parents=True)
    script.write_text(source, encoding="utf-8")
    if launcher:
        (folder / "Polder.command").write_text("#!/bin/sh\n", encoding="utf-8")
    result = subprocess.run(
        [shell, str(script)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    return (
        result,
        opened.read_text(encoding="utf-8").splitlines() if opened.exists() else [],
        alerted.read_text(encoding="utf-8") if alerted.exists() else "",
    )


@pytest.mark.parametrize("shell", SHELLS)
def test_it_opens_the_launcher_of_its_folder_in_terminal(tmp_path: Path, shell: str) -> None:
    folder = tmp_path.resolve() / 'My "Apps" $HOME' / "polder"

    result, opened, alert = _run(tmp_path, shell, folder)

    assert result.returncode == 0, result.stderr
    assert opened == ["-a", "Terminal", str(folder / "Polder.command")]
    assert not alert


@pytest.mark.parametrize("shell", SHELLS)
def test_an_app_moved_out_of_its_folder_says_so(tmp_path: Path, shell: str) -> None:
    result, opened, alert = _run(tmp_path, shell, tmp_path / "Applications", launcher=False)

    assert result.returncode == 1
    assert not opened
    assert "move the whole Polder folder" in alert


@pytest.mark.parametrize("shell", SHELLS)
def test_a_translocated_app_says_so_and_opens_nothing(tmp_path: Path, shell: str) -> None:
    folder = tmp_path / "AppTranslocation" / "0000" / "d"

    result, opened, alert = _run(tmp_path, shell, folder)

    assert result.returncode == 1
    assert not opened
    assert "temporary copy" in alert
    assert "quarantine mark" in alert


@pytest.mark.parametrize("shell", SHELLS)
def test_a_failed_open_is_reported(tmp_path: Path, shell: str) -> None:
    result, _opened, alert = _run(tmp_path, shell, tmp_path / "polder", open_status=1)

    assert result.returncode == 1
    assert "Double-click Polder.command" in alert


@pytest.mark.parametrize("shell", SHELLS)
def test_an_app_that_cannot_find_its_own_folder_says_so(tmp_path: Path, shell: str) -> None:
    _run(tmp_path, shell, tmp_path / "polder")  # lays out the script copy with the fakes
    # The same script, run by a name whose folder does not exist.
    script = tmp_path / "polder" / "Polder.app" / "Contents" / "MacOS" / "Polder"
    missing = tmp_path / "gone" / "Polder.app" / "Contents" / "MacOS" / "Polder"
    result = subprocess.run(
        [shell, "-c", script.read_text(encoding="utf-8"), str(missing)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    alerted = (tmp_path / "osascript.log").read_text(encoding="utf-8")

    assert result.returncode == 1
    assert "own folder" in result.stderr
    assert "own folder" in alerted


def test_the_app_script_is_executable() -> None:
    assert os.access(SCRIPT, os.X_OK)
