"""A per-user Start menu shortcut for a Windows bundle, so Windows search finds Polder (#234).

``polder shortcut`` writes ``Polder.lnk`` into the user's own Start menu folder
(``%APPDATA%\\Microsoft\\Windows\\Start Menu\\Programs``): no administrator rights, nothing
machine-wide. ``polder shortcut --remove`` deletes exactly that file. The shortcut starts the
bundle's ``Polder.cmd`` in the bundle folder, so it does what a double-click does.

The shortcut shows the logo an administrator uploaded (ADR 0012), when there is one: an ``.ico``
made from it in ``<data>/launcher/`` (:mod:`polder_launcher.logo`). Else it shows the bundle's
``polder.ico``. The icon is chosen when the command runs, so after a new upload (or a reset to
the default logo) running ``Polder.cmd shortcut`` again picks up the change.

An update is unpacked into a new folder. When ``polder start`` runs from it and the user's
``Polder.lnk`` still starts ``Polder.cmd`` of another Polder install folder, :func:`follow` points
it at this one (#283). A shortcut is never made there: only ``polder shortcut`` and the setup
wizard make one, on the user's request.

Windows has no file API for ``.lnk`` files, so the shortcut is written and read with the Windows
Script Host COM object through the PowerShell that ships with Windows; no new dependency. The
paths reach PowerShell as environment variables, never inside the script text, so a folder name
with quotes cannot change the script.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from polder_launcher import logo
from polder_launcher.layout import (
    BUNDLE_COMMAND_WINDOWS,
    BUNDLE_ENTRY_WINDOWS,
    Installation,
    LauncherError,
    is_local_drive,
    may_take_over,
)
from polder_launcher.runall import Runner

SHORTCUT_NAME = "Polder.lnk"
#: The icon a bundle ships at its root; without it the shortcut shows the icon of ``Polder.cmd``.
ICON_NAME = "polder.ico"
DESCRIPTION = "Start Polder"
POWERSHELL_TIMEOUT_S = 30.0
_PROGRAMS = ("Microsoft", "Windows", "Start Menu", "Programs")

_WRITE = (
    "$ErrorActionPreference = 'Stop'; "
    "$s = (New-Object -ComObject WScript.Shell).CreateShortcut($env:POLDER_LNK); "
    "$s.TargetPath = $env:POLDER_LNK_TARGET; "
    "$s.WorkingDirectory = $env:POLDER_LNK_DIR; "
    "if ($env:POLDER_LNK_ICON) { $s.IconLocation = $env:POLDER_LNK_ICON + ',0' }; "
    "$s.Description = $env:POLDER_LNK_DESCRIPTION; "
    "$s.Save()"
)
_READ = (
    "$ErrorActionPreference = 'Stop'; "
    "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
    "(New-Object -ComObject WScript.Shell).CreateShortcut($env:POLDER_LNK).TargetPath"
)


@dataclass(frozen=True)
class Shortcut:
    """What the Start menu shortcut of one bundle points at."""

    path: Path
    target: Path
    working_dir: Path
    icon: Path | None


def start_menu_dir(env: Mapping[str, str]) -> Path | None:
    """The user's own Start menu ``Programs`` folder, or None without ``APPDATA``."""
    appdata = env.get("APPDATA", "")
    return Path(appdata).joinpath(*_PROGRAMS) if appdata else None


def shortcut_path(env: Mapping[str, str]) -> Path | None:
    folder = start_menu_dir(env)
    return None if folder is None else folder / SHORTCUT_NAME


def _data_dir(installation: Installation) -> Path | None:
    try:
        return installation.data_dir
    except ValueError:  # a relative POLDER_DATA_DIR: no uploaded logo can be found
        return None


def planned(installation: Installation) -> Shortcut:
    """The shortcut this bundle wants: ``Polder.cmd`` in the bundle folder, with its icon.

    The icon is the uploaded logo's (written to ``<data>/launcher/`` if needed), else the
    bundle's ``polder.ico``, else none.
    """
    path = shortcut_path(installation.env)
    if path is None:
        raise LauncherError("APPDATA is not set, so the Start menu folder is unknown.")
    root = installation.root
    data_dir = _data_dir(installation)
    icon = None if data_dir is None else logo.logo_icon(data_dir)
    if icon is None:
        default = root / ICON_NAME
        icon = default if default.is_file() else None
    return Shortcut(
        path=path,
        target=root / BUNDLE_COMMAND_WINDOWS,
        working_dir=root,
        icon=icon,
    )


def _powershell(env: Mapping[str, str]) -> str:
    """Windows PowerShell from the system folder, so a ``powershell.exe`` on PATH is not used."""
    system_root = env.get("SystemRoot") or env.get("SYSTEMROOT")
    if not system_root:
        raise LauncherError("SystemRoot is not set, so Windows PowerShell cannot be found.")
    return str(Path(system_root, "System32", "WindowsPowerShell", "v1.0", "powershell.exe"))


def _powershell_env(env: Mapping[str, str], extra: Mapping[str, str]) -> dict[str, str]:
    """The environment for Windows PowerShell 5.1: without ``PSModulePath``.

    PowerShell 7 sets ``PSModulePath`` to its own module folders; Windows PowerShell started from
    it then loads the wrong modules and fails. Without the variable it uses its own defaults.
    """
    kept = {key: value for key, value in env.items() if key.upper() != "PSMODULEPATH"}
    return {**kept, **extra}


def _run_script(
    script: str, extra: Mapping[str, str], env: Mapping[str, str], run: Runner
) -> subprocess.CompletedProcess[str]:
    command = [_powershell(env), "-NoProfile", "-NonInteractive", "-Command", script]
    try:
        result: subprocess.CompletedProcess[str] = run(
            command,
            env=_powershell_env(env, extra),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=POWERSHELL_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise LauncherError(f"PowerShell could not run: {exc}") from exc
    return result


def _require_windows_bundle(installation: Installation, platform: str) -> None:
    if platform != "win32":
        raise LauncherError("a Start menu shortcut exists only on Windows.")
    if not installation.bundle.is_bundle:
        raise LauncherError("a Start menu shortcut is made only for an installed Polder bundle.")


def create(installation: Installation, *, platform: str, run: Runner) -> Shortcut:
    """Write (or rewrite) the user's ``Polder.lnk`` for this bundle."""
    _require_windows_bundle(installation, platform)
    shortcut = planned(installation)
    if not shortcut.path.parent.is_dir():
        raise LauncherError(f"the Start menu folder does not exist: {shortcut.path.parent}")
    extra = {
        "POLDER_LNK": str(shortcut.path),
        "POLDER_LNK_TARGET": str(shortcut.target),
        "POLDER_LNK_DIR": str(shortcut.working_dir),
        "POLDER_LNK_ICON": "" if shortcut.icon is None else str(shortcut.icon),
        "POLDER_LNK_DESCRIPTION": DESCRIPTION,
    }
    result = _run_script(_WRITE, extra, installation.env, run)
    if result.returncode != 0:
        detail = (result.stderr or "").strip().splitlines()
        reason = detail[-1] if detail else f"exit code {result.returncode}"
        raise LauncherError(f"the Start menu shortcut could not be written: {reason}")
    written = read_target(shortcut.path, installation.env, run)
    if written is None or not points_here(written, installation):
        raise LauncherError(
            f"the Start menu shortcut was written but does not start {shortcut.target}: "
            f"{shortcut.path} starts {written or 'nothing that could be read'}"
        )
    data_dir = _data_dir(installation)
    # Icons of earlier logos no shortcut shows any more. Only when this shortcut shows a logo
    # icon: with polder.ico (no logo, or one that failed a check just now) nothing is known to
    # be obsolete, and the current logo's icon must stay.
    if (
        data_dir is not None
        and shortcut.icon is not None
        and shortcut.icon.parent == logo.icon_dir(data_dir)
    ):
        logo.remove_other_icons(data_dir, keep=shortcut.icon)
    return shortcut


def remove(installation: Installation, *, platform: str, run: Runner) -> Path | None:
    """Delete the user's ``Polder.lnk`` when it starts this bundle; None when there was none.

    A shortcut that starts another folder (another Polder, or a moved one) is left alone: this
    bundle did not make it, so removing it here could break a working installation.
    """
    _require_windows_bundle(installation, platform)
    path = shortcut_path(installation.env)
    if path is None or not path.is_file():
        return None
    target = read_target(path, installation.env, run)
    if target is None or not points_here(target, installation):
        starts = target or "something that could not be read"
        raise LauncherError(
            f"the Start menu shortcut {path} starts {starts}, "
            f"not this Polder ({installation.root / BUNDLE_COMMAND_WINDOWS}), so it was left "
            "in place. Run the remove command in the folder it starts, or run "
            f"`{BUNDLE_ENTRY_WINDOWS} shortcut` here first to point it at this folder."
        )
    try:
        path.unlink()
    except OSError as exc:
        raise LauncherError(f"the Start menu shortcut could not be removed: {exc}") from exc
    return path


def follow(installation: Installation, *, platform: str, run: Runner) -> Path | None:
    """Point the user's ``Polder.lnk`` at this bundle when it starts an older Polder install
    folder (an update in a new folder, #283); that folder when it did, else None.

    Nothing happens without a shortcut, off Windows, outside a bundle, or when the shortcut
    cannot be read. A shortcut that starts anything but ``Polder.cmd``, one on a network or
    device path, one in a folder that still holds a Polder bundle of the same or a newer
    release (or one whose release cannot be compared), and one in a folder that is not a
    bundle are left alone: a newer release takes over, an older one does not take back. See
    :func:`polder_launcher.layout.may_take_over`.

    Raises:
        LauncherError: the shortcut could not be rewritten (see :func:`create`).
    """
    if platform != "win32" or not installation.bundle.is_bundle:
        return None
    path = shortcut_path(installation.env)
    if path is None or not path.is_file():
        return None
    target = read_target(path, installation.env, run)
    if target is None or not is_local_drive(str(target)):
        return None  # before any look at the file system: a network path must not be probed
    if not target.is_absolute() or points_here(target, installation):
        return None
    if os.path.normcase(target.name) != os.path.normcase(BUNDLE_COMMAND_WINDOWS):
        return None
    other = target.parent
    if not may_take_over(installation, other):
        return None
    create(installation, platform=platform, run=run)
    return other


def points_here(target: Path, installation: Installation) -> bool:
    """Whether a shortcut target is this bundle's ``Polder.cmd`` (Windows compares paths
    without case)."""
    expected = installation.root / BUNDLE_COMMAND_WINDOWS
    return os.path.normcase(str(target)) == os.path.normcase(str(expected))


def read_target(path: Path, env: Mapping[str, str], run: Runner) -> Path | None:
    """The target of an existing shortcut, or None when PowerShell cannot read it."""
    try:
        result = _run_script(_READ, {"POLDER_LNK": str(path)}, env, run)
    except LauncherError:
        return None
    lines = (result.stdout or "").strip().splitlines()
    if result.returncode != 0 or not lines:
        return None
    return Path(lines[-1].strip())
