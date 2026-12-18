"""A per-user Start menu shortcut for a Windows bundle, so Windows search finds Polder (#234).

``polder shortcut`` writes ``Polder.lnk`` into the user's own Start menu folder
(``%APPDATA%\\Microsoft\\Windows\\Start Menu\\Programs``): no administrator rights, nothing
machine-wide. ``polder shortcut --remove`` deletes exactly that file. The shortcut starts the
bundle's ``Polder.cmd`` in the bundle folder, so it does what a double-click does.

The shortcut shows the logo an administrator uploaded (ADR 0012), when there is one: an ``.ico``
made from it in ``<data>/launcher/`` (:mod:`polder_launcher.logo`). Else it shows the bundle's
``polder.ico``. The icon is chosen when the command runs, so after a new upload (or a reset to
the default logo) running ``Polder.cmd shortcut`` again picks up the change.

An update is unpacked into a new folder, so the user's ``Polder.lnk`` can still start
``Polder.cmd`` of another Polder install folder. :func:`stale_target` only looks: ``polder
start`` names that folder in a note, and the Windows tray then enables "Use this folder for the
shortcut and autostart". Only that menu item runs :func:`follow`, which points the shortcut at
this folder; ``polder shortcut`` rewrites it for this folder in any case. A start never changes
the shortcut (#283, #453). :func:`follow` never makes a shortcut: only ``polder shortcut`` and
the setup wizard make one, on the user's request.

The shortcut is read in pure Python (:mod:`polder_launcher.lnk`) and written in this process
through the Shell's ``IShellLinkW`` COM object (:mod:`polder_launcher.shortcut_win32`); no other
program is started for either.

A bundle on a mapped drive or a network share gets a shortcut that names its target only in
network form (under the mapped drive letter, else the share's UNC name). :func:`read_started`
returns that form as text, for :func:`create`, :func:`remove`, and doctor to compare and show;
nothing hands it to the file system, and :func:`stale_target` (which looks at the folder) never
sees it.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from polder_launcher import lnk, logo
from polder_launcher.layout import (
    BUNDLE_COMMAND_WINDOWS,
    BUNDLE_ENTRY_WINDOWS,
    Installation,
    LauncherError,
    is_local_drive,
    may_take_over,
)

SHORTCUT_NAME = "Polder.lnk"
#: The icon a bundle ships at its root; without it the shortcut shows the icon of ``Polder.cmd``.
ICON_NAME = "polder.ico"
DESCRIPTION = "Start Polder"
_PROGRAMS = ("Microsoft", "Windows", "Start Menu", "Programs")


@dataclass(frozen=True)
class Shortcut:
    """What the Start menu shortcut of one bundle points at."""

    path: Path
    target: Path
    working_dir: Path
    icon: Path | None
    description: str = DESCRIPTION


#: Writes a :class:`Shortcut` to its path; tests pass a fake, Windows uses
#: :func:`polder_launcher.shortcut_win32.write_shortcut`.
Writer = Callable[[Shortcut], None]


def windows_writer() -> Writer:
    """The in-process COM writer; imported only when a shortcut is written on Windows."""
    from polder_launcher.shortcut_win32 import write_shortcut

    return write_shortcut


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
        raise LauncherError(
            "APPDATA is not set, so the Start menu folder is unknown.", "shortcut_no_appdata"
        )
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


def _require_windows_bundle(installation: Installation, platform: str) -> None:
    if platform != "win32":
        raise LauncherError(
            "a Start menu shortcut exists only on Windows.", "shortcut_windows_only"
        )
    if not installation.bundle.is_bundle:
        raise LauncherError(
            "a Start menu shortcut is made only for an installed Polder bundle.",
            "shortcut_not_a_bundle",
        )


def create(installation: Installation, *, platform: str, write: Writer | None = None) -> Shortcut:
    """Write (or rewrite) the user's ``Polder.lnk`` for this bundle, then read it back.

    ``write`` writes the file (default: :func:`windows_writer`, in process through COM). Any
    exception from it, or from loading it, is raised as :class:`LauncherError`.

    Raises:
        LauncherError: not a Windows bundle, no Start menu folder, the write failed, or the
            file read back does not start this bundle's ``Polder.cmd``.
    """
    _require_windows_bundle(installation, platform)
    shortcut = planned(installation)
    if not shortcut.path.parent.is_dir():
        raise LauncherError(
            f"the Start menu folder does not exist: {shortcut.path.parent}",
            "shortcut_folder_missing",
            path=str(shortcut.path.parent),
        )
    try:
        (windows_writer() if write is None else write)(shortcut)
    except LauncherError:
        raise
    except Exception as exc:  # ctypes and COM fail in many ways; each one is a failed write
        reason = str(exc) or type(exc).__name__
        raise LauncherError(
            f"the Start menu shortcut could not be written: {reason}",
            "shortcut_write_failed",
            reason=reason,
        ) from exc
    written = read_started(shortcut.path)
    if written is None or not points_here(written, installation):
        raise LauncherError(
            f"the Start menu shortcut was written but does not start {shortcut.target}: "
            f"{shortcut.path} starts {written or 'nothing that could be read'}",
            "shortcut_not_pointing_here",
            target=str(shortcut.target),
            path=str(shortcut.path),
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


def remove(installation: Installation, *, platform: str) -> Path | None:
    """Delete the user's ``Polder.lnk`` when it starts this bundle; None when there was none.

    A shortcut that starts another folder (another Polder, or a moved one) is left alone: this
    bundle did not make it, so removing it here could break a working installation.
    """
    _require_windows_bundle(installation, platform)
    path = shortcut_path(installation.env)
    if path is None or not path.is_file():
        return None
    target = read_started(path)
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


def stale_target(installation: Installation, *, platform: str) -> Path | None:
    """The other Polder install folder the user's ``Polder.lnk`` starts, when this bundle would
    take the shortcut over from it (an update in a new folder, #283); else None. Only reads.

    None without a shortcut, off Windows, outside a bundle, or when the shortcut cannot be read.
    A shortcut that starts anything but ``Polder.cmd``, one on a network or device path, one in
    a folder that still holds a Polder bundle of the same or a newer release (or one whose
    release cannot be compared), and one in a folder that is not a bundle are not taken over: a
    newer release takes over, an older one does not take back. See
    :func:`polder_launcher.layout.may_take_over`.

    A Start menu folder that is not on a lettered drive (``APPDATA`` redirected to a UNC share)
    is not looked at either: this runs at every start and in the Windows tray, unasked, so it
    must not reach the network. A mapped drive letter counts as a lettered drive here, as in
    :func:`polder_launcher.layout.is_local_drive`, which works on the text alone.
    """
    if platform != "win32" or not installation.bundle.is_bundle:
        return None
    path = shortcut_path(installation.env)
    if path is None or not is_local_drive(str(path)) or not path.is_file():
        return None
    target = read_target(path)
    if target is None or not is_local_drive(str(target)):
        return None  # before any look at the file system: a network path must not be probed
    if not target.is_absolute() or points_here(target, installation):
        return None
    if os.path.normcase(target.name) != os.path.normcase(BUNDLE_COMMAND_WINDOWS):
        return None
    other = target.parent
    return other if may_take_over(installation, other) else None


def follow(
    installation: Installation, *, platform: str, write: Writer | None = None
) -> Path | None:
    """Point the user's ``Polder.lnk`` at this bundle when :func:`stale_target` names another
    install folder; that folder when it did, else None. Never makes a shortcut.

    Runs only on the user's explicit choice (the tray's "Use this folder for the shortcut and
    autostart"), never on its own at a start (#453).

    Raises:
        LauncherError: the shortcut could not be rewritten (see :func:`create`).
    """
    other = stale_target(installation, platform=platform)
    if other is None:
        return None
    create(installation, platform=platform, write=write)
    return other


def points_here(target: str | Path, installation: Installation) -> bool:
    """Whether a shortcut target is this bundle's ``Polder.cmd`` (Windows compares paths
    without case). Compares text only: ``target`` is never looked at."""
    expected = installation.root / BUNDLE_COMMAND_WINDOWS
    return os.path.normcase(str(target)) == os.path.normcase(str(expected))


def read_target(path: Path) -> Path | None:
    """The local target of an existing shortcut (:mod:`polder_launcher.lnk`), or None when the
    file cannot be read, is not a shortcut, or names no local path (one that names only a
    network form: see :func:`read_started`)."""
    link = lnk.read(path)
    if link is None or not link.target:
        return None
    return Path(link.target)


def read_started(path: Path) -> str | None:
    """What an existing shortcut starts, as text to compare with :func:`points_here` and to
    show: the local target, else the network form (a mapped drive letter or a share, see
    :mod:`polder_launcher.lnk`). None when the file cannot be read, is not a shortcut, or names
    neither. Never pass it to the file system: a network form may reach the network."""
    link = lnk.read(path)
    if link is None:
        return None
    return link.target or link.network_target or None
