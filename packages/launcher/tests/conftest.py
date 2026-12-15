"""Safeguards for every launcher test: no real status icon, no real LaunchAgent (#236).

A ``polder start`` of a macOS bundle starts the menu bar icon. A test that reaches that point
with the real ``subprocess.Popen`` would start a real icon (the test's own Python has
``polder_launcher`` installed), so :func:`polder_launcher.cli.spawn_icon` refuses the real
``Popen`` here, and while it runs ``subprocess.Popen`` itself is a stub that refuses too, so a
fake that hands on to the real one cannot start an icon either. A test that passes a fake still
sees what would be started. ``polder start`` treats a refusal as an icon that could not start,
and goes on.

The LaunchAgent behind "Open at Login" is written only under a home folder the test passes.
The Windows Run key is never touched: :func:`polder_launcher.cli.win_registry` gives an empty
stand-in that refuses writes, and on Windows ``WinRegistry.set`` and ``delete`` refuse too. A
Start menu shortcut is written or removed only under an ``APPDATA`` the test passes, never the
real one (#283: the tray's "Use this folder for the shortcut and autostart" rewrites the user's
shortcut). These refusals
raise :class:`RealStateTouched`, a ``BaseException``, so the ``except Exception`` of a command
that must not fail on a side effect cannot swallow them.
"""

from __future__ import annotations

import os
import subprocess
import sys
from typing import Any

import pytest

from polder_launcher import cli, shortcut, tray


class RealStateTouched(BaseException):
    """A test would have changed the real Run key or the real Start menu."""


class RealIconRefused(RuntimeError):
    """A test would have started a real status icon."""


def _refuse_popen(*args: Any, **kwargs: Any) -> Any:
    raise RealIconRefused(f"a test would start a real process for the status icon: {args}")


@pytest.fixture(autouse=True)
def _no_real_status_icon(monkeypatch: pytest.MonkeyPatch) -> None:
    real = cli.spawn_icon

    def guarded(ctx: cli.Context, installation: Any) -> None:
        if ctx.popen is subprocess.Popen:
            raise RealIconRefused("a test would start a real status icon; pass a fake popen")
        with pytest.MonkeyPatch.context() as during:
            during.setattr(subprocess, "Popen", _refuse_popen)
            real(ctx, installation)

    monkeypatch.setattr(cli, "spawn_icon", guarded)


@pytest.fixture(autouse=True)
def _no_real_launch_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("set", "delete"):
        real = getattr(tray.LaunchAgent, name)

        def guarded(self: tray.LaunchAgent, *args: Any, _real: Any = real) -> Any:
            if self.home is None:
                raise AssertionError("a test would change the real ~/Library/LaunchAgents")
            return _real(self, *args)

        monkeypatch.setattr(tray.LaunchAgent, name, guarded)


class _NoRunKey:
    """The Run key as a test sees it: no value, and every write refused."""

    def get(self) -> str | None:
        return None

    def set(self, command: str) -> None:
        raise RealStateTouched("a test would change the real Windows Run key")

    def delete(self) -> None:
        raise RealStateTouched("a test would change the real Windows Run key")


@pytest.fixture(autouse=True)
def _no_real_run_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "win_registry", _NoRunKey)
    if sys.platform != "win32":  # tray_win32 imports only on Windows
        return
    from polder_launcher import tray_win32

    def refuse(self: Any, *args: Any) -> Any:
        raise RealStateTouched("a test would change the real Windows Run key")

    monkeypatch.setattr(tray_win32.WinRegistry, "set", refuse)
    monkeypatch.setattr(tray_win32.WinRegistry, "delete", refuse)


@pytest.fixture(autouse=True)
def _no_real_start_menu(monkeypatch: pytest.MonkeyPatch) -> None:
    appdata = os.path.normcase(os.environ.get("APPDATA", ""))

    for name in ("create", "remove"):
        real = getattr(shortcut, name)

        def guarded(installation: Any, *args: Any, _real: Any = real, **kwargs: Any) -> Any:
            mine = os.path.normcase(installation.env.get("APPDATA", ""))
            if appdata and mine == appdata:
                raise RealStateTouched("a test would change the real Start menu shortcut")
            return _real(installation, *args, **kwargs)

        monkeypatch.setattr(shortcut, name, guarded)
