"""The `polder` command: start, stop, and check a local Polder (ADR 0006 beta.1, ADR 0015).

    polder start [--profile ID] [--no-browser] [--no-tray]
                                                 start everything in the background, wait until
                                                 the gateway answers, open the browser; on a
                                                 Windows or macOS bundle also show the status
                                                 icon while Polder runs, and on Windows say
                                                 when the Start menu shortcut or the icon's
                                                 autostart still starts an older install folder
                                                 (it changes neither)
    polder status                                what runs, and whether it answers
    polder index                                 index the documents (no second terminal)
    polder index --retry-failed                  also parse the files that failed before
    polder stop                                  stop cleanly, then report
    polder logs [--follow]                       the supervisor's log
    polder doctor                                check what Polder needs; plain-language fixes
    polder diagnostics [--markdown] [--out FILE] a redacted report to paste into a bug report;
                                                 never sent anywhere
    polder backup FOLDER                         copy your chats, settings, and project files to a
                                                 new folder in FOLDER, also while Polder runs
    polder shortcut [--remove]                   (Windows bundle) add or remove the user's
                                                 Start menu shortcut
    polder tray [--autostart on|off]             (Windows, macOS) show the status icon in the
                                                 tray or the menu bar; opt in or out of starting
                                                 it when you sign in

`polder` starts one supervisor (``tools/run-all.py --detached``) and talks to it through its
loopback control channel; it never starts a service itself. Exit codes: 0 done, 1 failed,
3 Polder is not running (status, index) or a port it needs is taken (start).

The first start (no profile recorded for this computer yet) runs run-all in setup mode
(``--profile auto``: only the gateway starts) and opens the setup wizard in the browser, through
the one-time sign-in link of ``tools/admin-url.py`` with ``next=/setup`` (#48).
"""

from __future__ import annotations

import argparse
import contextlib
import hmac
import importlib.util
import io
import re
import secrets
import subprocess
import sys
import time
import webbrowser
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import ModuleType
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from polder_launcher import backup, doctor, shortcut, tray
from polder_launcher.client import (
    ChannelError,
    ControlClient,
    Supervisor,
    SupervisorState,
    clear_stale,
    find_supervisor,
    gateway_ready,
)
from polder_launcher.layout import (
    LOG_PATTERN,
    Installation,
    LauncherError,
    load_installation,
)
from polder_launcher.runall import (
    Runner,
    browser_target,
    preflight,
    profile_args,
    spawn_detached,
    tail_lines,
)
from polder_sdk import leftovers, paths
from polder_sdk.leftovers import Leftovers, StopOutcome
from polder_sdk.profile import AUTO_PROFILE, ENV_PROFILE, ProfileError, read_profile_state
from polder_sdk.redact import Redactor
from polder_sdk.runfile import RunFileError, RunInfo, loopback_url, pid_alive, read_run_file

EXIT_OK, EXIT_FAILED, EXIT_NOT_RUNNING = 0, 1, 3
DEFAULT_START_TIMEOUT_S = 600.0
PROGRESS_EVERY_S = 15.0
#: How often `start` asks the supervisor whether the gateway, or a service it waits for, failed.
STATE_EVERY_S = 2.0
#: run-all's states of a service that exited: it restarts it, or its restart budget is spent.
FAILED_STATES = ("restarting", "stays down")
#: How run-all's `skipped` reason of a service starts when it could not resolve the service's
#: command: a missing llama-server or model, or a model that does not match its pin (#388).
#: Unlike the other skips (no config file, another program serves it, not needed), nothing
#: chose it: the service should run and does not. The same text as CONFIG_PROBLEM_PREFIX in
#: tools/run-all.py, which tools/tests/test_model_pin.py checks against this one.
CONFIG_PROBLEM_PREFIX = "configuration problem: "
#: A packaged installation prepares its data directory with the helpers of setup.
SETUP_TOOL = Path("tools") / "setup.py"
_SETUP_MODULE = "polder_setup_for_launcher"
#: Knows whether the filesystem agent's config is still the example an earlier release shipped.
SETUP_JOBS_TOOL = Path("tools") / "setup_jobs.py"
_SETUP_JOBS_MODULE = "polder_setup_jobs_for_launcher"
#: The diagnostics report of the installation (``polder diagnostics``), loaded like setup: a
#: bundle has no uv to run it with (#283).
DIAGNOSTICS_TOOL = Path("tools") / "diagnostics.py"
_DIAGNOSTICS_MODULE = "polder_diagnostics_for_launcher"
#: The name under which tools/setup.py loads ``polder_sdk/paths.py`` by file path. A bundle
#: ships the SDK installed, not as source, so the launcher lends setup the installed module.
#: Must match ``name`` in ``load_sdk_paths()`` of tools/setup.py, which returns a module already
#: in ``sys.modules`` under it; a rename there breaks the first start of a bundle (the tests in
#: packages/launcher/tests/test_layout_bundle.py catch it).
_SETUP_SDK_PATHS_MODULE = "polder_sdk_paths_for_setup"
#: Where the gateway's one-time sign-in link leads on the first start: the setup wizard. The
#: gateway decides which ``next`` values it follows.
SETUP_PAGE = "/setup"
CLAIM_PATH = "/admin/claim"


@dataclass
class Context:
    """Everything a command touches outside this process; tests replace parts of it."""

    load: Callable[[], Installation] = load_installation
    run: Runner = subprocess.run
    popen: Callable[..., Any] = subprocess.Popen
    open_browser: Callable[[str], bool] = webbrowser.open
    clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep
    out: Callable[[str], None] = field(default=lambda text: print(text, flush=True))
    detect: Callable[[], Any] | None = None
    #: What a killed supervisor left running, and how it is stopped (ADR 0016).
    find_leftovers: Callable[[RunInfo], Leftovers] = leftovers.find_leftovers
    stop_leftovers: Callable[[Leftovers, float], StopOutcome] = leftovers.stop_leftovers
    #: A ``sys.platform`` value; tests replace it to run the Windows-only commands anywhere.
    platform: str = sys.platform
    #: The user's home folder, for the macOS LaunchAgent; ``Path.home()`` when None.
    home: Path | None = None
    #: Whether a macOS desktop session is there to show the menu bar icon in.
    gui_session: Callable[[], bool] = tray.gui_session
    #: Writes the Start menu shortcut; None is the in-process COM writer (Windows only).
    write_shortcut: shortcut.Writer | None = None


# C0 and C1 control characters (escape sequences included), except tab: text from the supervisor,
# its logs, or a run file is data and must not drive the terminal.
_CONTROL = re.compile(r"[\x00-\x08\x0a-\x1f\x7f-\x9f]")


def printable(text: str) -> str:
    """``text`` without control characters, so it cannot move the cursor or recolor the terminal."""
    return _CONTROL.sub("", text)


def _say_unsafe(ctx: Context, installation: Installation, found: Supervisor) -> None:
    ctx.out(
        f"Polder does not use {installation.run_file}: {found.problem}. Somebody else may have "
        "put it there. Look at it, and delete it if you did not expect it; `polder` never "
        "removes it for you."
    )


def _names(names: Sequence[str]) -> str:
    """Names from a run file or the process table, joined, without control characters."""
    return ", ".join(printable(name) for name in names)


def _find_leftovers(ctx: Context, found: Supervisor) -> tuple[Leftovers, str]:
    """What the stale run of ``found`` left running (ADR 0016), and why that is unknown ("" when
    it is known). Nothing for a run file that is not stale."""
    if found.state is not SupervisorState.STALE or found.info is None:
        return Leftovers(), ""
    try:
        return ctx.find_leftovers(found.info), ""
    except OSError as exc:  # LeftoverCheckError, or an error of the system itself
        return Leftovers(), str(exc) or type(exc).__name__


def _left_running(info: RunInfo, left: Leftovers) -> str:
    """The leftovers with the command name of each group, so a wrong match would be visible."""
    return (
        f"An earlier Polder (pid {info.pid}) was stopped without stopping its services; these "
        f"still run: {_names(left.shown)}."
    )


def _say_skipped(ctx: Context, left: Leftovers) -> None:
    """Why Polder did not look for what the run of a stale run file left running, if it did not."""
    if left.skipped:
        ctx.out(f"Polder does not look for processes that run left running: {left.skipped}.")


def _stop_leftovers(
    ctx: Context, installation: Installation, info: RunInfo, left: Leftovers
) -> bool:
    """Stop what a killed supervisor left running and say how it went; False when some of it
    still runs, or the stop could not finish (the run file is then kept, so a retry finds the
    run)."""
    longest = leftovers.clamped_grace(info.grace_s) + leftovers.KILL_WAIT_S
    ctx.out(f"Stopping them; this takes up to {longest:.0f} seconds...")
    try:
        outcome = ctx.stop_leftovers(left, info.grace_s)
    except OSError as exc:  # the process table could not be read partway through
        ctx.out(
            f"Polder could not finish stopping them: {printable(str(exc) or type(exc).__name__)}. "
            f"It keeps {installation.run_file}, so `{installation.polder_command('stop')}` can "
            "try again."
        )
        return False
    if outcome.clean:
        ctx.out(f"Stopped cleanly: {_names(outcome.clean)}")
    if outcome.killed:
        ctx.out(f"Had to be stopped hard after the grace period: {_names(outcome.killed)}")
    if outcome.survived:
        ctx.out(
            f"Still running: {_names(outcome.survived)}. Polder keeps {installation.run_file}, "
            f"so `{installation.polder_command('stop')}` can try again; Troubleshooting in the "
            "Polder docs shows how to stop them by hand."
        )
        return False
    return True


def _say_not_running(ctx: Context, installation: Installation, found: Supervisor) -> None:
    if found.state is SupervisorState.UNSAFE:
        _say_unsafe(ctx, installation, found)
    elif found.state is SupervisorState.STALE and found.info is not None:
        left, problem = _find_leftovers(ctx, found)
        if left:
            ctx.out(
                f"Polder is not running. {_left_running(found.info, left)} "
                f"`{installation.polder_command('stop')}` stops them."
            )
            return
        if problem:
            ctx.out(
                f"Polder is not running. A run file from an earlier run (pid {found.info.pid}) "
                f"was left behind at {installation.run_file}."
            )
            ctx.out(f"Polder could not check whether that run left processes running: {problem}")
            return
        ctx.out(
            f"Polder is not running. A run file from an earlier run (pid {found.info.pid}) was "
            f"left behind at {installation.run_file}; `{installation.polder_command('start')}` "
            "removes it."
        )
        _say_skipped(ctx, left)
    elif found.state is SupervisorState.UNREADABLE:
        start = installation.polder_command("start")
        ctx.out(f"Polder is not running. {found.problem}; `{start}` replaces it.")
    else:
        ctx.out("Polder is not running.")


def _run_all_args(args: argparse.Namespace, installation: Installation) -> list[str]:
    extra = profile_args(installation, getattr(args, "profile", None))
    for flag in ("only", "skip", "config"):
        value = getattr(args, flag, None)
        if value:
            extra += [f"--{flag}", value]
    if getattr(args, "skip_build", False):
        extra.append("--skip-build")
    return extra


# ---------------------------------------------------------------------------
# start
# ---------------------------------------------------------------------------


def first_run(installation: Installation) -> bool:
    """True while no profile is recorded for this computer: setup has not finished yet.

    An unreadable state file is not a first run: run-all reports it.
    """
    try:
        return read_profile_state(installation.state_file) is None
    except ProfileError:
        return False


def with_setup_next(target: str) -> str:
    """The sign-in link ``target`` with ``next=/setup``; any other address as it is."""
    parts = urlsplit(target)
    query = dict(parse_qsl(parts.query))
    if parts.path != CLAIM_PATH or "code" not in query or "next" in query:
        return target
    extra = urlencode({"next": SETUP_PAGE}, safe="/")
    return urlunsplit(parts._replace(query=f"{parts.query}&{extra}"))


def _open(
    ctx: Context, installation: Installation, url: str, no_browser: bool, setup: bool = False
) -> None:
    """Open the gateway: only a loopback http(s) address, never what a file says as such.

    With ``setup`` (no profile recorded yet) the sign-in link leads to the setup wizard.
    """
    if no_browser or not url:
        return
    target = browser_target(installation, url, ctx.run)
    if not target:
        ctx.out("The gateway address is not a loopback address; not opening it.")
        return
    if setup:
        target = with_setup_next(target)
    try:
        opened = ctx.open_browser(target)
    except Exception:  # webbrowser raises when no browser can be found
        opened = False
    if not opened:
        ctx.out(f"Open {url} in your browser.")


class _Lines(io.TextIOBase):
    """A text stream that hands every complete line to ``out`` (what setup prints)."""

    def __init__(self, out: Callable[[str], None]) -> None:
        self._out = out
        self._pending = ""

    def writable(self) -> bool:
        return True

    def write(self, text: str) -> int:
        *lines, self._pending = (self._pending + text).split("\n")
        for line in lines:
            self._out(line)
        return len(text)

    def flush(self) -> None:
        if self._pending:
            self._out(self._pending)
            self._pending = ""


def _load_tool(path: Path, name: str) -> ModuleType:
    """A ``tools/`` script of the installation, loaded by path as ``name`` (it imports its own
    siblings, so ``tools/`` is on ``sys.path`` while it loads)."""
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise LauncherError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    tools = str(path.parent)
    added = tools not in sys.path
    if added:
        sys.path.insert(0, tools)
    sys.modules[name] = module  # dataclasses resolve annotations through it
    try:
        spec.loader.exec_module(module)
    except Exception as exc:
        sys.modules.pop(name, None)
        raise LauncherError(f"cannot load {path}: {exc}") from exc
    finally:
        if added:
            sys.path.remove(tools)
    return module


def _load_setup(root: Path) -> ModuleType:
    """``tools/setup.py`` of the installation, loaded by path (it imports its own siblings)."""
    return _load_tool(root / SETUP_TOOL, _SETUP_MODULE)


def _refresh_filesystem_config(setup: ModuleType, installation: Installation) -> str:
    """The first start after an update; what it did, or "". A failure never stops the start."""
    target = setup.filesystem_config_target(installation.root, installation.env)
    example = installation.root / setup.FILESYSTEM_CONFIG_EXAMPLE
    try:
        jobs = _load_tool(installation.root / SETUP_JOBS_TOOL, _SETUP_JOBS_MODULE)
        if not jobs.refresh_root_config(target, example):
            return ""
    except (OSError, ValueError, LauncherError) as exc:
        return f"The settings of the documents agent stay as they are ({target}): {exc}"
    finally:
        sys.modules.pop(_SETUP_JOBS_MODULE, None)
    return (
        f"Updated {target} to the settings of this version. It was still the file an earlier "
        "version made; your documents folder is kept."
    )


def _prepare_packaged_install(ctx: Context, installation: Installation) -> bool:
    """Create the data directory and the configs a first start needs; False when that failed.

    The same steps as setup, with setup's own helpers: the folders owner-only, ``polder.yaml``
    copied from the example, and the filesystem agent's config. Existing files are kept, but a
    filesystem config that is still the example of an earlier release becomes this one's.
    """
    data = installation.data_dir
    ctx.out(f"Your Polder data: {data}")
    lent = _SETUP_SDK_PATHS_MODULE not in sys.modules
    if lent:
        sys.modules[_SETUP_SDK_PATHS_MODULE] = paths
    # Collect setup's lines and print them after the redirect ends: ``ctx.out`` is ``print`` by
    # default, which inside the redirect would write back into the sink and recurse.
    lines: list[str] = []
    sink = _Lines(lines.append)
    try:
        setup = _load_setup(installation.root)
        with contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
            setup.prepare_data_dir(installation.env)
            setup.ensure_platform_config(root=installation.root, env=installation.env)
            setup.ensure_filesystem_config(root=installation.root, env=installation.env)
            refreshed = _refresh_filesystem_config(setup, installation)
        if refreshed:
            lines.append(refreshed)
    except (OSError, ValueError, LauncherError) as exc:
        lines.append(f"Polder cannot prepare {data}: {exc}")
        return False
    finally:
        sink.flush()
        sys.modules.pop(_SETUP_MODULE, None)
        if lent:
            sys.modules.pop(_SETUP_SDK_PATHS_MODULE, None)
        for line in lines:
            ctx.out(line)
    return True


def cmd_start(args: argparse.Namespace, ctx: Context) -> int:
    installation = ctx.load()
    ctx.out(f"Polder in {installation.root}")
    packaged = installation.bundle
    if packaged.problem:
        ctx.out(f"Polder cannot start: {packaged.problem}. Install Polder again.")
        return EXIT_FAILED
    found = find_supervisor(installation.run_file)
    if found.state is SupervisorState.UNSAFE:
        _say_unsafe(ctx, installation, found)
        return EXIT_FAILED
    setup = first_run(installation)
    if found.state is SupervisorState.RUNNING and found.info is not None:
        url = found.info.gateway_url
        ctx.out(f"Polder already runs (pid {found.info.pid}){f': {url}' if url else ''}.")
        _open(ctx, installation, url, args.no_browser, setup)
        # A second double-click brings back an icon the user quit.
        _after_start(args, ctx, installation)
        return EXIT_OK
    left, problem = _find_leftovers(ctx, found)
    if problem:
        # The run file stays: it is the only record of that run, for a later `polder stop`.
        ctx.out(
            f"Warning: Polder could not check whether an earlier run left processes running: "
            f"{problem}. It keeps {installation.run_file}."
        )
    elif left and found.info is not None:
        ctx.out(_left_running(found.info, left))
        if not _stop_leftovers(ctx, installation, found.info, left):
            ctx.out("Polder did not start.")
            return EXIT_FAILED
    else:
        _say_skipped(ctx, left)
    if not problem and clear_stale(installation.run_file, found):
        ctx.out(f"Removed a run file left behind by an earlier run ({installation.run_file}).")
    if packaged.is_bundle and not _prepare_packaged_install(ctx, installation):
        return EXIT_FAILED

    run_all_args = _run_all_args(args, installation)
    if setup and not args.profile and not installation.env.get(ENV_PROFILE, "").strip():
        # No profile yet: run-all starts what the setup wizard needs (setup mode).
        run_all_args = ["--profile", AUTO_PROFILE, *run_all_args]
    check = preflight(installation, run_all_args, ctx.run)
    if check.report is None:
        ctx.out("Polder cannot start:")
        for line in check.errors:
            ctx.out(f"  {line}")
        ctx.out(
            f"`{installation.polder_command('doctor')}` checks everything and says how to fix it."
        )
        return EXIT_FAILED
    if check.busy:
        for service in check.busy:
            owner = service.get("owner")
            by = f"by {owner}" if owner else "by another program"
            ctx.out(f"Port {service.get('port')} is taken {by}; {service.get('name')} needs it.")
        ctx.out(
            "Polder did not start. Stop that program first. If it is an earlier Polder, run "
            f"`{installation.polder_command('stop')}`; `{installation.polder_command('doctor')}` "
            "shows more."
        )
        return EXIT_NOT_RUNNING
    for service in check.services:
        for hint in service.get("prereqs") or []:
            ctx.out(f"Note: {service.get('name')} may not start: {hint}")

    # How the run file of the run-all started here is recognized: not by its pid, because on
    # Windows the process started here (the venv's python.exe) runs run-all as a child (#55).
    # An older run-all (through POLDER_ROOT) does not take --launch-id; its preflight does not
    # say it does, and its run is known by the pid as before.
    launch_id = secrets.token_hex(16) if check.report.get("launch_id") is True else ""
    proc, console = spawn_detached(
        installation,
        run_all_args,
        ctx.popen,
        warn=lambda text: ctx.out(f"Warning: {text}"),
        launch_id=launch_id,
    )
    url = loopback_url(check.gateway_url)
    if setup:
        ctx.out(
            "Starting Polder's setup in the background. It opens in your browser and guides "
            "you through the rest."
        )
    else:
        # A bundle ships the built web app; a checkout builds it on the first start.
        first = "loads" if packaged.is_bundle else "builds the web app and loads"
        ctx.out(
            f"Starting Polder in the background. The first start {first} the models; that can "
            "take a few minutes."
        )
    code = _wait_until_ready(args, ctx, installation, proc, console, url, launch_id, setup)
    # Also after a start that is slow or lost a service: Polder still runs, and the icon shows
    # how it goes. Only a run-all that has ended gets no icon.
    if code == EXIT_OK or proc.poll() is None:
        _after_start(args, ctx, installation)
    return code


def _after_start(args: argparse.Namespace, ctx: Context, installation: Installation) -> None:
    """After a start that leaves Polder running: the icon first, then a note when the shortcut
    or the autostart still starts an older install folder."""
    _icon_after_start(args, ctx, installation)
    _note_other_folders(ctx, installation, icon=not getattr(args, "no_tray", False))


def win_registry() -> tray.Registry:
    """The tray's value under the user's Run key (Windows only; tests replace this function)."""
    from polder_launcher.tray_win32 import WinRegistry

    return WinRegistry()


def _note_other_folders(ctx: Context, installation: Installation, *, icon: bool = True) -> None:
    """On a Windows bundle, say when the Start menu shortcut or the icon's "Start the tray with
    Windows" still starts an older Polder install folder (an update, #283), and how to point it
    here.

    Only reads (#453): a start never rewrites the shortcut or the Run value, as that looks like
    persistence to security software. The user chooses the tray's menu item, or runs the
    command. Without the icon (``start --no-tray``, ``icon`` False) the note names the commands
    first, and the one that shows the icon. Nothing here can fail the start.
    """
    if ctx.platform != "win32" or not installation.bundle.is_bundle:
        return
    found = tray.other_folders(installation, win_registry, ctx.platform)
    if not found:
        return
    shortcut_from, autostart_from = found.shortcut, found.autostart
    if shortcut_from is not None and autostart_from is not None:
        if shortcut_from == autostart_from:
            what = (
                "the Start menu shortcut and the icon's autostart still start Polder from "
                f"{printable(str(shortcut_from))}"
            )
        else:
            what = (
                f"the Start menu shortcut still starts Polder from {printable(str(shortcut_from))}"
                f", and the icon's autostart from {printable(str(autostart_from))}"
            )
    elif shortcut_from is not None:
        what = f"the Start menu shortcut still starts Polder from {printable(str(shortcut_from))}"
    else:
        what = f"the icon's autostart still starts Polder from {printable(str(autostart_from))}"
    commands = []
    if shortcut_from is not None:
        commands.append(f"`{installation.polder_command('shortcut', windows=True)}`")
    if autostart_from is not None:
        commands.append(f"`{installation.polder_command('tray', windows=True)} --autostart on`")
    item = f'"{tray.label(tray.Action.USE_THIS_FOLDER, ctx.platform)}"'
    run = " and ".join(commands)
    if icon:
        how = f"choose {item} in the Polder icon's menu, or run {run}"
    else:
        show = f"`{installation.polder_command('tray', windows=True)}`"
        how = f"run {run}, or run {show} to show the Polder icon and choose {item} in its menu"
    ctx.out(f"Note: {what}. To use this folder, {how}.")


def _icon_where(platform: str) -> str:
    if platform == "darwin":
        return "The Polder icon is in the menu bar."
    return "The Polder icon is in the notification area of the taskbar."


def _icon_after_start(args: argparse.Namespace, ctx: Context, installation: Installation) -> None:
    """After a start of a Windows or macOS bundle that leaves Polder running, show the status
    icon (#236, #283).

    Not with ``--no-tray``, not from a checkout (``polder tray`` starts it there), not without a
    desktop session (a login over SSH), and not on another system. An icon that runs already
    keeps running; the new process sees its lock (on Windows its mutex) and ends. A failure here
    never fails the start: Polder runs, the icon is extra.
    """
    if getattr(args, "no_tray", False) or ctx.platform not in ICON_PLATFORMS:
        return
    if not installation.bundle.is_bundle:
        return
    try:
        if not ctx.gui_session():
            return
    except Exception:  # cannot tell: the icon finds out itself
        pass
    try:
        spawn_icon(ctx, installation)
    except Exception as exc:  # the icon is extra; the start went well
        reason = printable(str(exc)) or type(exc).__name__
        ctx.out(f"Note: the Polder icon could not be started ({reason}); Polder runs without it.")
        return
    ctx.out(_icon_where(ctx.platform))


def _is_mine(info: RunInfo | None, launch_id: str, proc_pid: int) -> bool:
    """True when the run file was written by the run-all this launch started.

    With a launch id only that id counts, never the pid. Without one (an older run-all) the
    run file must name the pid of the process started here.
    """
    if info is None:
        return False
    if launch_id:
        return bool(info.launch_id) and hmac.compare_digest(info.launch_id, launch_id)
    return info.pid == proc_pid


def _wait_until_ready(
    args: argparse.Namespace,
    ctx: Context,
    installation: Installation,
    proc: Any,
    console: Path,
    url: str,
    launch_id: str,
    setup: bool = False,
) -> int:
    deadline = ctx.clock() + args.timeout
    next_progress = ctx.clock() + PROGRESS_EVERY_S
    next_state = ctx.clock()
    # The services the supervisor ever reported as answering: one that answered and crashed
    # later is restarted, and is not a start that failed.
    answered: set[str] = set()
    # The `start_waits` services that did not answer at the last look at the supervisor. It
    # changes only when /status answers: until it ever does, the gateway alone decides, and a
    # /status that fails later keeps what the last answer said.
    pending: list[str] = []
    # Whether the gateway's health check was asked (the run file is this launch's).
    gateway_asked = gateway_up = False
    # The models the recorded profile misses, as the supervisor's last answer says (#422).
    missing: list[str] | None = None
    while ctx.clock() < deadline:
        rc = proc.poll()
        if rc is not None:
            ctx.out(f"Polder stopped while starting (exit code {rc}). The last lines it wrote:")
            for line in tail_lines(console, 25):
                ctx.out(f"  {line}")
            doctor_cmd = installation.polder_command("doctor")
            ctx.out(f"The whole log: {console}. `{doctor_cmd}` checks the setup.")
            return EXIT_NOT_RUNNING if rc == EXIT_NOT_RUNNING else EXIT_FAILED
        try:
            info = read_run_file(installation.run_file)
        except RunFileError:
            info = None
        mine = _is_mine(info, launch_id, proc.pid)
        gateway_up = mine and (not url or gateway_ready(url))
        gateway_asked = gateway_asked or mine
        # Once the gateway answers, every round asks the supervisor: ready needs a fresh look.
        if mine and info is not None and (gateway_up or ctx.clock() >= next_state):
            next_state = ctx.clock() + STATE_EVERY_S
            body = _supervisor_status(info)
            refused = _refused_services(body)
            if refused:
                _say_not_started(ctx, installation, refused)
                return EXIT_FAILED
            gateway = _gateway_service(body)
            if gateway is not None and _answers(gateway):
                answered.add(str(gateway.get("name")))
            elif (
                not gateway_up
                and gateway is not None
                and str(gateway.get("name")) not in answered
                and gateway.get("state") in FAILED_STATES
            ):
                # run-all saw the gateway exit: waiting longer only repeats the failure.
                name = gateway.get("name", "?")
                _say_start_failed(ctx, installation, gateway, f"The gateway ({name})")
                return EXIT_FAILED
            if body is not None:
                missing = _missing_models(body)
                # Setup mode runs only the gateway; nothing else is waited for.
                waits = [] if setup else _start_waits(body)
                pending = []
                for service in waits:
                    name = str(service.get("name"))
                    if _answers(service):
                        answered.add(name)
                        continue
                    if name not in answered and service.get("state") in FAILED_STATES:
                        # As for the gateway: a service an answer needs cannot start.
                        _say_start_failed(ctx, installation, service, f"The {name} service")
                        return EXIT_FAILED
                    pending.append(name)
        if gateway_up and not pending:
            if url:
                ctx.out(f"Polder is ready: {url}")
            else:
                ctx.out("Polder runs (no gateway on this machine).")
            if missing is not None and url:
                # An update gave the recorded profile another model: the wizard installs it.
                names = f" ({_in_words(missing)})" if missing else ""
                ctx.out(f"Open {url}{SETUP_PAGE.lstrip('/')} to install the missing model{names}.")
            _open(ctx, installation, url, args.no_browser, setup or missing is not None)
            if setup:
                ctx.out(
                    "Finish the setup in your browser; stop Polder with "
                    f"`{installation.polder_command('stop')}`."
                )
                return EXIT_OK
            ctx.out(
                f"Index your documents with `{installation.polder_command('index')}`; stop "
                f"Polder with `{installation.polder_command('stop')}`."
            )
            return EXIT_OK
        if ctx.clock() >= next_progress:
            next_progress = ctx.clock() + PROGRESS_EVERY_S
            for line in _progress(info if mine else None):
                ctx.out(line)
        ctx.sleep(1.0)
    # The gateway is named only next to the services it waits for: an older run-all reports none.
    gateway_down = bool(pending) and bool(url) and gateway_asked and not gateway_up
    waiting = (["the gateway"] if gateway_down else []) + pending
    not_yet = f"; {_in_words(waiting)} {'does' if len(waiting) == 1 else 'do'} not answer yet"
    ctx.out(
        f"Polder is still starting after {args.timeout:.0f} s and keeps going in the background"
        f"{not_yet if waiting else ''}. "
        f"`{installation.polder_command('status')}` shows what is up, "
        f"`{installation.polder_command('logs')}` what it prints."
    )
    return EXIT_FAILED


#: The most missing model names a start names.
MAX_MISSING_NAMED = 4


def _missing_models(body: dict[str, Any]) -> list[str] | None:
    """The recorded profile's models that are not on disk while Polder runs, as the supervisor's
    status names them (possibly none by name); None when nothing is missing (#422)."""
    setup = body.get("setup")
    if body.get("mode") != "running" or not isinstance(setup, dict):
        return None
    if setup.get("state") != "models-missing" or not setup.get("profile"):
        return None
    names = setup.get("missing_models")
    if not isinstance(names, list):
        return []
    named = [printable(name).strip()[:128] for name in names if isinstance(name, str)]
    return [name for name in named if name][:MAX_MISSING_NAMED]


def _supervisor_status(info: RunInfo) -> dict[str, Any] | None:
    """The supervisor's GET /status, or None when it does not answer."""
    try:
        _status, body = ControlClient(info, timeout_s=5).status()
    except ChannelError:
        return None
    return body


def _gateway_service(body: dict[str, Any] | None) -> dict[str, Any] | None:
    """The entry of ``services`` that serves the supervisor's gateway address (by its port)."""
    if not body or not isinstance(body.get("gateway_url"), str):
        return None
    try:
        parts = urlsplit(body["gateway_url"])
        port = parts.port or {"http": 80, "https": 443}.get(parts.scheme)
    except ValueError:
        return None
    for service in body.get("services") or []:
        if isinstance(service, dict) and port is not None and service.get("port") == port:
            return service
    return None


def _last_error(service: dict[str, Any]) -> str:
    """The service's last error line; "" from an older run-all that does not report one."""
    value = service.get("last_error")
    return value.strip() if isinstance(value, str) else ""


def _error_label(service: dict[str, Any]) -> str:
    """ "last error", marked when a process before the current one printed it."""
    previous = service.get("last_error_from_previous_start") is True
    return "last error (previous start)" if previous else "last error"


def _answers(service: dict[str, Any]) -> bool:
    """The service runs and its port answers: what run-all's GET /status counts as answered."""
    return service.get("state") == "running" and service.get("health") == "ok"


def _start_waits(body: dict[str, Any] | None) -> list[dict[str, Any]]:
    """The entries of ``services`` that `start` waits for besides the gateway (`start_waits`).

    An older run-all does not report the field: nothing is waited for then.
    """
    if not body:
        return []
    gateway = _gateway_service(body)
    return [
        service
        for service in body.get("services") or []
        if isinstance(service, dict)
        and service is not gateway
        and service.get("start_waits") is True
    ]


def _in_words(names: list[str]) -> str:
    """ "a", "a and b", "a, b and c"."""
    if len(names) <= 1:
        return "".join(names)
    return f"{', '.join(names[:-1])} and {names[-1]}"


def _refused_services(body: dict[str, Any] | None) -> list[tuple[str, str]]:
    """The services run-all did not start for a configuration problem: (name, the problem).

    A service whose model run-all refused (it does not match its pin, or is missing) is not in
    ``services`` at all, so the states `start` waits for never show it (#388).
    """
    if not body:
        return []
    refused: list[tuple[str, str]] = []
    for entry in body.get("skipped") or []:
        if not isinstance(entry, dict):
            continue
        reason = entry.get("reason")
        if isinstance(reason, str) and reason.startswith(CONFIG_PROBLEM_PREFIX):
            refused.append((str(entry.get("name")), reason.removeprefix(CONFIG_PROBLEM_PREFIX)))
    return refused


def _say_not_started(
    ctx: Context, installation: Installation, refused: list[tuple[str, str]]
) -> None:
    """Why `start` fails: run-all did not start these services, and its reason for each."""
    names = _in_words([name for name, _reason in refused])
    ctx.out(f"Polder started, but not {names}:")
    for _name, reason in refused:
        ctx.out(f"  {reason}")
    _say_look_then_restart(ctx, installation, "it" if len(refused) == 1 else "them")


def _say_look_then_restart(ctx: Context, installation: Installation, without: str = "it") -> None:
    ctx.out(
        f"Polder keeps running without {without}, so you can look: "
        f"`{installation.polder_command('logs')}` shows what it printed, "
        f"`{installation.polder_command('status')}` what runs. Fix the cause, then run "
        f"`{installation.polder_command('stop')}` and start Polder again."
    )


def _say_start_failed(
    ctx: Context, installation: Installation, service: dict[str, Any], label: str
) -> None:
    """Why `start` stops waiting: ``label`` names the service that failed before it answered."""
    state = service.get("state")
    error = _last_error(service)
    if error:
        ctx.out(f"{label} could not start ({state}). Its last error:")
        ctx.out(f"  {error}")
    else:
        ctx.out(f"{label} could not start ({state}).")
    _say_look_then_restart(ctx, installation)


def _progress(info: Any) -> list[str]:
    if info is None:
        return ["Still starting (preparing the services)..."]
    body = _supervisor_status(info)
    if body is None:
        return ["Still starting..."]
    services = body.get("services") or []
    up = sum(1 for s in services if s.get("health") == "ok")
    with_port = sum(1 for s in services if s.get("health") in ("ok", "down"))
    lines = [f"Still starting: {up} of {with_port} services answer..."]
    gateway = _gateway_service(body)
    if gateway is not None and gateway.get("health") != "ok" and _last_error(gateway):
        lines.append(
            f"  The gateway ({gateway.get('name', '?')}) does not answer yet; "
            f"its {_error_label(gateway)}: {_last_error(gateway)}"
        )
    pending = [str(s.get("name")) for s in _start_waits(body) if not _answers(s)]
    if gateway is not None and _answers(gateway) and pending:
        lines.append(f"  The gateway answers; waiting for {_in_words(pending)}.")
    return lines


# ---------------------------------------------------------------------------
# status, stop, index
# ---------------------------------------------------------------------------


def _client(ctx: Context, installation: Installation) -> ControlClient | None:
    found = find_supervisor(installation.run_file)
    if found.state is not SupervisorState.RUNNING or found.info is None:
        _say_not_running(ctx, installation, found)
        return None
    return ControlClient(found.info)


def cmd_status(args: argparse.Namespace, ctx: Context) -> int:
    installation = ctx.load()
    client = _client(ctx, installation)
    if client is None:
        return EXIT_NOT_RUNNING
    try:
        _code, body = client.status()
    except ChannelError as exc:
        ctx.out(f"Polder (pid {client.info.pid}) did not answer: {exc}.")
        return EXIT_FAILED
    sup = body.get("supervisor") or {}
    state = "is stopping" if sup.get("state") == "stopping" else "is running"
    profile = sup.get("profile") or "none"
    ctx.out(
        f"Polder {state} (pid {sup.get('pid')}, profile {profile}, since {sup.get('started_at')})."
    )
    if body.get("gateway_url"):
        ctx.out(f"Address: {body['gateway_url']}")
    services = body.get("services") or []
    if services:
        ctx.out(f"  {'service':<20} {'state':<11} {'answers':<8} port")
        for s in services:
            answers = {"ok": "yes", "down": "no"}.get(str(s.get("health")), "-")
            port = s.get("port") if s.get("port") is not None else "-"
            ctx.out(f"  {s.get('name', '?'):<20} {s.get('state', '?'):<11} {answers:<8} {port}")
            error = _last_error(s)
            if error and (answers == "no" or s.get("state") in FAILED_STATES):
                ctx.out(f"    {_error_label(s)}: {error}")
    for s in body.get("skipped") or []:
        ctx.out(f"  {s.get('name')} does not run: {s.get('reason')}")
    for run in body.get("index") or []:
        how = "through the agent" if run.get("via") == "agent" else "as a pipeline run"
        rc = f", exit code {run['rc']}" if "rc" in run else ""
        ctx.out(f"Indexing {run.get('service')} ({how}): {run.get('state')}{rc}")
    if sup.get("log_dir"):
        ctx.out(f"Logs: {sup['log_dir']}")
    return EXIT_OK


def cmd_stop(args: argparse.Namespace, ctx: Context) -> int:
    installation = ctx.load()
    found = find_supervisor(installation.run_file)
    if found.state is SupervisorState.UNSAFE:
        _say_unsafe(ctx, installation, found)
        return EXIT_FAILED
    if found.state is not SupervisorState.RUNNING or found.info is None:
        left, problem = _find_leftovers(ctx, found)
        if problem:
            ctx.out(
                "Polder is not running, but it could not check whether an earlier run left "
                f"processes running: {problem}. It keeps {installation.run_file}, so a later "
                f"`{installation.polder_command('stop')}` can try again; Troubleshooting in the "
                "Polder docs shows how to look by hand."
            )
            return EXIT_FAILED
        if left and found.info is not None:
            ctx.out(f"Polder is not running. {_left_running(found.info, left)}")
            if not _stop_leftovers(ctx, installation, found.info, left):
                return EXIT_FAILED
            clear_stale(installation.run_file, found)  # only now: it was the record of the run
            ctx.out("Polder has stopped.")
            return EXIT_OK
        _say_skipped(ctx, left)
        if clear_stale(installation.run_file, found):
            ctx.out(
                f"Polder was not running; removed a leftover run file ({installation.run_file})."
            )
        else:
            ctx.out("Polder is not running.")
        return EXIT_OK
    info = found.info
    ctx.out(f"Stopping Polder (pid {info.pid}); this takes up to {info.grace_s:.0f} seconds...")
    budget = info.grace_s + 120.0
    try:
        code, body = ControlClient(info).stop(timeout_s=budget)
    except ChannelError as exc:
        code, body = 0, {"error": str(exc)}
    report = body.get("report") if code == 200 else None
    if isinstance(report, dict):
        if report.get("clean"):
            ctx.out(f"Stopped cleanly: {', '.join(report['clean'])}")
        if report.get("killed"):
            ctx.out("Had to be stopped hard after the grace period: " + ", ".join(report["killed"]))
    deadline = ctx.clock() + 30.0
    while pid_alive(info.pid) and ctx.clock() < deadline:
        ctx.sleep(0.25)
    if pid_alive(info.pid):
        ctx.out(f"The supervisor (pid {info.pid}) is still running; `polder status` shows why.")
        return EXIT_FAILED
    if installation.run_file.exists():
        try:
            leftover = read_run_file(installation.run_file)
        except RunFileError:
            leftover = None
        if leftover is not None and leftover.pid == info.pid:
            clear_stale(installation.run_file, Supervisor(SupervisorState.STALE, leftover))
    ctx.out("Polder has stopped.")
    return EXIT_OK


def cmd_index(args: argparse.Namespace, ctx: Context) -> int:
    installation = ctx.load()
    client = _client(ctx, installation)
    if client is None:
        ctx.out(f"Start it first with `{installation.polder_command('start')}`.")
        return EXIT_NOT_RUNNING
    retry = bool(getattr(args, "retry_failed", False))
    try:
        code, body = client.index(retry_failed=True) if retry else client.index()
    except ChannelError as exc:
        ctx.out(f"Polder did not answer: {exc}.")
        return EXIT_FAILED
    results = body.get("results") or []
    # A refused request names each agent's reason in `results` (and sums them up in `error`
    # for the web app): one line per agent here, without the summary.
    if "error" in body and not results:
        ctx.out(f"Cannot index: {body['error']}")
        return EXIT_FAILED
    for result in results:
        name, status = result.get("service"), result.get("status")
        how = "through the running agent" if result.get("via") == "agent" else "as a pipeline run"
        if status == "started":
            ctx.out(f"Indexing {name} started ({how}).{_retrying(result)}")
        elif status == "already-running":
            ctx.out(f"{name} is already indexing.{_not_retried(retry)}")
        else:
            ctx.out(f"Cannot index {name}: {result.get('error') or status}")
    if code in (200, 202):
        if retry and body.get("retry_failed") is not True:
            # An older supervisor ignores the request and starts a plain run.
            ctx.out(
                "This Polder is older than the command and does not retry failed files; it "
                f"started a plain run. Run `{installation.polder_command('stop')}` and "
                f"`{installation.polder_command('start')}` to update it."
            )
        ctx.out(
            f"`{installation.polder_command('logs --follow')}` shows the progress; "
            f"`{installation.polder_command('status')}` shows "
            "when it is done."
        )
        return EXIT_OK
    return EXIT_FAILED


def _retrying(result: dict[str, Any]) -> str:
    """A sentence for a run that also retries the files that failed, with how many."""
    count = result.get("files_to_retry")
    if not isinstance(count, int) or isinstance(count, bool):
        return ""
    noun = "file" if count == 1 else "files"
    return f" It retries {count} failed {noun}."


def _not_retried(retry: bool) -> str:
    """A run that was already going does not take the files that failed along."""
    return " Run this again when it is done to retry the files that failed." if retry else ""


# ---------------------------------------------------------------------------
# logs, doctor
# ---------------------------------------------------------------------------


def _log_dir(installation: Installation) -> Path:
    found = find_supervisor(installation.run_file)
    if found.state is SupervisorState.RUNNING and found.info is not None and found.info.log_dir:
        return Path(found.info.log_dir)
    return installation.log_dir


def _newest_log(directory: Path) -> Path | None:
    files = [p for p in directory.glob(LOG_PATTERN) if p.is_file()]
    return max(files, key=lambda p: (p.stat().st_mtime, p.name)) if files else None


def cmd_logs(args: argparse.Namespace, ctx: Context) -> int:
    installation = ctx.load()
    directory = _log_dir(installation)
    current = _newest_log(directory)
    if current is None:
        start = installation.polder_command("start")
        ctx.out(f"No log files in {directory} yet; `{start}` writes them there.")
        return EXIT_FAILED
    for line in tail_lines(current, args.lines):
        ctx.out(line)
    if not args.follow:
        return EXIT_OK
    position = current.stat().st_size
    try:
        while True:
            ctx.sleep(0.5)
            newest = _newest_log(directory)
            if newest is not None and newest != current:
                current, position = newest, 0
                ctx.out(f"--- {current.name}")
            try:
                with current.open("rb") as handle:
                    handle.seek(position)
                    chunk = handle.read()
            except OSError:
                continue
            if chunk:
                complete, _, _rest = chunk.rpartition(b"\n")
                if complete:
                    position += len(complete) + 1
                    for line in complete.decode("utf-8", errors="replace").splitlines():
                        ctx.out(line)
    except KeyboardInterrupt:
        return EXIT_OK


def cmd_doctor(args: argparse.Namespace, ctx: Context) -> int:
    installation = ctx.load()
    detect = ctx.detect
    if detect is None and not args.no_hardware:
        from polder_sdk.hardware import detect_hardware

        detect = detect_hardware
    ctx.out(f"Polder doctor ({installation.root})")
    checks = doctor.run_checks(
        installation, _run_all_args(args, installation), run=ctx.run, detect=detect
    )
    lines, code = doctor.render(checks)
    for line in lines:
        ctx.out(line)
    return code


def cmd_diagnostics(args: argparse.Namespace, ctx: Context) -> int:
    """Print the redacted report of ``tools/diagnostics.py`` for a bug report (#283).

    The installation's own tool runs in this process with the launcher's environment, so a
    bundle reports its data directory, and with the supervisor's log folder, as ``polder logs``
    finds it. Nothing is sent anywhere: the report goes to stdout or to ``--out``.
    """
    installation = ctx.load()
    # Which installation the report is about; on stderr, so it never mixes into the report.
    # The home folder is shown as ~, in case the user copies the whole terminal window.
    home = ctx.home
    if home is None:
        with contextlib.suppress(RuntimeError):  # no home folder known (a service account)
            home = Path.home()
    shown = Redactor(home=str(home) if home is not None else None).redact(str(installation.root))
    print(f"[diagnostics] installation: {printable(shown)}", file=sys.stderr)
    argv: list[str] = []
    log_dir = _log_dir(installation)
    if log_dir.is_dir():
        argv += ["--log-dir", str(log_dir)]
    if args.markdown:
        argv.append("--markdown")
    if args.out:
        argv += ["--out", args.out]
    if args.lines is not None:
        argv += ["--lines", str(args.lines)]
    if args.no_logs:
        argv.append("--no-logs")
    if args.verify:
        argv.append("--verify")
    tool = _load_tool(installation.root / DIAGNOSTICS_TOOL, _DIAGNOSTICS_MODULE)
    try:
        code: int = tool.main(argv, env=installation.env)
    finally:
        sys.modules.pop(_DIAGNOSTICS_MODULE, None)
    return code


def _size(count: int) -> str:
    """A number of bytes for people: ``812 KB``, ``1.4 GB``."""
    if count < 1_000_000:
        return f"{max(1, round(count / 1000)) if count else 0} KB"
    if count < 1_000_000_000:
        return f"{count / 1_000_000:.1f} MB"
    return f"{count / 1_000_000_000:.1f} GB"


def cmd_backup(args: argparse.Namespace, ctx: Context) -> int:
    """Copy what Polder cannot make again to a folder of the user's choice (#536)."""
    installation = ctx.load()
    ctx.out(f"Making a backup of Polder in {installation.data_dir or installation.root}...")
    result = backup.make_backup(
        installation, args.folder, warn=lambda text: ctx.out(f"Warning: {text}")
    )
    for part in result.parts:
        if part.files:
            files = "1 file" if part.files == 1 else f"{part.files} files"
            ctx.out(f"  {part.name}: {files}, {_size(part.bytes)}")
    ctx.out("Not in the backup:")
    for text in backup.LEFT_OUT:
        ctx.out(f"  {text}")
    for text in result.warnings:
        ctx.out(f"Warning: {text}")
    ctx.out(
        "This backup is not encrypted. It holds your chats and the documents of your projects, and "
        "its config folder can hold passwords and keys. Keep it where only you can read it."
    )
    for text in result.problems:
        ctx.out(f"The backup is not complete: {text}")
    ctx.out(f"The backup is in {result.target}")
    ctx.out('To put it back, see "Put a backup back" in the install guide (docs/install.md).')
    return EXIT_FAILED if result.problems else EXIT_OK


def cmd_shortcut(args: argparse.Namespace, ctx: Context) -> int:
    """Add, refresh, or remove the user's Start menu shortcut (Windows bundle, #234)."""
    installation = ctx.load()
    if args.remove:
        removed = shortcut.remove(installation, platform=ctx.platform)
        if removed is None:
            ctx.out("There is no Polder shortcut in the Start menu.")
        else:
            ctx.out(f"Removed the Start menu shortcut: {removed}")
        return EXIT_OK
    made = shortcut.create(installation, platform=ctx.platform, write=ctx.write_shortcut)
    ctx.out(f"Added Polder to the Start menu: {made.path}")
    ctx.out(
        "Type Polder in Windows search to start it. "
        f"To remove it: {installation.polder_command('shortcut', windows=True)} --remove"
    )
    return EXIT_OK


#: Where the status icon exists: the Windows tray and the macOS menu bar.
ICON_PLATFORMS = ("win32", "darwin")


def spawn_icon(ctx: Context, installation: Installation) -> None:
    """Start the status icon in a process of its own, with no input or output (#236).

    On Windows a windowless process outside this console's and run-all's job, so closing either
    leaves it; on macOS a new session, so closing the Terminal window leaves it. The icon allows
    one of itself per user and installation: a second one ends at once.
    """
    common: dict[str, Any] = {
        "cwd": str(installation.root),
        "env": installation.env,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    command = tray.tray_command(installation, ctx.platform)
    if ctx.platform != "win32":
        ctx.popen(command, start_new_session=True, **common)
        return
    try:
        ctx.popen(command, creationflags=tray.TRAY_CREATION_FLAGS, **common)
    except PermissionError:
        # This window's job does not allow breakaway (as in spawn_detached): the icon may then
        # close with this window.
        ctx.out(
            "Warning: the icon could not be started outside this window's job; it may close "
            "when this window closes."
        )
        flags = tray.TRAY_CREATION_FLAGS & ~tray.CREATE_BREAKAWAY_FROM_JOB
        ctx.popen(command, creationflags=flags, **common)


def _autostart_macos(args: argparse.Namespace, ctx: Context, installation: Installation) -> int:
    """Switch "Open at Login": the user's LaunchAgent for the icon (takes effect at login)."""
    agent = tray.LaunchAgent(installation, home=ctx.home)
    autostart = tray.Autostart(agent, installation, platform=ctx.platform)
    try:
        if autostart.enabled() != (args.autostart == "on"):
            autostart.toggle()
    except OSError as exc:
        ctx.out(f"Polder could not change {agent.path}: {printable(str(exc))}")
        return EXIT_FAILED
    ctx.out(
        "The Polder icon opens at login."
        if args.autostart == "on"
        else "The Polder icon no longer opens at login."
    )
    return EXIT_OK


def cmd_tray(args: argparse.Namespace, ctx: Context) -> int:
    """Start the status icon in its own process, or switch its autostart (#236)."""
    if ctx.platform not in ICON_PLATFORMS:
        ctx.out("The status icon exists only on Windows and macOS for now.")
        return EXIT_FAILED
    installation = ctx.load()
    if args.autostart and ctx.platform == "darwin":
        return _autostart_macos(args, ctx, installation)
    if args.autostart:
        autostart = tray.Autostart(win_registry(), installation)
        if autostart.enabled() != (args.autostart == "on"):
            autostart.toggle()
        ctx.out(
            "The status icon starts with Windows."
            if args.autostart == "on"
            else "The status icon no longer starts with Windows."
        )
        return EXIT_OK
    spawn_icon(ctx, installation)
    ctx.out(_icon_where(ctx.platform))
    return EXIT_OK


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="polder", description="Start, stop, and check Polder on this computer."
    )
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def profile_option(p: argparse.ArgumentParser) -> None:
        p.add_argument(
            "--profile",
            default=None,
            metavar="ID",
            help="system profile (default: the one setup recorded for this computer, `auto`)",
        )

    start = sub.add_parser("start", help="start Polder in the background and open the browser")
    profile_option(start)
    start.add_argument("--no-browser", action="store_true", help="do not open the browser")
    start.add_argument(
        "--no-tray",
        action="store_true",
        help="(Windows and macOS bundle) do not show Polder's status icon",
    )
    start.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_START_TIMEOUT_S,
        metavar="SECONDS",
        help=f"how long to wait for the gateway (default {DEFAULT_START_TIMEOUT_S:.0f})",
    )
    start.add_argument("--only", default="", help="(developers) start only these services")
    start.add_argument("--skip", default="", help="(developers) do not start these services")
    start.add_argument("--config", default="", help="(developers) another service inventory")
    start.add_argument("--skip-build", action="store_true", help="(developers) no web build")
    start.set_defaults(handler=cmd_start)

    sub.add_parser("status", help="show what runs").set_defaults(handler=cmd_status)
    sub.add_parser("stop", help="stop Polder cleanly").set_defaults(handler=cmd_stop)
    index = sub.add_parser("index", help="index the documents")
    index.add_argument(
        "--retry-failed",
        action="store_true",
        help="also parse the files that failed before, for example after setting up OCR or "
        "LibreOffice (they are skipped otherwise until they change)",
    )
    index.set_defaults(handler=cmd_index)

    logs = sub.add_parser("logs", help="show the log")
    logs.add_argument("--follow", "-f", action="store_true", help="keep showing new lines")
    logs.add_argument("--lines", "-n", type=int, default=50, help="how many lines (default 50)")
    logs.set_defaults(handler=cmd_logs)

    check = sub.add_parser("doctor", help="check what Polder needs and how to fix it")
    profile_option(check)
    check.add_argument("--config", default="", help="(developers) another service inventory")
    check.add_argument(
        "--no-hardware", action="store_true", help="skip the hardware check of the profile"
    )
    check.set_defaults(handler=cmd_doctor)

    report = sub.add_parser(
        "diagnostics",
        help="print a redacted report for a bug report (never sent anywhere)",
        description=(
            "Print a redacted JSON report of this installation for a bug report. It goes to "
            "stdout or to --out and is never sent anywhere. Nothing is read from your documents, "
            "indices, databases, or models; the only network traffic is one GET per service to "
            "127.0.0.1."
        ),
    )
    report.add_argument("--markdown", action="store_true", help="a fenced block, ready to paste")
    report.add_argument("--out", default="", metavar="FILE", help="write the report to FILE")
    report.add_argument("--lines", type=int, default=None, metavar="N", help="log lines to show")
    report.add_argument("--no-logs", action="store_true", help="leave the log lines out")
    report.add_argument(
        "--verify", action="store_true", help="also hash the model files (slow; reads each file)"
    )
    report.set_defaults(handler=cmd_diagnostics)

    copy = sub.add_parser(
        "backup",
        help="copy your chats, settings, and project files to a new folder",
        description=(
            "Copy what Polder cannot make again to a new folder in FOLDER: chats, settings, "
            "configuration, the logo, and the files of projects. Not the models, the logs, the "
            "search index, or incognito chats. Polder may keep running. The backup is not "
            "encrypted, and nothing is sent anywhere."
        ),
    )
    copy.add_argument(
        "folder",
        metavar="FOLDER",
        help="a folder outside Polder and outside the folders it indexes, with its full path",
    )
    copy.set_defaults(handler=cmd_backup)

    link = sub.add_parser(
        "shortcut", help="(Windows) add Polder to the Start menu, so Windows search finds it"
    )
    link.add_argument("--remove", action="store_true", help="remove the Start menu shortcut")
    link.set_defaults(handler=cmd_shortcut)

    icon = sub.add_parser(
        "tray", help="(Windows, macOS) show Polder's status icon in the tray or the menu bar"
    )
    icon.add_argument(
        "--autostart",
        choices=("on", "off"),
        default="",
        help="start the icon when you sign in (on), or no longer (off); on macOS: Open at Login",
    )
    icon.set_defaults(handler=cmd_tray)
    return parser


def main(argv: Sequence[str] | None = None, ctx: Context | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8", errors="replace")
    args = build_parser().parse_args(argv)
    context = ctx or Context()
    shown = context.out
    context = replace(context, out=lambda text: shown(printable(text)))
    try:
        code: int = args.handler(args, context)
    except LauncherError as exc:
        print(f"polder: {exc}", file=sys.stderr, flush=True)
        return EXIT_FAILED
    except KeyboardInterrupt:
        return EXIT_FAILED
    return code


if __name__ == "__main__":
    raise SystemExit(main())
