"""What the status icon shows and does, without any Win32 or AppKit (#236, ADR 0006).

The tray reads the same source as ``polder status``: the run file and the supervisor's
``GET /status`` over its loopback control channel (ADR 0015). :func:`view_of` turns that into a
:class:`TrayView`: one of five states, a tooltip in words, and which menu items are enabled. The
Windows tray (:mod:`polder_launcher.tray_win32`) and the macOS menu bar icon
(:mod:`polder_launcher.tray_macos`) only draw a view and call :class:`TrayActions`.

The actions reuse the ``polder`` command: Start, Stop, and Index run ``polder_launcher.cli`` in a
process without a window, so the tray behaves exactly as the terminal commands do, and Start puts
run-all outside the tray's job as ``polder start`` always does. The tray opens no port of its own.

Autostart is opt-in and per user, written and removed only on the user's request
(:class:`Autostart`): on Windows a value under ``HKCU\\...\\CurrentVersion\\Run`` that starts the
tray, on macOS a LaunchAgent in ``~/Library/LaunchAgents`` (:class:`LaunchAgent`, "Open at Login").
After an update unpacked into a new folder, the Windows value and the Start menu shortcut can still
start the old install folder. ``polder start`` only names that folder (:func:`other_folders`); the
Windows menu item "Use this folder for the shortcut and autostart" points both at this folder, on
the user's choice (:func:`use_this_folder`, #283, #453). A value is never written where the user
did not opt in, and a start never changes one.

On Windows the icon starts from the logo an administrator uploaded, when there is one
(:mod:`polder_launcher.logo`), else from the bundle's ``polder.ico``. :class:`LogoWatch` looks for a
new logo at most once a minute, so an upload shows without restarting the tray. On macOS the icon
is a monochrome template glyph (:mod:`polder_launcher.glyph`); the logo is not used there.

"Run doctor" and "Collect diagnostics" write a report next to the logs and open it, so a user
can attach it to an issue without a terminal (#283). Both are redacted with the rules of
:mod:`polder_sdk.redact`: the doctor's output passes the redactor here before it is written, and
the diagnostics report (``polder diagnostics``) is redacted by ``tools/diagnostics.py`` itself.
Nothing is uploaded; the user reads the report and decides what to share.

The Windows icon shows a notification for two things the user must act on (#412): Polder stopped
unexpectedly, and indexing finished with errors. :class:`EventWatch` finds both, each once, and
never names a document: in the polls the icon makes anyway, and for the index runs nobody started by
hand (on a schedule, after an upload) in the agents' own status. The menu item "Show notifications"
switches them off (:class:`TraySettings`, ``tray.json`` next to the run file). macOS shows none
yet: they would not carry Polder's name without a signed app bundle (ADR 0006).
"""

from __future__ import annotations

import contextlib
import errno
import json
import locale
import os
import plistlib
import secrets
import shlex
import stat
import subprocess
import sys
import tempfile
import time
import unicodedata
import webbrowser
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum
from pathlib import Path
from typing import Any, Protocol
from xml.parsers.expat import ExpatError

from polder_launcher import logo, shortcut
from polder_launcher.client import (
    ChannelError,
    ControlClient,
    Supervisor,
    SupervisorState,
    agent_index_run,
)
from polder_launcher.layout import (
    LOG_PATTERN,
    Installation,
    LauncherError,
    is_local_drive,
    may_take_over,
)
from polder_sdk import paths
from polder_sdk.redact import REPORT_HEADER, Redactor, make_redactor, redact_report
from polder_sdk.runfile import RunInfo, loopback_url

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
#: The redacted diagnostics report (``polder diagnostics``), written and opened the same way. A
#: ``.txt`` file, so every system opens it in a text editor; its content is JSON.
DIAGNOSTICS_REPORT = "diagnostics-report.txt"
DIAGNOSTICS_TIMEOUT_S = 120.0
#: What a report says instead of the doctor's output when that output cannot be redacted.
DOCTOR_WITHHELD = "(the doctor's output is withheld: it could not be redacted)"
#: The macOS name of the autostart item, as other menu bar apps call it.
AUTOSTART_LABEL_MACOS = "Open at Login"
#: The per-user LaunchAgent that starts the icon at login on macOS, when the user opts in.
LAUNCH_AGENT_LABEL = "io.github.polder-ai.polder.tray"
#: A LaunchAgent file larger than this is not Polder's; it is not read.
LAUNCH_AGENT_MAX_BYTES = 64 * 1024
#: macOS opens a file with its default program through this command.
OPEN_COMMAND = "/usr/bin/open"
OPEN_TIMEOUT_S = 30.0
#: Held by the running icon (POSIX), next to the run file: one icon per user and installation.
LOCK_NAME = "tray.lock"
#: The icon's own settings, next to the run file: only whether it shows notifications.
SETTINGS_NAME = "tray.json"
#: Polls in a row that must find a crashed supervisor's run file before the icon says so: a clean
#: stop closes its port a moment before it removes the file.
STALE_POLLS = 2
#: An index run's states after it ended: run-all's word for a pipeline run, then the agent's.
INDEX_ENDED = ("done", "finished", "failed", "interrupted")
#: Exit codes of a pipeline without an error; 2 is "nothing to index" (no exports yet).
INDEX_OK_CODES = (0, 2)
#: How often the icon asks the agents for their last index run, for the runs run-all did not start.
AGENT_RUNS_EVERY_S = 15.0
#: run-all's name of an agent's service: ``<id>-agent``.
AGENT_SERVICE_SUFFIX = "-agent"
#: How long after a request for an index run the agent may still start it (run-all waits as long).
INDEX_APPEAR = timedelta(minutes=5)
#: ``FILE_ATTRIBUTE_REPARSE_POINT``: a junction, a symbolic link, or another reparse point.
_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
#: The frameworks that say whether a macOS desktop session is there (see :func:`gui_session`).
_CORE_GRAPHICS = "/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics"
_CORE_FOUNDATION = "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"


def shown_text(text: str) -> str:
    """``text`` without control and format characters (Unicode categories Cc and Cf).

    Text from the supervisor is data: an escape sequence, a line break, or a right-to-left
    override in a service name must not move or reverse what the tooltip and the menu show.
    """
    return "".join(ch for ch in text if unicodedata.category(ch) not in ("Cc", "Cf"))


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
    DIAGNOSTICS = "Collect diagnostics"
    NOTIFICATIONS = "Show notifications"
    AUTOSTART = "Start the tray with Windows"
    USE_THIS_FOLDER = "Use this folder for the shortcut and autostart"
    QUIT = "Quit"


def label(action: Action, platform: str = sys.platform) -> str:
    """The menu text of ``action`` on ``platform`` (a ``sys.platform`` value)."""
    if action is Action.AUTOSTART and platform == "darwin":
        return AUTOSTART_LABEL_MACOS
    return action.value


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
    Action.DIAGNOSTICS,
    Action.NOTIFICATIONS,
    Action.AUTOSTART,
    Action.USE_THIS_FOLDER,
    None,
    Action.QUIT,
)
#: Items only the Windows tray has: macOS has no Start menu shortcut or Run value to point here,
#: and its icon shows no notifications.
WINDOWS_ONLY: frozenset[Action] = frozenset({Action.USE_THIS_FOLDER, Action.NOTIFICATIONS})


def menu(platform: str = sys.platform) -> tuple[Action | None, ...]:
    """:data:`MENU` as ``platform`` (a ``sys.platform`` value) shows it."""
    if platform == "win32":
        return MENU
    return tuple(action for action in MENU if action not in WINDOWS_ONLY)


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
        detail = shown_text(self.detail)
        if detail:
            text += f" ({detail})"
        return text if len(text) <= TOOLTIP_MAX else text[: TOOLTIP_MAX - 3] + "..."


@dataclass(frozen=True)
class MenuEntry:
    """One line of the icon's menu: the header (``action`` None) or a menu item."""

    title: str
    action: Action | None
    enabled: bool
    checked: bool = False


def menu_entries(
    view: TrayView,
    autostart_on: bool,
    platform: str = sys.platform,
    use_this_folder: bool = False,
    notifications_on: bool = True,
) -> list[MenuEntry | None]:
    """The menu for ``view``, top to bottom; ``None`` is a separator.

    First a header that cannot be chosen and names the state in words, then :func:`menu` for
    ``platform``. The autostart item has a check mark while autostart is on, "Show
    notifications" (Windows, always enabled) with ``notifications_on``. "Use this folder for
    the shortcut and autostart" is enabled only with ``use_this_folder`` (see
    :func:`other_folders`), whatever the state.
    """
    entries: list[MenuEntry | None] = [MenuEntry(view.tooltip, None, False), None]
    for action in menu(platform):
        if action is None:
            entries.append(None)
            continue
        checked = (action is Action.AUTOSTART and autostart_on) or (
            action is Action.NOTIFICATIONS and notifications_on
        )
        enabled = use_this_folder if action is Action.USE_THIS_FOLDER else action in view.enabled
        enabled = enabled or action is Action.NOTIFICATIONS  # a setting: whatever the state
        entries.append(MenuEntry(label(action, platform), action, enabled, checked))
    return entries


_ALWAYS = frozenset({Action.LOGS, Action.DOCTOR, Action.DIAGNOSTICS, Action.AUTOSTART, Action.QUIT})


def _view(state: TrayState, detail: str = "", url: str = "", *extra: Action) -> TrayView:
    enabled = set(_ALWAYS) | set(extra)
    if url:
        enabled.add(Action.OPEN)
    return TrayView(state, detail, url, frozenset(enabled))


def _names(services: list[dict[str, Any]]) -> str:
    names = [shown_text(str(s.get("name", "?"))) for s in services]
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


def poll(
    installation: Installation,
    find: Callable[[Path], Supervisor],
    events: EventWatch | None = None,
) -> TrayView:
    """Read the run file and the supervisor's status once; never raises for a missing Polder.

    ``events`` (the Windows icon) sees the same answer and keeps what is worth a notification.
    """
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
    if events is not None:
        events.observe(found, body)
    return view_of(found, body)


# ---------------------------------------------------------------------------
# Notifications (#412): what they say and when, without any Win32
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Notice:
    """One notification. Windows cuts a title at 63 characters and a text at 255."""

    title: str
    text: str


STOPPED_NOTICE = Notice(
    "Polder stopped unexpectedly",
    "Right-click the Polder icon and choose Start to start it again, or Show the log to see "
    "what happened.",
)


def index_notice(run: Mapping[str, Any]) -> Notice | None:
    """The notification for one entry of ``index`` in the supervisor's ``GET /status``; None
    while it runs and when it ended well. Only a count is shown, never a document's name."""
    state, code, failed = run.get("state"), run.get("rc"), run.get("files_failed")
    if state not in INDEX_ENDED or (state == "done" and code is None):
        return None  # still running, or its exit code is not known yet
    files = failed if isinstance(failed, int) and not isinstance(failed, bool) else 0
    if state in ("failed", "interrupted") or (code is not None and code not in INDEX_OK_CODES):
        text = (
            "Indexing stopped before it was done. Right-click the Polder icon and choose Index "
            "the documents to try again, or Show the log to see what happened."
        )
    elif files > 0:
        what = "1 file" if files == 1 else f"{files} files"
        text = f"Polder could not read {what}. Open Polder to see the indexing status."
    else:
        return None
    return Notice("Indexing finished with errors", text)


class EventWatch:
    """Finds what is worth a notification in the polls of one icon, each event once.

    "Stopped unexpectedly" is a run file whose process is gone, for a supervisor this icon saw
    running, over :data:`STALE_POLLS` polls in a row. A clean stop removes the file; one that was
    seen stopping, a file whose port another program answers, and a crash from before this icon
    started say nothing.

    An index run counts once, by its service and start time. The first answer is the baseline:
    runs that had ended before this icon looked are old news.

    run-all lists only the runs that were started through it. The others (on a schedule, after an
    upload) are in the agent's own status, which is asked every :data:`AGENT_RUNS_EVERY_S`. The
    agent names every run, so one that run-all lists too is told once, whichever says it first.
    Of the runs that end between two questions only the last is seen.
    """

    def __init__(
        self,
        ask: Callable[[int], dict[str, Any] | None] = agent_index_run,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ask = ask
        self._clock = clock
        self._forget_agents()
        self._running: RunInfo | None = None  # the supervisor seen running, until it is gone
        self._stopping = False
        self._stale_polls = 0
        self._told: set[tuple[str, str]] | None = None  # index runs not to report (again)
        self._notices: list[Notice] = []

    def take(self) -> list[Notice]:
        """The notifications since the last call, oldest first."""
        notices, self._notices = self._notices, []
        return notices

    def observe(self, found: Supervisor, body: Mapping[str, Any] | None) -> None:
        """One poll: the run file's supervisor and its ``GET /status`` body (None: no answer)."""
        if found.state is SupervisorState.RUNNING:
            if not self._same_run(found.info):
                self._stopping = False
                self._forget_agents()
            self._running, self._stale_polls = found.info, 0
            if body is not None:
                supervisor = body.get("supervisor")
                if isinstance(supervisor, dict) and supervisor.get("state") == "stopping":
                    self._stopping = True  # its index runs end because Polder stops
                else:
                    self._index_runs(body)
                    self._agent_runs(body)
            return
        if self._told is None:
            self._told = set()  # nothing runs: every index run from here on is new
        if found.state is SupervisorState.NONE:
            self._running = None
        gone = found.state is SupervisorState.STALE and not found.problem
        if not (gone and self._same_run(found.info)):
            self._stale_polls = 0
            return
        self._stale_polls += 1
        if self._stale_polls >= STALE_POLLS:
            if not self._stopping:
                self._notices.append(STOPPED_NOTICE)
            self._running = None

    def _same_run(self, info: RunInfo | None) -> bool:
        seen = self._running
        if seen is None or info is None:
            return False
        return (seen.pid, seen.token) == (info.pid, info.token)

    def _index_runs(self, body: Mapping[str, Any]) -> None:
        runs = body.get("index")
        ended = {
            (str(run.get("service")), str(run.get("at"))): run
            for run in (runs if isinstance(runs, list) else [])
            if isinstance(run, dict) and run.get("state") in INDEX_ENDED
        }
        if self._told is None:
            self._told = set(ended)
            return
        for key, run in ended.items():
            notice = index_notice(run) if key not in self._told else None
            if notice is not None:
                self._told.add(key)
                self._notices.append(notice)

    def _forget_agents(self) -> None:
        """For a new supervisor: what its agents say first is the baseline again, because a run
        that the previous stop interrupted is no news."""
        self._ask_at: float | None = None
        self._no_status: set[str] = set()  # services without the route
        self._last_ended: dict[str, object] = {}  # per service: the id of its last ended run
        self._claimed: dict[tuple[str, str], object] = {}  # run-all's entry -> the agent's id

    def _agent_runs(self, body: Mapping[str, Any]) -> None:
        now = self._clock()
        if self._ask_at is not None and now < self._ask_at:
            return
        self._ask_at = now + AGENT_RUNS_EVERY_S
        services = body.get("services")
        for service in services if isinstance(services, list) else []:
            if not isinstance(service, dict):
                continue
            name, port = str(service.get("name")), service.get("port")
            answers = service.get("state") == "running" and service.get("health") == "ok"
            if not (answers and name.endswith(AGENT_SERVICE_SUFFIX) and type(port) is int):
                continue
            if name in self._no_status:
                continue
            try:
                run = self._ask(port)
            except LookupError:
                self._no_status.add(name)
                continue
            if run is not None:
                self._agent_run(name, run, body)

    def _agent_run(self, name: str, run: Mapping[str, Any], body: Mapping[str, Any]) -> None:
        """The current or last run of agent ``name``; empty when it never ran."""
        run_id = run.get("id")
        # Also while it runs: a later run is then told apart from the one run-all started.
        listed = self._listed(name, run, body)
        ended = run.get("state") in INDEX_ENDED
        first_look = name not in self._last_ended
        if first_look or (ended and self._last_ended[name] != run_id):
            self._last_ended[name] = run_id if ended else None
            notice = index_notice(run) if ended and not first_look else None
            assert self._told is not None  # _index_runs saw this answer first
            key = listed or (name, f"run {run_id}")
            if notice is not None and key not in self._told:
                self._told.add(key)
                self._notices.append(notice)

    def _listed(
        self, name: str, run: Mapping[str, Any], body: Mapping[str, Any]
    ) -> tuple[str, str] | None:
        """The key of run-all's entry for this run of the agent; None when run-all has none."""
        started, ended = _time(run.get("started_at")), _time(run.get("ended_at"))
        if ended is None and run.get("state") in INDEX_ENDED:
            ended = started  # a killed run has no end; it is not the one that was just asked for
        runs = body.get("index")
        for entry in runs if isinstance(runs, list) else []:
            if not isinstance(entry, dict) or entry.get("service") != name:
                continue
            key, at = (name, str(entry.get("at"))), _time(entry.get("at"))
            if at is None or started is None:
                continue
            fits = started <= at + INDEX_APPEAR and (ended is None or ended >= at)
            if fits and self._claimed.setdefault(key, run.get("id")) == run.get("id"):
                return key
        return None


def _time(value: object) -> datetime | None:
    """An ISO 8601 time with its offset, else None."""
    try:
        found = datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None
    return found if found is not None and found.tzinfo is not None else None


@dataclass
class TraySettings:
    """The Windows icon's own setting, in ``tray.json`` next to the run file: whether it shows
    notifications. On unless the file says ``{"notifications": false}``."""

    path: Path
    notifications: bool = True

    @classmethod
    def load(cls, path: Path) -> TraySettings:
        """The setting in ``path``; on when there is no file or it cannot be read."""
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = None
        return cls(path, not (isinstance(data, dict) and data.get("notifications") is False))

    def toggle(self) -> bool:
        """Switch notifications and write the file; returns the new setting.

        Raises:
            OSError: the file could not be written; the setting then stays as it was.
        """
        wanted = not self.notifications
        _write_private(self.path, json.dumps({"notifications": wanted}) + "\n")
        self.notifications = wanted
        return wanted


def settings_path(installation: Installation) -> Path:
    """``tray.json`` next to the run file."""
    return installation.run_file.with_name(SETTINGS_NAME)


# ---------------------------------------------------------------------------
# Actions
# ---------------------------------------------------------------------------


class Registry(Protocol):
    """Where the autostart command is kept: the per-user Run key (``winreg``) on Windows, a
    :class:`LaunchAgent` on macOS, a dict in tests."""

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


def tray_command(installation: Installation, platform: str = sys.platform) -> list[str]:
    """How the icon starts, isolated (-I): on Windows the installation's windowless interpreter
    runs the tray; on macOS its interpreter (the bundled one in a bundle) runs the menu bar icon."""
    if platform == "darwin":
        return [installation.python, "-I", "-m", "polder_launcher.tray_macos"]
    return [tray_python(installation), "-I", "-m", "polder_launcher.tray_win32"]


def _start_file(
    path: Path, platform: str = sys.platform, run: Callable[..., Any] = subprocess.run
) -> None:
    """Open a text file: with its default program on Windows (``os.startfile``), in the default
    text editor on macOS (``open -t``).

    macOS gets the absolute path, so a name cannot be read as an option of ``open``, and ``-t``,
    so a file is never run or handed to another program by its name or contents.
    """
    start = getattr(os, "startfile", None)
    if start is not None:
        start(str(path))
    elif platform == "darwin":
        run(
            [OPEN_COMMAND, "-t", str(Path(path).absolute())],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=OPEN_TIMEOUT_S,
            check=False,
        )


@dataclass
class LaunchAgent:
    """The opt-in "Open at Login" on macOS: one LaunchAgent of this user, reversible.

    A :class:`Registry` whose value is the command the agent runs: ``shlex.join`` of its
    ``ProgramArguments``. An agent that runs the icon of another data directory reads as that
    directory plus the command, so it is not taken for this installation's. The file is written
    with :mod:`plistlib` in one step (mode 0644), never through a symbolic link; it takes effect
    at the next login, as ``launchctl`` is never called. There is no ``KeepAlive``: Quit ends the
    icon until the next login.
    """

    installation: Installation
    #: The user's home folder; ``Path.home()`` when None (tests pass a temporary folder).
    home: Path | None = None

    @property
    def path(self) -> Path:
        home = self.home if self.home is not None else Path.home()
        return home / "Library" / "LaunchAgents" / f"{LAUNCH_AGENT_LABEL}.plist"

    def environment(self) -> dict[str, str]:
        """What the icon needs of the launcher's environment: where the data directory is."""
        value = self.installation.env.get(paths.ENV_DATA_DIR, "").strip()
        return {paths.ENV_DATA_DIR: value} if value else {}

    def plist(self, command: str) -> dict[str, Any]:
        """The agent that runs ``command`` (a ``shlex.join`` command line) at login."""
        data: dict[str, Any] = {
            "Label": LAUNCH_AGENT_LABEL,
            "ProgramArguments": shlex.split(command),
            "RunAtLoad": True,
            "LimitLoadToSessionType": "Aqua",
            "ProcessType": "Interactive",
        }
        environment = self.environment()
        if environment:
            data["EnvironmentVariables"] = environment
        return data

    def get(self) -> str | None:
        """The command the agent runs; None without an agent (or with a link in its place)."""
        path = self.path
        if path.is_symlink() or not path.is_file():
            return None
        try:
            with path.open("rb") as handle:
                raw = handle.read(LAUNCH_AGENT_MAX_BYTES + 1)
            data = plistlib.loads(raw) if len(raw) <= LAUNCH_AGENT_MAX_BYTES else None
        except (OSError, ValueError, ExpatError):
            data = None
        if not isinstance(data, dict) or data.get("Label") != LAUNCH_AGENT_LABEL:
            return "(another LaunchAgent)"
        arguments = data.get("ProgramArguments")
        if not isinstance(arguments, list) or not all(isinstance(a, str) for a in arguments):
            return "(another LaunchAgent)"
        command = shlex.join(arguments)
        environment = data.get("EnvironmentVariables") or {}
        if not isinstance(environment, dict):
            return "(another LaunchAgent)"
        theirs = {k: v for k, v in environment.items() if k == paths.ENV_DATA_DIR}
        if theirs != self.environment():
            value = str(theirs.get(paths.ENV_DATA_DIR, ""))
            return f"{paths.ENV_DATA_DIR}={shlex.quote(value)} {command}"
        return command

    def _refuse_link(self) -> Path:
        path = self.path
        if path.is_symlink():
            raise OSError(f"{path} is a symbolic link; Polder does not write through it")
        return path

    def set(self, command: str) -> None:
        """Write the agent in one step; refuses when a symbolic link takes its place."""
        target = self._refuse_link()
        folder = target.parent
        folder.mkdir(parents=True, exist_ok=True)
        data = plistlib.dumps(self.plist(command))
        temporary = folder / f".{target.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
        try:
            # O_EXCL: only a new file is opened, never one that exists or a link.
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(temporary, 0o644)  # whatever the umask: launchd reads it as the user
            self._refuse_link()
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)

    def delete(self) -> None:
        """Remove the agent; refuses when a symbolic link takes its place."""
        self._refuse_link().unlink(missing_ok=True)


@dataclass
class Autostart:
    """The opt-in autostart of the icon for this user: one Run-key value on Windows, one
    LaunchAgent on macOS (:class:`LaunchAgent`); reversible."""

    registry: Registry
    installation: Installation
    platform: str = sys.platform

    def command(self) -> str:
        command = tray_command(self.installation, self.platform)
        if self.platform == "win32":
            return subprocess.list2cmdline(command)
        return shlex.join(command)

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

    def stale_folder(self) -> Path | None:
        """The older Polder install folder a Windows autostart starts the tray of, when this
        installation would take it over; else None (#283). Only reads.

        An update is unpacked into a new folder, so the stored value still starts the old one.
        Only a value in the exact form :meth:`command` writes counts, and only when its
        interpreter sits where this installation's does (``runtime\\python\\pythonw.exe`` in a
        bundle) under a folder that is gone or a Polder bundle of an older release (see
        :func:`polder_launcher.layout.may_take_over`): a newer release takes over, an older one
        does not take back.
        """
        if self.platform != "win32":
            return None
        stored = self.registry.get()
        if stored is None or stored == self.command():
            return None
        arguments = subprocess.list2cmdline(tray_command(self.installation, self.platform)[1:])
        program = windows_program(stored, arguments)
        if program is None or not is_local_drive(str(program)):
            return None  # before any look at the file system: a network path must not be probed
        return self._install_folder(program)

    def follow(self) -> Path | None:
        """Point the autostart at this installation when :meth:`stale_folder` names another
        install folder; that folder when it did, else None.

        Runs only on the user's choice ("Use this folder for the shortcut and autostart"),
        never on its own at a start (#453). No value is written where there was none:
        autostart stays the user's choice.
        """
        other = self.stale_folder()
        if other is None:
            return None
        self.registry.set(self.command())
        return other

    def _install_folder(self, program: Path) -> Path | None:
        """The Polder install folder whose tray ``program`` is; None when it is not one."""
        root = self.installation.root
        try:
            tail = Path(tray_python(self.installation)).relative_to(root)
        except ValueError:  # an interpreter outside the installation: nothing to compare with
            return None
        count = len(tail.parts)
        if not program.is_absolute() or len(program.parts) <= count:
            return None
        theirs = [os.path.normcase(part) for part in program.parts[-count:]]
        if theirs != [os.path.normcase(part) for part in tail.parts]:
            return None
        other = program.parents[count - 1]
        if os.path.normcase(str(other)) == os.path.normcase(str(root)):
            return None
        return other if may_take_over(self.installation, other) else None


@dataclass(frozen=True)
class OtherFolders:
    """The older Polder install folders the Start menu shortcut and the icon's autostart still
    start, when this installation would take them over; None where it would not."""

    shortcut: Path | None = None
    autostart: Path | None = None

    def __bool__(self) -> bool:
        return self.shortcut is not None or self.autostart is not None


def other_folders(
    installation: Installation, registry: Callable[[], Registry], platform: str = sys.platform
) -> OtherFolders:
    """What "Use this folder for the shortcut and autostart" would take over (Windows bundle).

    Only reads: the shortcut file and the Run value, never a write. A part that cannot be read
    counts as nothing to take over. Nothing on the network is looked at: not a shortcut in a
    Start menu folder redirected to a share, nor a target or a Run value on one (see
    :func:`polder_launcher.shortcut.stale_target` and :meth:`Autostart.stale_folder`). The
    Windows tray calls it on its worker thread, never on the window's.
    """
    if platform != "win32" or not installation.bundle.is_bundle:
        return OtherFolders()
    try:
        link = shortcut.stale_target(installation, platform=platform)
    except Exception:  # the check is extra: a broken file must not break the caller
        link = None
    try:
        autostart = Autostart(registry(), installation, platform=platform).stale_folder()
    except Exception:  # as above
        autostart = None
    return OtherFolders(link, autostart)


def use_this_folder(
    installation: Installation,
    registry: Registry,
    platform: str = sys.platform,
    write: shortcut.Writer | None = None,
) -> OtherFolders:
    """Point the Start menu shortcut and the icon's autostart at this installation where
    :func:`other_folders` names an older install folder; returns what was moved.

    The user's choice in the Windows menu. Neither is made where there was none. One that
    fails does not keep the other from moving.

    Raises:
        LauncherError: the shortcut or the Run value could not be rewritten; says which.
    """
    problems: list[str] = []
    link: Path | None = None
    autostart: Path | None = None
    try:
        link = shortcut.follow(installation, platform=platform, write=write)
    except (LauncherError, OSError) as exc:
        problems.append(str(exc))
    try:
        autostart = Autostart(registry, installation, platform=platform).follow()
    except OSError as exc:
        problems.append(f"the autostart could not be changed: {exc}")
    if problems:
        raise LauncherError("; ".join(problems))
    return OtherFolders(link, autostart)


def moved_text(moved: OtherFolders, root: Path) -> str:
    """What :func:`use_this_folder` did, in words, for the message the tray shows."""
    lines = []
    if moved.shortcut is not None:
        lines.append(f"The Start menu shortcut now starts Polder from {root}.")
    if moved.autostart is not None:
        lines.append(f"The Polder icon now starts with Windows from {root}.")
    return "\n".join(lines) or "Nothing to change: neither starts an older Polder install folder."


def windows_program(command: str, arguments: str) -> Path | None:
    """The program of a Windows command line ``<program> <arguments>`` in the form
    :func:`subprocess.list2cmdline` writes it: the program quoted when it holds a space. None
    when the line ends in other arguments or the program is not one plain path."""
    suffix = " " + arguments
    if not command.endswith(suffix):
        return None
    program = command[: -len(suffix)]
    if len(program) >= 2 and program[0] == program[-1] == '"':
        program = program[1:-1]
    elif any(ch.isspace() for ch in program):
        return None
    if not program or '"' in program:
        return None
    return Path(program)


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
        if self.windows:
            kwargs["creationflags"] = CREATE_NO_WINDOW
        else:
            # Its own session: no signal of the icon's terminal or process group reaches it.
            kwargs["start_new_session"] = True
        return self.popen(
            command,
            cwd=str(self.installation.root),
            env=self.installation.env,
            stdin=subprocess.DEVNULL,
            **kwargs,
        )

    def _command(self, *args: str) -> None:
        """Run ``polder <args>`` without output. Off Windows, wait for it (the caller runs this
        in a thread of its own), so no finished process is left behind as a zombie."""
        proc = self.cli(*args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if not self.windows:
            proc.wait()

    def run(self, action: Action, view: TrayView) -> None:
        if action is Action.OPEN and view.gateway_url:
            self.open_browser(view.gateway_url)
        elif action is Action.START:
            # The icon that asks is there already: `start` need not start another one.
            self._command("start", "--no-tray")
        elif action is Action.STOP:
            self._command("stop")
        elif action is Action.INDEX:
            self._command("index")
        elif action is Action.LOGS:
            self.show_log()
        elif action is Action.DOCTOR:
            self.doctor()
        elif action is Action.DIAGNOSTICS:
            self.collect_diagnostics()

    def show_log(self) -> Path | None:
        """Open the newest supervisor log in the default program for text files (on macOS the
        default text editor); None when there is none yet. A symbolic link is never opened."""
        directory = self.installation.log_dir
        found = directory.glob(LOG_PATTERN) if directory.is_dir() else []
        logs = [p for p in found if p.is_file() and not p.is_symlink()]
        if not logs:
            return None
        newest = max(logs, key=lambda p: (p.stat().st_mtime, p.name))
        self.open_file(newest)
        return newest

    def _output(self, proc: Any, timeout: float) -> tuple[str, int | None]:
        """What ``proc`` printed, read from its pipe, and its exit code; None when it did not
        finish in time. It is then killed and reaped (no zombie stays behind), and the text is
        what it printed until then. Nothing it printed touches the disk unredacted."""
        try:
            out, _ = proc.communicate(timeout=timeout)
            code: int | None = proc.returncode
        except subprocess.TimeoutExpired:
            proc.kill()
            out, _ = proc.communicate()
            code = None
        return _decode(out), code

    def _write_report(self, name: str, text: str) -> Path:
        """Write the report ``name`` next to the logs (:func:`_write_private`); its path."""
        report = self.installation.log_dir / name
        _write_private(report, text)
        return report

    def redactor(self) -> Redactor:
        """The redactor for this installation: its home folder, account, checkout, and data."""
        return make_redactor(
            self.installation.env, self.installation.root, self.installation.data_dir
        )

    def doctor(self) -> Path:
        """Run ``polder doctor``, redact what it printed, write that next to the logs, and open it.

        The output is read from a pipe; only the redacted text is written, under a line that
        asks the user to read it before sharing. A line that names a document file is withheld.
        """
        proc = self.cli("doctor", stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        output, code = self._output(proc, DOCTOR_TIMEOUT_S)
        try:
            shown = redact_report(output, self.redactor())
        except Exception:  # never the unredacted text instead
            shown = DOCTOR_WITHHELD + "\n"
        if code is None:
            shown += (
                f"\n(doctor did not finish within {DOCTOR_TIMEOUT_S:.0f} seconds; "
                "this report is incomplete)\n"
            )
        report = self._write_report(DOCTOR_REPORT, f"{REPORT_HEADER}\n\n{shown}")
        self.open_file(report)
        return report

    def collect_diagnostics(self) -> Path:
        """Run ``polder diagnostics`` into a report next to the logs, then open the report.

        ``tools/diagnostics.py`` redacts the report itself, and its first field asks the user to
        read it before sharing. Its error output is not kept (it is not redacted), so a report
        that failed names the command that shows why. Nothing is uploaded.
        """
        proc = self.cli("diagnostics", stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        text, code = self._output(proc, DIAGNOSTICS_TIMEOUT_S)
        command = self.installation.polder_command("diagnostics", windows=self.windows)
        if code is None:
            text += (
                f"\n(diagnostics did not finish within {DIAGNOSTICS_TIMEOUT_S:.0f} seconds; "
                f"this report is incomplete. `{command}` in a terminal shows why.)\n"
            )
        elif code:
            text += (
                f"\n(diagnostics failed with exit code {code}; "
                f"`{command}` in a terminal shows why.)\n"
            )
        report = self._write_report(DIAGNOSTICS_REPORT, text)
        self.open_file(report)
        return report


def _decode(output: bytes | str | None) -> str:
    """A command's output as text: UTF-8, else the system's encoding (a Windows console code
    page), with undecodable bytes replaced."""
    if output is None:
        return ""
    if isinstance(output, str):
        return output
    try:
        return output.decode("utf-8")
    except UnicodeDecodeError:
        return output.decode(locale.getpreferredencoding(False), errors="replace")


def _write_private(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` in one step.

    The text goes to a new owner-only (0600) file with a random name in the same folder,
    created exclusively (never an existing file, never through a link), which then replaces
    ``path``. A ``path`` that is a symbolic link, a junction, or another reparse point is refused
    (``OSError``); the replace itself never follows one either.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    if _is_link(path):
        raise OSError(errno.ELOOP, "a file is never written through symbolic links", str(path))
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(temporary, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise


def _is_link(path: Path) -> bool:
    """True when ``path`` is a symbolic link, a junction, or another reparse point (Windows)."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return False
    attributes = getattr(info, "st_file_attributes", 0)
    return stat.S_ISLNK(info.st_mode) or bool(attributes & _REPARSE_POINT)


# ---------------------------------------------------------------------------
# One icon per user and installation (POSIX; Windows uses a named mutex)
# ---------------------------------------------------------------------------


def gui_session() -> bool:
    """False when macOS says this process has no desktop session to show an icon in (a login
    over SSH, a LaunchDaemon): ``CGSessionCopyCurrentDictionary`` returns NULL there.

    True elsewhere, and on macOS when the frameworks cannot be loaded: then the icon itself
    finds out and says so.
    """
    if sys.platform != "darwin":
        return True
    import ctypes

    try:
        graphics = ctypes.CDLL(_CORE_GRAPHICS)
        foundation = ctypes.CDLL(_CORE_FOUNDATION)
    except OSError:
        return True
    graphics.CGSessionCopyCurrentDictionary.restype = ctypes.c_void_p
    graphics.CGSessionCopyCurrentDictionary.argtypes = []
    foundation.CFRelease.restype = None
    foundation.CFRelease.argtypes = [ctypes.c_void_p]
    session = graphics.CGSessionCopyCurrentDictionary()
    if not session:
        return False
    foundation.CFRelease(session)  # a Copy function: the dictionary is ours to release
    return True


def lock_path(installation: Installation) -> Path:
    """``tray.lock`` next to the run file."""
    return installation.run_file.with_name(LOCK_NAME)


def hold_instance_lock(path: Path) -> int | None:
    """Take the icon's lock: the open descriptor while this process holds it, None when another
    icon holds it. The lock goes with the process, however it ends; the file stays.

    Raises:
        OSError: the lock file cannot be opened (a link in its place, no permission).
    """
    if sys.platform == "win32":
        raise OSError("the icon's lock file is for macOS and Linux; Windows uses a mutex")
    import fcntl  # POSIX only

    path.parent.mkdir(mode=paths.PRIVATE_MODE, parents=True, exist_ok=True)
    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open(path, flags, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    except OSError:
        os.close(fd)
        raise
    return fd
