"""What the Windows tray icon shows and does, without any Win32 (#236, ADR 0006).

The tray reads the same source as ``polder status``: the run file and the supervisor's
``GET /status`` over its loopback control channel (ADR 0015). :func:`view_of` turns that into a
:class:`TrayView`: one of five states, a tooltip in words, and which menu items are enabled. The
Win32 layer (:mod:`polder_launcher.tray_win32`) only draws a view and calls :class:`TrayActions`.

The actions reuse the ``polder`` command: Start, Stop, and Index run ``polder_launcher.cli`` in a
process without a window, so the tray behaves exactly as the terminal commands do, and Start puts
run-all outside the tray's job as ``polder start`` always does. The tray opens no port of its own.

Autostart is opt-in and per user: a value under ``HKCU\\...\\CurrentVersion\\Run`` that starts the
tray, written and removed only on the user's request (:class:`Autostart`).

The icon starts from the logo an administrator uploaded, when there is one
(:mod:`polder_launcher.logo`), else from the bundle's ``polder.ico``. :class:`LogoWatch` looks for a
new logo at most once a minute, so an upload shows without restarting the tray.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
import webbrowser
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Protocol

from polder_launcher import logo
from polder_launcher.client import ChannelError, ControlClient, Supervisor, SupervisorState
from polder_launcher.layout import LOG_PATTERN, Installation
from polder_sdk.runfile import loopback_url

PRODUCT = "Polder"
#: Windows cuts a tray tooltip at 127 characters.
TOOLTIP_MAX = 127
#: How often the tray asks for the status; a change shows within this many seconds.
POLL_EVERY_S = 3.0
#: How often the tray looks for a newly uploaded logo (ADR 0012), at most.
LOGO_CHECK_EVERY_S = 60.0
#: run-all's states of a service that exited (as in ``polder status``).
FAILED_STATES = ("restarting", "stays down")
CREATE_NO_WINDOW = 0x08000000
#: The tray's own process: no console, its own process group, outside the caller's job object
#: (so closing the window or run-all's kill-on-close job does not end it).
DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_BREAKAWAY_FROM_JOB = 0x01000000
TRAY_CREATION_FLAGS = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_BREAKAWAY_FROM_JOB
#: The per-user Run key and the value the tray writes there when the user opts in.
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_VALUE = "Polder tray"
#: The doctor's report, written next to the logs and opened in the user's text editor.
DOCTOR_REPORT = "doctor-report.txt"
DOCTOR_TIMEOUT_S = 300.0


class TrayState(Enum):
    RUNNING = "running"
    STARTING = "starting"
    STOPPING = "stopping"
    STOPPED = "stopped"
    PROBLEM = "problem"


class Action(Enum):
    OPEN = "Open Polder"
    START = "Start"
    STOP = "Stop"
    INDEX = "Index the documents"
    LOGS = "Show the log"
    DOCTOR = "Run doctor"
    AUTOSTART = "Start the tray with Windows"
    QUIT = "Quit"


#: The menu, top to bottom; ``None`` is a separator.
MENU: tuple[Action | None, ...] = (
    Action.OPEN,
    None,
    Action.START,
    Action.STOP,
    Action.INDEX,
    None,
    Action.LOGS,
    Action.DOCTOR,
    Action.AUTOSTART,
    None,
    Action.QUIT,
)


@dataclass(frozen=True)
class TrayView:
    """One snapshot of what the tray shows."""

    state: TrayState
    detail: str = ""
    gateway_url: str = ""
    enabled: frozenset[Action] = field(default_factory=frozenset)

    @property
    def tooltip(self) -> str:
        """``Polder: running (10 services)``: the state in words, never only a color."""
        text = f"{PRODUCT}: {self.state.value}"
        if self.detail:
            text += f" ({self.detail})"
        return text if len(text) <= TOOLTIP_MAX else text[: TOOLTIP_MAX - 3] + "..."


_ALWAYS = frozenset({Action.LOGS, Action.DOCTOR, Action.AUTOSTART, Action.QUIT})


def _view(state: TrayState, detail: str = "", url: str = "", *extra: Action) -> TrayView:
    enabled = set(_ALWAYS) | set(extra)
    if url:
        enabled.add(Action.OPEN)
    return TrayView(state, detail, url, frozenset(enabled))


def _names(services: list[dict[str, Any]]) -> str:
    names = [str(s.get("name", "?")) for s in services]
    return ", ".join(names[:3]) + (f" and {len(names) - 3} more" if len(names) > 3 else "")


def view_of(found: Supervisor, body: dict[str, Any] | None) -> TrayView:
    """The tray's view of the run file's supervisor and its ``GET /status`` answer.

    ``body`` is None when the supervisor did not answer the status request.
    """
    if found.state is SupervisorState.UNSAFE:
        return _view(TrayState.PROBLEM, "a run file this user did not write")
    if found.state is not SupervisorState.RUNNING:
        return _view(TrayState.STOPPED, "", "", Action.START)
    if body is None:
        return _view(TrayState.PROBLEM, "the supervisor does not answer", "", Action.STOP)
    url = loopback_url(str(body.get("gateway_url") or ""))
    supervisor = body.get("supervisor") or {}
    if isinstance(supervisor, dict) and supervisor.get("state") == "stopping":
        return _view(TrayState.STOPPING, "stopping the services")
    services = [s for s in body.get("services") or [] if isinstance(s, dict)]
    failed = [s for s in services if s.get("state") in FAILED_STATES]
    if failed:
        return _view(TrayState.PROBLEM, f"down: {_names(failed)}", url, Action.STOP, Action.INDEX)
    if body.get("mode") == "setup":
        return _view(TrayState.PROBLEM, "setup is not finished", url, Action.STOP)
    with_port = [s for s in services if s.get("health") in ("ok", "down")]
    waiting = [s for s in with_port if s.get("health") != "ok"]
    if waiting:
        up = len(with_port) - len(waiting)
        return _view(
            TrayState.STARTING, f"{up} of {len(with_port)} services answer", url, Action.STOP
        )
    count = len(services)
    detail = f"{count} service{'s' if count != 1 else ''}"
    return _view(TrayState.RUNNING, detail, url, Action.STOP, Action.INDEX)


#: Badge colors (RGB) per state; STOPPED has none: the icon is greyed out instead.
BADGE: Mapping[TrayState, tuple[int, int, int] | None] = {
    TrayState.RUNNING: (0x2E, 0xA0, 0x43),
    TrayState.STARTING: (0xE0, 0x9B, 0x10),
    TrayState.STOPPING: (0xE0, 0x9B, 0x10),
    TrayState.STOPPED: None,
    TrayState.PROBLEM: (0xD0, 0x31, 0x2D),
}


def decorate(pixels: bytearray, size: int, state: TrayState) -> bytearray:
    """The icon for ``state``: 32-bit BGRA ``pixels`` (top-down rows) with the state's badge.

    Running, starting, stopping, and problem put a colored dot in the lower right corner; stopped
    greys the whole icon out. The tooltip names the state too, so color is never the only signal.
    """
    out = bytearray(pixels)
    color = BADGE[state]
    if color is None:
        for i in range(0, len(out), 4):
            b, g, r = out[i], out[i + 1], out[i + 2]
            grey = (r * 30 + g * 59 + b * 11) // 100
            grey = 128 + (grey - 128) // 2  # flatter, so it reads as "off"
            out[i : i + 3] = bytes((grey, grey, grey))
            out[i + 3] = out[i + 3] * 3 // 5
        return out
    radius = max(2, size * 5 // 16)
    cx = cy = size - radius - 1
    red, green, blue = color
    for y in range(size):
        for x in range(size):
            d2 = (x - cx) ** 2 + (y - cy) ** 2
            if d2 > (radius + 1) ** 2:
                continue
            i = (y * size + x) * 4
            if d2 <= radius**2:
                out[i : i + 4] = bytes((blue, green, red, 255))
            else:  # a white ring keeps the dot visible on a dark or a same-colored logo
                out[i : i + 4] = b"\xff\xff\xff\xff"
    return out


def default_mark(size: int) -> bytearray:
    """A plain Polder-blue disc, for a checkout or bundle without ``polder.ico``."""
    out = bytearray(size * size * 4)
    r = size / 2 - 0.5
    for y in range(size):
        for x in range(size):
            if (x - r) ** 2 + (y - r) ** 2 <= r * r:
                i = (y * size + x) * 4
                out[i : i + 4] = bytes((0x8A, 0x4E, 0x1F, 255))  # BGRA of #1F4E8A
    return out


@dataclass
class LogoWatch:
    """Which icon file the tray starts from: the uploaded logo's ``.ico``, or None for
    ``polder.ico``. Looked up at most once every ``every_s`` seconds; every problem is None."""

    data_dir: Path | None
    find: Callable[[Path], Path | None] = logo.logo_icon
    clock: Callable[[], float] = time.monotonic
    every_s: float = LOGO_CHECK_EVERY_S
    current: Path | None = None
    checked_at: float | None = None

    def check(self) -> bool:
        """Look again when it is time; True when the icon file differs from the last look."""
        now = self.clock()
        if self.checked_at is not None and now - self.checked_at < self.every_s:
            return False
        self.checked_at = now
        found: Path | None = None
        if self.data_dir is not None:
            try:
                found = self.find(self.data_dir)
            except Exception:  # a broken logo must never stop the status polling
                found = None
        changed = found != self.current
        self.current = found
        return changed


# ---------------------------------------------------------------------------
# Reading the status
# ---------------------------------------------------------------------------


def poll(installation: Installation, find: Callable[[Path], Supervisor]) -> TrayView:
    """Read the run file and the supervisor's status once; never raises for a missing Polder."""
    found = find(installation.run_file)
    body: dict[str, Any] | None = None
    if found.state is SupervisorState.RUNNING and found.info is not None:
        try:
            code, body = ControlClient(found.info, timeout_s=5.0).status()
        except ChannelError:
            body = None
        else:
            if code != 200:
                return _view(TrayState.PROBLEM, f"status answered HTTP {code}", "", Action.STOP)
    return view_of(found, body)


# ---------------------------------------------------------------------------
# Actions
# ---------------------------------------------------------------------------


class Registry(Protocol):
    """The tray's value under the per-user Run key (``winreg`` on Windows, a dict in tests)."""

    def get(self) -> str | None: ...
    def set(self, command: str) -> None: ...
    def delete(self) -> None: ...


def tray_python(installation: Installation) -> str:
    """``pythonw.exe`` next to the interpreter when there is one, so no console window opens."""
    python = Path(installation.python)
    windowless = python.with_name("pythonw.exe")
    return str(windowless) if windowless.is_file() else str(python)


def console_python(python: str) -> str:
    """``python.exe`` next to ``pythonw.exe``: the tray runs windowless, but what it starts
    (the ``polder`` command, and through it run-all and the services) needs a console
    interpreter; ``CREATE_NO_WINDOW`` keeps that console hidden."""
    path = Path(python)
    if path.name.lower() == "pythonw.exe":
        console = path.with_name("python.exe")
        if console.is_file():
            return str(console)
    return python


def tray_command(installation: Installation) -> list[str]:
    """How the tray starts: the installation's windowless interpreter, isolated (-I)."""
    return [tray_python(installation), "-I", "-m", "polder_launcher.tray_win32"]


def _start_file(path: Path) -> None:
    """Open a file with its default program (Windows only: ``os.startfile``)."""
    start = getattr(os, "startfile", None)
    if start is not None:
        start(str(path))


@dataclass
class Autostart:
    """The opt-in "start the tray with Windows" for this user: one Run-key value, reversible."""

    registry: Registry
    installation: Installation

    def command(self) -> str:
        return subprocess.list2cmdline(tray_command(self.installation))

    def enabled(self) -> bool:
        """On only when the value starts this installation's tray: a value another
        installation wrote is not shown as ours, and our toggle does not delete it."""
        return self.registry.get() == self.command()

    def toggle(self) -> bool:
        """Switch autostart; returns the new setting. Switching on replaces another
        installation's value, as the user asked for this one."""
        if self.enabled():
            self.registry.delete()
            return False
        self.registry.set(self.command())
        return True


@dataclass
class TrayActions:
    """What each menu item does; every effect outside this process goes through a field."""

    installation: Installation
    popen: Callable[..., Any] = subprocess.Popen
    open_browser: Callable[[str], bool] = webbrowser.open
    open_file: Callable[[Path], None] = field(default=lambda path: _start_file(path))
    windows: bool = sys.platform == "win32"

    def cli(self, *args: str, **kwargs: Any) -> Any:
        """Run ``polder <args>`` with this installation's interpreter, without a window."""
        # -I as in Polder.cmd: no PYTHON* variables, no user site-packages, not the cwd.
        python = console_python(self.installation.python)
        command = [python, "-I", "-m", "polder_launcher.cli", *args]
        flags = CREATE_NO_WINDOW if self.windows else 0
        return self.popen(
            command,
            cwd=str(self.installation.root),
            env=self.installation.env,
            stdin=subprocess.DEVNULL,
            creationflags=flags,
            **kwargs,
        )

    def run(self, action: Action, view: TrayView) -> None:
        if action is Action.OPEN and view.gateway_url:
            self.open_browser(view.gateway_url)
        elif action is Action.START:
            self.cli("start", stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        elif action is Action.STOP:
            self.cli("stop", stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        elif action is Action.INDEX:
            self.cli("index", stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        elif action is Action.LOGS:
            self.show_log()
        elif action is Action.DOCTOR:
            self.doctor()

    def show_log(self) -> Path | None:
        """Open the newest supervisor log in the user's editor; None when there is none yet."""
        directory = self.installation.log_dir
        logs = [p for p in directory.glob(LOG_PATTERN) if p.is_file()] if directory.is_dir() else []
        if not logs:
            return None
        newest = max(logs, key=lambda p: (p.stat().st_mtime, p.name))
        self.open_file(newest)
        return newest

    def doctor(self) -> Path:
        """Run ``polder doctor`` into a report next to the logs, then open the report."""
        directory = self.installation.log_dir
        directory.mkdir(parents=True, exist_ok=True)
        report = directory / DOCTOR_REPORT
        with report.open("w", encoding="utf-8") as handle:
            proc = self.cli("doctor", stdout=handle, stderr=subprocess.STDOUT)
            try:
                proc.wait(timeout=DOCTOR_TIMEOUT_S)
            except subprocess.TimeoutExpired:
                proc.kill()
                handle.flush()
                handle.write(
                    f"\n(doctor did not finish within {DOCTOR_TIMEOUT_S:.0f} seconds; "
                    "this report is incomplete)\n"
                )
        self.open_file(report)
        return report
