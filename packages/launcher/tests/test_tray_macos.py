"""Tests for the macOS menu bar icon (#236): the shared logic, `polder tray`, `polder start`.

The platform-neutral parts (the menu, the LaunchAgent, the lock, the CLI branches) run on every
system; ``Context.platform`` and ``platform=`` arguments stand in for macOS. The AppKit layer is
tested on macOS only, in memory: images and menus are built and read back, but no status item is
created and nothing is shown. No process is started: every ``Popen`` is a fake.

uv run pytest packages/launcher/tests/test_tray_macos.py -q
"""

from __future__ import annotations

import json
import os
import plistlib
import shlex
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from polder_launcher import cli, tray
from polder_launcher.client import Supervisor, SupervisorState
from polder_launcher.layout import Installation
from polder_launcher.tray import Action, TrayState, TrayView, view_of

from .test_cli import FakeSupervisor, Recorder, _context, _preflight_run, _report, _svc

#: The real Popen, kept before any test swaps it (see conftest.py).
_REAL_POPEN = subprocess.Popen
#: A desktop session, so the icon tests do not depend on the machine that runs them.
_GUI = {"gui_session": lambda: True}

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX files and locks")
macos_only = pytest.mark.skipif(sys.platform != "darwin", reason="AppKit exists only on macOS")


def _installation(tmp_path: Path, *, bundle: bool = False) -> Installation:
    root = tmp_path / "Polder app"
    (root / "tools").mkdir(parents=True)
    (root / "tools" / "run-all.py").write_text("# stub\n", encoding="utf-8")
    if bundle:
        marker = {
            "version": 1,
            "os": sys.platform,
            "arch": "x86_64",
            "runtime": {"python": "runtime/python"},
        }
        (root / "bundle.json").write_text(json.dumps(marker), encoding="utf-8")
    return Installation(root=root, env={"POLDER_DATA_DIR": str(tmp_path / "data")})


@pytest.fixture
def installation(tmp_path: Path) -> Installation:
    return _installation(tmp_path)


class FakePopen:
    """Records each start; ``fail_for`` raises for a command that holds that word."""

    def __init__(self, fail_for: str = "") -> None:
        self.calls: list[tuple[list[str], dict[str, Any]]] = []
        self.waited = 0
        self.fail_for = fail_for
        self.pid = os.getpid()
        self.rc: int | None = None  # as run-all: None while it runs
        self.popen_seen: list[Any] = []  # what subprocess.Popen was at each start

    def __call__(self, command: list[str], **kwargs: Any) -> FakePopen:
        if self.fail_for and any(self.fail_for in part for part in command):
            raise OSError("no such file")
        self.calls.append((command, kwargs))
        self.popen_seen.append(subprocess.Popen)
        return self

    def wait(self, timeout: float | None = None) -> int:
        self.waited += 1
        return 0

    def communicate(self, timeout: float | None = None) -> tuple[bytes, None]:
        self.waited += 1
        self.returncode = 0
        return b"", None

    def poll(self) -> int | None:
        return self.rc

    def icon_calls(self) -> list[tuple[list[str], dict[str, Any]]]:
        return [call for call in self.calls if "polder_launcher.tray_macos" in call[0]]


# ---------------------------------------------------------------------------
# What the menu says on macOS
# ---------------------------------------------------------------------------


def test_the_autostart_item_reads_open_at_login_on_macos_only() -> None:
    assert tray.label(Action.AUTOSTART, "darwin") == "Open at Login"
    assert tray.label(Action.AUTOSTART, "win32") == "Start the tray with Windows"
    assert tray.label(Action.QUIT, "darwin") == "Quit"


def test_the_menu_starts_with_the_state_in_words_and_checks_autostart() -> None:
    view = view_of(Supervisor(SupervisorState.NONE), None)

    entries = tray.menu_entries(view, autostart_on=True, platform="darwin")

    header = entries[0]
    assert header is not None
    assert (header.title, header.action, header.enabled) == ("Polder: stopped", None, False)
    assert entries[1] is None
    items = [e for e in entries[2:] if e is not None]
    assert [e.action for e in items] == [a for a in tray.menu("darwin") if a is not None]
    assert Action.USE_THIS_FOLDER not in [e.action for e in items], "Windows only"
    assert [e.title for e in items if e.checked] == ["Open at Login"]
    assert {e.action for e in items if e.enabled} == set(view.enabled)
    unchecked = tray.menu_entries(view, autostart_on=False, platform="darwin")
    assert not any(e.checked for e in unchecked if e is not None)


# ---------------------------------------------------------------------------
# How the icon starts, and what it starts
# ---------------------------------------------------------------------------


def test_macos_runs_the_menu_bar_icon_with_the_installation_python(
    installation: Installation,
) -> None:
    assert tray.tray_command(installation, "darwin") == [
        installation.python,
        "-I",
        "-m",
        "polder_launcher.tray_macos",
    ]
    assert tray.tray_command(installation, "win32")[-1] == "polder_launcher.tray_win32"


def test_the_autostart_command_on_macos_is_a_shell_command_line(
    installation: Installation, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "executable", "/Applications/My Polder's/runtime/python/bin/python3")
    autostart = tray.Autostart(DictRegistry(), installation, platform="darwin")

    assert shlex.split(autostart.command()) == tray.tray_command(installation, "darwin")
    windows = tray.Autostart(DictRegistry(), installation, platform="win32")
    assert windows.command() == subprocess.list2cmdline(tray.tray_command(installation, "win32"))


class DictRegistry:
    def __init__(self) -> None:
        self.value: str | None = None

    def get(self) -> str | None:
        return self.value

    def set(self, command: str) -> None:
        self.value = command

    def delete(self) -> None:
        self.value = None


@pytest.mark.parametrize(
    ("action", "args"),
    [(Action.START, ["start", "--no-tray"]), (Action.STOP, ["stop"]), (Action.INDEX, ["index"])],
)
def test_actions_off_windows_run_in_a_session_of_their_own_and_are_waited_for(
    installation: Installation, action: Action, args: list[str]
) -> None:
    popen = FakePopen()
    actions = tray.TrayActions(installation, popen=popen, windows=False)

    actions.run(action, view_of(Supervisor(SupervisorState.NONE), None))

    [(command, kwargs)] = popen.calls
    assert command[1:4] == ["-I", "-m", "polder_launcher.cli"]
    assert command[4:] == args
    assert kwargs["start_new_session"] is True
    assert "creationflags" not in kwargs
    assert popen.waited == 1, "a finished action must not stay behind as a zombie"


def test_opening_a_file_on_macos_uses_open_with_an_absolute_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delattr(os, "startfile", raising=False)
    monkeypatch.chdir(tmp_path)
    calls: list[tuple[list[str], dict[str, Any]]] = []

    tray._start_file(Path("-a.log"), "darwin", lambda cmd, **kw: calls.append((cmd, kw)))

    [(command, kwargs)] = calls
    # -t: always the default text editor, whatever the file's name or contents.
    assert command == ["/usr/bin/open", "-t", str(tmp_path.absolute() / "-a.log")]
    assert kwargs["check"] is False
    assert kwargs["timeout"] > 0
    tray._start_file(Path("x.log"), "linux", lambda cmd, **kw: calls.append((cmd, kw)))
    assert len(calls) == 1, "nothing is opened on Linux yet"


# ---------------------------------------------------------------------------
# Open at Login: the LaunchAgent
# ---------------------------------------------------------------------------


def _agent(installation: Installation, home: Path) -> tray.LaunchAgent:
    return tray.LaunchAgent(installation, home=home)


def test_open_at_login_writes_a_launch_agent_and_removes_it_again(
    installation: Installation, tmp_path: Path
) -> None:
    home = tmp_path / "home"
    agent = _agent(installation, home)
    autostart = tray.Autostart(agent, installation, platform="darwin")
    assert not autostart.enabled()

    assert autostart.toggle() is True

    path = home / "Library" / "LaunchAgents" / "io.github.polder-ai.polder.tray.plist"
    assert agent.path == path
    data = plistlib.loads(path.read_bytes())
    assert data == {
        "Label": "io.github.polder-ai.polder.tray",
        "ProgramArguments": tray.tray_command(installation, "darwin"),
        "RunAtLoad": True,
        "LimitLoadToSessionType": "Aqua",
        "ProcessType": "Interactive",
        "EnvironmentVariables": {"POLDER_DATA_DIR": installation.env["POLDER_DATA_DIR"]},
    }
    assert "KeepAlive" not in data
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o644
    assert sorted(p.name for p in path.parent.iterdir()) == [path.name], "no temporary file"
    assert autostart.enabled()
    assert autostart.toggle() is False
    assert not path.exists()


def test_a_launch_agent_without_a_data_directory_sets_no_environment(tmp_path: Path) -> None:
    bare = Installation(root=tmp_path / "polder", env={})
    agent = _agent(bare, tmp_path / "home")

    agent.set(shlex.join(["/x/python3", "-I"]))

    assert "EnvironmentVariables" not in plistlib.loads(agent.path.read_bytes())
    assert agent.get() == "/x/python3 -I"


@pytest.mark.parametrize(
    "content",
    [
        pytest.param({"ProgramArguments": ["/other/python3"]}, id="another-installation"),
        pytest.param({"EnvironmentVariables": {"POLDER_DATA_DIR": "/elsewhere"}}, id="other-data"),
        pytest.param({"Label": "com.example.other"}, id="another-label"),
        pytest.param(b"not a plist", id="garbage"),
        pytest.param(b"<?xml" + b" " * (tray.LAUNCH_AGENT_MAX_BYTES + 1), id="too-large"),
    ],
)
def test_an_agent_that_is_not_this_installations_is_not_shown_as_on(
    installation: Installation, tmp_path: Path, content: dict[str, Any] | bytes
) -> None:
    agent = _agent(installation, tmp_path / "home")
    autostart = tray.Autostart(agent, installation, platform="darwin")
    autostart.toggle()
    if isinstance(content, bytes):
        agent.path.write_bytes(content)
    else:
        data = {**plistlib.loads(agent.path.read_bytes()), **content}
        agent.path.write_bytes(plistlib.dumps(data))

    assert not autostart.enabled()
    assert autostart.toggle() is True, "switching on points it at this installation"
    assert autostart.enabled()


@posix_only
def test_open_at_login_never_writes_through_a_symbolic_link(
    installation: Installation, tmp_path: Path
) -> None:
    agent = _agent(installation, tmp_path / "home")
    target = tmp_path / "elsewhere.plist"
    target.write_bytes(b"untouched")
    agent.path.parent.mkdir(parents=True)
    agent.path.symlink_to(target)
    autostart = tray.Autostart(agent, installation, platform="darwin")

    assert agent.get() is None
    with pytest.raises(OSError, match="symbolic link"):
        autostart.toggle()
    with pytest.raises(OSError, match="symbolic link"):
        agent.delete()
    assert target.read_bytes() == b"untouched"
    assert agent.path.is_symlink()


# ---------------------------------------------------------------------------
# One icon per user and installation
# ---------------------------------------------------------------------------


def test_the_lock_lies_next_to_the_run_file(installation: Installation) -> None:
    assert tray.lock_path(installation) == installation.run_file.with_name("tray.lock")


@posix_only
def test_only_one_icon_holds_the_lock_until_it_ends(tmp_path: Path) -> None:
    path = tmp_path / "data" / "tray.lock"
    first = tray.hold_instance_lock(path)
    assert first is not None
    try:
        assert tray.hold_instance_lock(path) is None, "a second icon must end"
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    finally:
        os.close(first)
    again = tray.hold_instance_lock(path)
    assert again is not None, "the lock goes with the icon that held it"
    os.close(again)


@posix_only
def test_the_lock_is_not_opened_through_a_symbolic_link(tmp_path: Path) -> None:
    target = tmp_path / "elsewhere"
    target.write_text("", encoding="utf-8")
    link = tmp_path / "tray.lock"
    link.symlink_to(target)

    with pytest.raises(OSError, match="symbolic links"):  # ELOOP: O_NOFOLLOW refuses the link
        tray.hold_instance_lock(link)


# ---------------------------------------------------------------------------
# `polder tray` on macOS
# ---------------------------------------------------------------------------


def test_polder_tray_on_macos_starts_the_icon_in_a_session_of_its_own(
    installation: Installation,
) -> None:
    popen, said = FakePopen(), Recorder()
    ctx = _context(installation, said, popen=popen, platform="darwin")

    assert cli.main(["tray"], ctx) == cli.EXIT_OK

    [(command, kwargs)] = popen.calls
    assert command == tray.tray_command(installation, "darwin")
    assert kwargs["start_new_session"] is True
    assert "creationflags" not in kwargs
    for stream in ("stdin", "stdout", "stderr"):
        assert kwargs[stream] is subprocess.DEVNULL
    assert kwargs["env"] is installation.env
    assert said.lines == ["The Polder icon is in the menu bar."]


def test_polder_tray_is_refused_on_linux(installation: Installation) -> None:
    popen, said = FakePopen(), Recorder()
    ctx = _context(installation, said, popen=popen, platform="linux")

    assert cli.main(["tray"], ctx) == cli.EXIT_FAILED
    assert popen.calls == []
    assert "Windows and macOS" in said.text


def test_polder_tray_autostart_on_macos_switches_open_at_login(
    installation: Installation, tmp_path: Path
) -> None:
    home, said = tmp_path / "home", Recorder()
    ctx = _context(installation, said, popen=FakePopen(), platform="darwin", home=home)
    agent = tray.LaunchAgent(installation, home=home)

    assert cli.main(["tray", "--autostart", "on"], ctx) == cli.EXIT_OK
    assert agent.path.is_file()
    assert cli.main(["tray", "--autostart", "on"], ctx) == cli.EXIT_OK  # stays on
    assert agent.path.is_file()
    assert cli.main(["tray", "--autostart", "off"], ctx) == cli.EXIT_OK
    assert not agent.path.exists()
    assert said.lines == [
        "The Polder icon opens at login.",
        "The Polder icon opens at login.",
        "The Polder icon no longer opens at login.",
    ]


@posix_only
def test_polder_tray_autostart_says_why_it_cannot_write(
    installation: Installation, tmp_path: Path
) -> None:
    home, said = tmp_path / "home", Recorder()
    agent = tray.LaunchAgent(installation, home=home)
    agent.path.parent.mkdir(parents=True)
    agent.path.symlink_to(tmp_path / "elsewhere.plist")
    ctx = _context(installation, said, popen=FakePopen(), platform="darwin", home=home)

    assert cli.main(["tray", "--autostart", "on"], ctx) == cli.EXIT_FAILED
    assert "symbolic link" in said.text
    assert not (tmp_path / "elsewhere.plist").exists()


# ---------------------------------------------------------------------------
# `polder start` shows the icon on a macOS bundle
# ---------------------------------------------------------------------------


def _start(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    argv: list[str],
    *,
    bundle: bool = True,
    platform: str = "darwin",
    ready: int = cli.EXIT_OK,
    exited: int | None = None,
    gui: bool = True,
    popen: FakePopen | None = None,
) -> tuple[int, FakePopen, Recorder]:
    """A start up to run-all's detached start; ``ready`` is what the wait for it returns, and
    ``exited`` run-all's exit code after it (None: it still runs)."""
    installation = _installation(tmp_path, bundle=bundle)
    if bundle:
        assert installation.bundle.is_bundle
        assert not installation.bundle.problem
    popen = popen or FakePopen()
    said = Recorder()
    run, _calls = _preflight_run(_report(_svc("api", 3000)))

    def wait(*args: Any, **kwargs: Any) -> int:
        popen.rc = exited
        return ready

    monkeypatch.setattr(cli, "_prepare_packaged_install", lambda ctx, inst: True)
    monkeypatch.setattr(cli, "_wait_until_ready", wait)
    ctx = _context(
        installation, said, run=run, popen=popen, platform=platform, gui_session=lambda: gui
    )
    return cli.main(argv, ctx), popen, said


def test_a_successful_start_of_a_macos_bundle_shows_the_icon(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    code, popen, said = _start(tmp_path, monkeypatch, ["start", "--no-browser"])

    assert code == cli.EXIT_OK
    [(command, kwargs)] = popen.icon_calls()
    assert command[-2:] == ["-m", "polder_launcher.tray_macos"]
    assert kwargs["start_new_session"] is True
    assert popen.calls[-1][0] == command, "the icon comes after run-all"
    assert said.lines[-1] == "The Polder icon is in the menu bar."


@pytest.mark.parametrize(
    ("argv", "options"),
    [
        pytest.param(["start", "--no-tray"], {}, id="no-tray"),
        pytest.param(["start"], {"bundle": False}, id="checkout"),
        pytest.param(["start"], {"platform": "linux"}, id="linux"),
        pytest.param(["start"], {"ready": cli.EXIT_FAILED, "exited": 1}, id="run-all-ended"),
        pytest.param(["start"], {"ready": cli.EXIT_NOT_RUNNING, "exited": 3}, id="port-taken"),
        pytest.param(["start"], {"gui": False}, id="no-desktop-session"),
    ],
)
def test_no_icon_unless_a_start_of_a_macos_bundle_leaves_polder_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, argv: list[str], options: dict[str, Any]
) -> None:
    _code, popen, said = _start(tmp_path, monkeypatch, [*argv, "--no-browser"], **options)

    assert popen.icon_calls() == []
    assert not any(call for call in popen.calls if "polder_launcher.tray_win32" in call[0])
    assert "menu bar" not in said.text


@pytest.mark.parametrize("code", [cli.EXIT_FAILED, cli.EXIT_NOT_RUNNING])
def test_a_slow_or_partly_failed_start_still_shows_the_icon_while_run_all_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    # A timeout, or a service that could not start: Polder runs on, and the icon shows how.
    result, popen, said = _start(tmp_path, monkeypatch, ["start", "--no-browser"], ready=code)

    assert result == code, "the start still reports what went wrong"
    assert len(popen.icon_calls()) == 1
    assert said.lines[-1] == "The Polder icon is in the menu bar."


def test_the_icon_starts_with_popen_swapped_for_a_refusing_stub(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # conftest.py: while spawn_icon runs, a fake that hands on to subprocess.Popen is refused.
    _code, popen, _said = _start(tmp_path, monkeypatch, ["start", "--no-browser"])

    assert popen.popen_seen[0] is _REAL_POPEN, "run-all's start is not guarded"
    assert popen.popen_seen[-1] is not _REAL_POPEN, "the icon's start is"
    with pytest.raises(RuntimeError, match="real process for the status icon"):
        popen.popen_seen[-1](["true"])


def test_an_icon_that_cannot_start_never_fails_the_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    popen = FakePopen(fail_for="polder_launcher.tray_macos")

    code, _popen, said = _start(tmp_path, monkeypatch, ["start", "--no-browser"], popen=popen)

    assert code == cli.EXIT_OK
    assert "the Polder icon could not be started (no such file); Polder runs without it" in (
        said.text
    )


def test_a_second_start_while_polder_runs_brings_the_icon_back(tmp_path: Path) -> None:
    installation = _installation(tmp_path, bundle=True)
    supervisor = FakeSupervisor(installation.run_file)
    try:
        popen, said = FakePopen(), Recorder()
        ctx = _context(installation, said, popen=popen, platform="darwin", **_GUI)

        assert cli.main(["start", "--no-browser"], ctx) == cli.EXIT_OK
    finally:
        supervisor.close()
    assert "Polder already runs" in said.text
    assert len(popen.icon_calls()) == 1
    with_no_tray = FakePopen()
    supervisor = FakeSupervisor(installation.run_file)
    try:
        ctx = _context(installation, Recorder(), popen=with_no_tray, platform="darwin", **_GUI)
        assert cli.main(["start", "--no-browser", "--no-tray"], ctx) == cli.EXIT_OK
    finally:
        supervisor.close()
    assert with_no_tray.calls == []


def test_the_test_suite_guards_against_a_real_icon() -> None:
    # conftest.py wraps cli.spawn_icon so that the real Popen is refused. Checked without
    # calling it: were the guard gone, a call with the real Popen would show a real icon.
    assert cli.spawn_icon.__qualname__.endswith("guarded")
    assert tray.LaunchAgent.set.__qualname__.endswith("guarded")
    assert tray.LaunchAgent.delete.__qualname__.endswith("guarded")


# ---------------------------------------------------------------------------
# The AppKit layer (macOS only; built in memory, never shown)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(sys.platform == "darwin", reason="tested where AppKit is missing")
def test_the_appkit_layer_is_refused_off_macos() -> None:
    with pytest.raises(ImportError, match="only on macOS"):
        import polder_launcher.tray_macos  # noqa: F401


@macos_only
@pytest.mark.parametrize("state", list(TrayState))
def test_each_state_is_a_template_image_with_1x_and_2x_pixels(state: TrayState) -> None:
    import ctypes

    from polder_launcher import tray_macos as m

    with m.AutoreleasePool():
        image = m.template_image(state)
        try:
            assert m.send(image, "isTemplate", restype=ctypes.c_bool)
            reps = m.send(image, "representations")
            assert m.send(reps, "count", restype=ctypes.c_ulong) == 2
            m.send(image, "setAccessibilityDescription:", m.nsstring("Polder: x"), restype=None)
            assert m.text_of(m.send(image, "accessibilityDescription")) == "Polder: x"
        finally:
            m.send(image, "release", restype=None)


@macos_only
def test_the_menu_is_filled_with_the_entries_of_the_view() -> None:
    import ctypes

    from polder_launcher import tray_macos as m

    view = tray._view(TrayState.RUNNING, "3 services", "http://127.0.0.1:3000/", Action.STOP)
    entries = tray.menu_entries(view, autostart_on=True, platform="darwin")
    with m.AutoreleasePool():
        target = m.send(m.send(m.target_class(), "alloc"), "init")
        menu = m.new_menu(target)
        try:
            m.fill_menu(menu, entries, target)
            assert not m.send(menu, "autoenablesItems", restype=ctypes.c_bool)
            assert m.send(menu, "numberOfItems", restype=ctypes.c_long) == len(entries)
            for line, entry in enumerate(entries):
                item = m.send(menu, "itemAtIndex:", line, argtypes=[ctypes.c_long])
                if entry is None:
                    assert m.send(item, "isSeparatorItem", restype=ctypes.c_bool)
                    continue
                assert m.text_of(m.send(item, "title")) == entry.title
                assert m.send(item, "isEnabled", restype=ctypes.c_bool) is entry.enabled
                state = m.send(item, "state", restype=ctypes.c_long)
                assert state == (m.CONTROL_STATE_ON if entry.checked else m.CONTROL_STATE_OFF)
                assert m.send(item, "tag", restype=ctypes.c_long) == line + 1
            # Filled again as it opens: the old items go.
            m.fill_menu(menu, entries[:3], target)
            assert m.send(menu, "numberOfItems", restype=ctypes.c_long) == 3
        finally:
            m.send(menu, "release", restype=None)
            m.send(target, "release", restype=None)


class FakeActions:
    def __init__(self) -> None:
        self.cli_calls: list[tuple[str, ...]] = []
        self.ran: list[Action] = []

    def cli(self, *args: str, **kwargs: Any) -> None:
        self.cli_calls.append(args)

    def run(self, action: Action, view: TrayView) -> None:
        self.ran.append(action)


def _icon(installation: Installation, answer: Any = None, **kwargs: Any) -> Any:
    from polder_launcher import tray_macos as m

    # Never the real LaunchAgent: no test reads or writes the user's ~/Library/LaunchAgents.
    kwargs.setdefault("autostart", tray.Autostart(DictRegistry(), installation, platform="darwin"))
    icon = m.StatusIcon(
        installation,
        actions=FakeActions(),  # type: ignore[arg-type]
        ask=lambda: answer,
        **kwargs,
    )
    icon.quits = 0

    def quit_() -> None:
        icon.quits += 1

    icon.quit = quit_  # never the real one: no run loop runs here
    return icon


@macos_only
@pytest.mark.parametrize(
    ("answer", "stops", "quits"),
    [("STOP", [("stop",)], 1), ("KEEP", [], 1), ("CANCEL", [], 0)],
)
def test_quit_while_polder_runs_asks_whether_polder_stops_too(
    installation: Installation, answer: str, stops: list[tuple[str, ...]], quits: int
) -> None:
    from polder_launcher import tray_macos as m

    icon = _icon(installation, m.QuitAnswer[answer])
    running = view_of(Supervisor(SupervisorState.NONE), None)
    running = TrayView(TrayState.RUNNING, "", "", running.enabled)

    icon.choose(Action.QUIT, running)

    assert icon.actions.cli_calls == stops
    assert icon.quits == quits


@macos_only
def test_quit_while_polder_is_stopped_asks_nothing(installation: Installation) -> None:
    icon = _icon(installation, answer=None)

    icon.choose(Action.QUIT, view_of(Supervisor(SupervisorState.NONE), None))

    assert icon.quits == 1
    assert icon.actions.cli_calls == []


@macos_only
def test_open_at_login_that_fails_is_shown_not_raised(installation: Installation) -> None:
    class Refusing(DictRegistry):
        def set(self, command: str) -> None:
            raise OSError("a symbolic link")

    shown: list[tuple[str, str]] = []
    autostart = tray.Autostart(Refusing(), installation, platform="darwin")
    icon = _icon(installation, autostart=autostart, show_error=lambda m, d: shown.append((m, d)))

    icon.choose(Action.AUTOSTART, icon.view)

    assert shown == [("Polder could not change Open at Login.", "a symbolic link")]


@macos_only
def test_a_menu_item_reaches_its_action_by_its_tag(installation: Installation) -> None:
    import ctypes

    from polder_launcher import tray_macos as m

    icon = _icon(installation)
    chosen: list[Action] = []
    icon.choose = lambda action, view: chosen.append(action)
    view = view_of(Supervisor(SupervisorState.NONE), None)
    icon.view = view
    entries = icon.entries()
    line = next(i for i, e in enumerate(entries) if e is not None and e.action is Action.START)
    with m.AutoreleasePool():
        item = m.send(m.send(m.cls("NSMenuItem"), "alloc"), "init")
        m.send(item, "setTag:", line + 1, restype=None, argtypes=[ctypes.c_long])
        icon.chosen(item)
        m.send(item, "setTag:", 1, restype=None, argtypes=[ctypes.c_long])  # the header
        icon.chosen(item)
        m.send(item, "release", restype=None)

    assert chosen == [Action.START]


@macos_only
def test_a_poll_that_fails_shows_a_problem_instead_of_freezing(
    installation: Installation, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_args: Any) -> TrayView:
        raise RuntimeError("boom")

    monkeypatch.setattr(tray, "poll", broken)
    icon = _icon(installation)

    assert icon.poll_once() is True
    assert icon.view.state is TrayState.PROBLEM
    assert "RuntimeError" in icon.view.tooltip
    assert icon.poll_once() is False, "the same view twice is no change"


# ---------------------------------------------------------------------------
# Review follow-ups (security and correctness)
# ---------------------------------------------------------------------------


def test_text_from_the_supervisor_loses_control_and_format_characters() -> None:
    # S2: an escape sequence, a line break, or a right-to-left override in a service name.
    sneaky = "re‮rank\x1b[31m\nx​"
    body = {
        "supervisor": {"state": "running"},
        "mode": "running",
        "gateway_url": "http://127.0.0.1:3000/",
        "services": [{"name": sneaky, "state": "stays down", "health": "down"}],
    }
    view = view_of(Supervisor(SupervisorState.RUNNING, _run_info()), body)

    assert view.tooltip == "Polder: problem (down: rerank[31mx)"
    assert view.detail == "down: rerank[31mx", "the view itself holds only shown text"
    assert TrayView(TrayState.PROBLEM, "a\x07b⁦c").tooltip == "Polder: problem (abc)"
    import unicodedata

    assert not any(unicodedata.category(ch) in ("Cc", "Cf") for ch in view.tooltip)


def _run_info() -> Any:
    from polder_sdk.runfile import RunInfo

    return RunInfo(pid=4242, port=50123, token="t" * 32, gateway_url="http://127.0.0.1:3000/")


@posix_only
def test_show_the_log_never_opens_a_symbolic_link(
    installation: Installation, tmp_path: Path
) -> None:
    # S1: a link in the log folder, newer than the real log, pointing anywhere.
    opened: list[Path] = []
    actions = tray.TrayActions(installation, popen=FakePopen(), open_file=opened.append)
    installation.log_dir.mkdir(parents=True)
    real = installation.log_dir / "run-all-1.log"
    real.write_text("a\n", encoding="utf-8")
    os.utime(real, (1, 1))
    elsewhere = tmp_path / "elsewhere.command"
    elsewhere.write_text("#!/bin/sh\n", encoding="utf-8")
    (installation.log_dir / "run-all-2.log").symlink_to(elsewhere)

    assert actions.show_log() == real
    assert opened == [real]


@posix_only
def test_the_doctor_report_is_owner_only_and_never_written_through_a_link(
    installation: Installation, tmp_path: Path
) -> None:
    # S1: the report is a new file of mode 0600; a link in its place is refused.
    opened: list[Path] = []
    actions = tray.TrayActions(installation, popen=FakePopen(), open_file=opened.append)

    report = actions.doctor()

    assert stat.S_IMODE(report.stat().st_mode) == 0o600
    report.unlink()
    target = tmp_path / "elsewhere.txt"
    target.write_text("untouched", encoding="utf-8")
    report.symlink_to(target)
    with pytest.raises(OSError, match="symbolic links"):
        actions.doctor()
    assert target.read_text(encoding="utf-8") == "untouched"
    assert opened == [report]


def test_a_doctor_that_hangs_is_killed_and_reaped(installation: Installation) -> None:
    # C6: after kill, collect what is left (and so wait), so no zombie stays behind.
    class Hanging(FakePopen):
        def __init__(self) -> None:
            super().__init__()
            self.events: list[str] = []

        def communicate(self, timeout: float | None = None) -> tuple[bytes, None]:
            self.events.append(f"communicate({timeout})")
            if timeout is not None:
                raise subprocess.TimeoutExpired(["doctor"], timeout)
            self.returncode = -9
            return b"", None

        def kill(self) -> None:
            self.events.append("kill")

    popen = Hanging()
    tray.TrayActions(installation, popen=popen, open_file=lambda _p: None).doctor()

    assert popen.events == [
        f"communicate({tray.DOCTOR_TIMEOUT_S})",
        "kill",
        "communicate(None)",
    ]


def test_without_macos_there_is_nothing_to_check_for_a_desktop_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    assert tray.gui_session() is True


@macos_only
def test_the_desktop_session_check_answers_without_failing() -> None:
    # S3: CGSessionCopyCurrentDictionary; the answer depends on how the tests run.
    assert isinstance(tray.gui_session(), bool)


@macos_only
def test_the_icon_ends_quietly_without_a_desktop_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from polder_launcher import tray_macos as m

    def never(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("nothing may happen without a desktop session")

    monkeypatch.setattr(m.signal, "signal", lambda *_args: None)
    monkeypatch.setattr(tray, "gui_session", lambda: False)
    for name in ("load_installation", "alert", "accessory"):
        monkeypatch.setattr(m, name, never)
    monkeypatch.setattr(tray, "hold_instance_lock", never)

    assert m.main() == 0


@macos_only
def test_an_early_error_is_shown_as_an_accessory_without_a_dock_icon(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # C8: the activation policy is set before the first alert.
    from polder_launcher import tray_macos as m
    from polder_launcher.layout import LauncherError

    order: list[str] = []

    def broken() -> Installation:
        raise LauncherError("no installation")

    monkeypatch.setattr(m.signal, "signal", lambda *_args: None)
    monkeypatch.setattr(tray, "gui_session", lambda: True)
    monkeypatch.setattr(m, "load_installation", broken)
    monkeypatch.setattr(m, "accessory", lambda: order.append("accessory"))
    monkeypatch.setattr(m, "alert", lambda *args, **kwargs: order.append(f"alert: {args[1]}"))

    assert m.main() == 1
    assert order == ["accessory", "alert: no installation"]


@macos_only
def test_a_failed_poll_keeps_open_at_login_and_the_other_status_free_items(
    installation: Installation, monkeypatch: pytest.MonkeyPatch
) -> None:
    # C4
    def broken(*_args: Any) -> TrayView:
        raise RuntimeError("boom")

    monkeypatch.setattr(tray, "poll", broken)
    icon = _icon(installation)

    icon.poll_once()

    assert icon.view.enabled == frozenset(
        {Action.LOGS, Action.DOCTOR, Action.DIAGNOSTICS, Action.AUTOSTART, Action.QUIT}
    )


@macos_only
def test_stop_polder_that_cannot_start_says_so_and_still_quits(
    installation: Installation,
) -> None:
    # C5: the user always sees an answer.
    from polder_launcher import tray_macos as m

    shown: list[tuple[str, str]] = []
    icon = _icon(installation, m.QuitAnswer.STOP, show_error=lambda a, b: shown.append((a, b)))

    def refuse(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("no such file")

    icon.actions.cli = refuse
    icon.choose(Action.QUIT, TrayView(TrayState.RUNNING))

    [(message, detail)] = shown
    assert message == "Polder could not be stopped."
    assert "no such file" in detail
    assert installation.polder_command("stop") in detail
    assert icon.quits == 1


@macos_only
def test_the_icon_tests_never_read_the_real_launch_agents_folder(
    installation: Installation, monkeypatch: pytest.MonkeyPatch
) -> None:
    # C3
    def never(self: tray.LaunchAgent) -> str | None:
        raise AssertionError("a test read ~/Library/LaunchAgents")

    monkeypatch.setattr(tray.LaunchAgent, "get", never)
    icon = _icon(installation)

    assert icon.entries()[0] is not None


@macos_only
def test_text_that_utf8_cannot_hold_still_makes_a_string() -> None:
    # S2: a lone surrogate (as from a badly decoded name) must not raise.
    from polder_launcher import tray_macos as m

    with m.AutoreleasePool():
        assert m.text_of(m.nsstring("a\udc80b")) == "a?b"


@macos_only
def test_a_menu_line_that_fails_leaves_the_others(monkeypatch: pytest.MonkeyPatch) -> None:
    # S2: one bad title must not leave an empty menu; Quit stays.
    import ctypes

    from polder_launcher import tray_macos as m

    real = m.nsstring

    def picky(text: str) -> int:
        if text == "Run doctor":
            raise OSError("AppKit could not make a string")
        return real(text)

    monkeypatch.setattr(m, "nsstring", picky)
    view = view_of(Supervisor(SupervisorState.NONE), None)
    entries = tray.menu_entries(view, autostart_on=False, platform="darwin")
    with m.AutoreleasePool():
        target = m.send(m.send(m.target_class(), "alloc"), "init")
        menu = m.new_menu(target)
        try:
            m.fill_menu(menu, entries, target)
            count = m.send(menu, "numberOfItems", restype=ctypes.c_long)
            titles = [
                m.text_of(
                    m.send(m.send(menu, "itemAtIndex:", i, argtypes=[ctypes.c_long]), "title")
                )
                for i in range(count)
            ]
        finally:
            m.send(menu, "release", restype=None)
            m.send(target, "release", restype=None)

    assert count == len(entries) - 1
    assert "Run doctor" not in titles
    assert titles[-1] == "Quit"
