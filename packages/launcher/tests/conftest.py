"""Safeguards for every launcher test: no real status icon, no real LaunchAgent (#236).

A ``polder start`` of a macOS bundle starts the menu bar icon. A test that reaches that point
with the real ``subprocess.Popen`` would start a real icon (the test's own Python has
``polder_launcher`` installed), so :func:`polder_launcher.cli.spawn_icon` refuses the real
``Popen`` here, and while it runs ``subprocess.Popen`` itself is a stub that refuses too, so a
fake that hands on to the real one cannot start an icon either. A test that passes a fake still
sees what would be started. ``polder start`` treats a refusal as an icon that could not start,
and goes on.

The LaunchAgent behind "Open at Login" is written only under a home folder the test passes.
"""

from __future__ import annotations

import subprocess
from typing import Any

import pytest

from polder_launcher import cli, tray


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
