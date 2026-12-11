"""Tests for the Windows tray icon (#236): the state mapping, the icon badge, the menu actions.

No supervisor, browser, editor, or registry is touched: the control channel's answer is given,
and every effect goes through a recording fake. The Win32 layer is only loaded on Windows, where
a test builds a real icon in memory (never shown) and checks the structure Windows reads.

uv run pytest packages/launcher/tests/test_tray.py -q
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from polder_launcher import cli, tray
from polder_launcher.client import ChannelError, ControlClient, Supervisor, SupervisorState
from polder_launcher.layout import Installation
from polder_launcher.tray import Action, TrayState, view_of
from polder_sdk.runfile import RunInfo

URL = "http://127.0.0.1:8080/"


def _info() -> RunInfo:
    return RunInfo(pid=4242, port=50123, token="t" * 32, gateway_url=URL)


def _running() -> Supervisor:
    return Supervisor(SupervisorState.RUNNING, _info())


def _service(name: str, state: str = "running", health: str = "ok") -> dict[str, Any]:
    return {"name": name, "state": state, "health": health}


def _body(*services: dict[str, Any], **extra: Any) -> dict[str, Any]:
    return {
        "supervisor": {"state": "running"},
        "mode": "running",
        "gateway_url": URL,
        "services": list(services),
        **extra,
    }


@pytest.fixture
def installation(tmp_path: Path) -> Installation:
    root = tmp_path / "polder"
    (root / "tools").mkdir(parents=True)
    (root / "tools" / "run-all.py").write_text("# stub\n", encoding="utf-8")
    return Installation(root=root, env={"POLDER_DATA_DIR": str(tmp_path / "data")})


# ---------------------------------------------------------------------------
# State mapping
# ---------------------------------------------------------------------------


def test_no_run_file_is_stopped_and_offers_start() -> None:
    view = view_of(Supervisor(SupervisorState.NONE), None)
    assert view.state is TrayState.STOPPED
    assert view.tooltip == "Polder: stopped"
    assert Action.START in view.enabled
    assert not {Action.STOP, Action.INDEX, Action.OPEN} & view.enabled
    assert {Action.LOGS, Action.DOCTOR, Action.QUIT, Action.AUTOSTART} <= view.enabled


def test_a_stale_run_file_is_stopped_too() -> None:
    assert view_of(Supervisor(SupervisorState.STALE, _info()), None).state is TrayState.STOPPED


def test_an_unsafe_run_file_is_a_problem_without_start_or_stop() -> None:
    view = view_of(Supervisor(SupervisorState.UNSAFE, problem="owner"), None)
    assert view.state is TrayState.PROBLEM
    assert not {Action.START, Action.STOP} & view.enabled


def test_all_services_answer_is_running_with_a_count() -> None:
    view = view_of(_running(), _body(*(_service(f"s{i}") for i in range(10))))
    assert view.state is TrayState.RUNNING
    assert view.tooltip == "Polder: running (10 services)"
    assert {Action.OPEN, Action.STOP, Action.INDEX} <= view.enabled
    assert Action.START not in view.enabled
    assert view.gateway_url == URL


def test_a_service_that_does_not_answer_yet_is_starting() -> None:
    view = view_of(_running(), _body(_service("gateway"), _service("llm", health="down")))
    assert view.state is TrayState.STARTING
    assert view.tooltip == "Polder: starting (1 of 2 services answer)"
    assert Action.INDEX not in view.enabled


def test_a_service_that_stays_down_is_a_problem_named_in_the_tooltip() -> None:
    view = view_of(_running(), _body(_service("gateway"), _service("rerank", "stays down", "down")))
    assert view.state is TrayState.PROBLEM
    assert "rerank" in view.tooltip
    assert Action.STOP in view.enabled


def test_setup_mode_is_a_problem_until_setup_is_finished() -> None:
    view = view_of(_running(), _body(_service("gateway"), mode="setup"))
    assert view.state is TrayState.PROBLEM
    assert "setup" in view.tooltip
    assert Action.OPEN in view.enabled


def test_a_stopping_supervisor_is_stopping_without_stop() -> None:
    body = _body(_service("gateway"))
    body["supervisor"] = {"state": "stopping"}
    view = view_of(_running(), body)
    assert view.state is TrayState.STOPPING
    assert Action.STOP not in view.enabled


def test_a_supervisor_that_does_not_answer_is_a_problem() -> None:
    view = view_of(_running(), None)
    assert view.state is TrayState.PROBLEM
    assert Action.STOP in view.enabled


def test_a_gateway_url_off_loopback_is_never_opened() -> None:
    view = view_of(_running(), {**_body(_service("gateway")), "gateway_url": "http://192.0.2.1/"})
    assert view.gateway_url == ""
    assert Action.OPEN not in view.enabled


def test_the_tooltip_fits_windows_limit() -> None:
    names = [_service(f"a-very-long-service-name-{i}", "stays down", "down") for i in range(9)]
    assert len(view_of(_running(), _body(*names)).tooltip) <= tray.TOOLTIP_MAX


def test_poll_reads_the_status_through_the_control_client(
    installation: Installation, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ControlClient, "status", lambda self: (200, _body(_service("gateway"))))
    view = tray.poll(installation, lambda _path: _running())
    assert view.state is TrayState.RUNNING


def test_poll_survives_a_supervisor_that_does_not_answer(
    installation: Installation, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(self: ControlClient) -> tuple[int, dict[str, Any]]:
        raise ChannelError("no answer")

    monkeypatch.setattr(ControlClient, "status", fail)
    assert tray.poll(installation, lambda _path: _running()).state is TrayState.PROBLEM


# ---------------------------------------------------------------------------
# The icon
# ---------------------------------------------------------------------------


def _pixel(pixels: bytearray, size: int, x: int, y: int) -> bytes:
    i = (y * size + x) * 4
    return bytes(pixels[i : i + 4])


@pytest.mark.parametrize(
    ("state", "bgra"),
    [
        (TrayState.RUNNING, bytes((0x43, 0xA0, 0x2E, 255))),
        (TrayState.STARTING, bytes((0x10, 0x9B, 0xE0, 255))),
        (TrayState.PROBLEM, bytes((0x2D, 0x31, 0xD0, 255))),
    ],
)
def test_each_active_state_puts_its_dot_in_the_lower_right(state: TrayState, bgra: bytes) -> None:
    size = 32
    base = tray.default_mark(size)
    icon = tray.decorate(base, size, state)
    radius = size * 5 // 16
    centre = size - radius - 1
    assert _pixel(icon, size, centre, centre) == bgra
    assert _pixel(icon, size, 4, 4) == _pixel(base, size, 4, 4)  # the logo stays elsewhere


def test_stopped_greys_the_logo_out_without_a_dot() -> None:
    size = 16
    base = tray.default_mark(size)
    icon = tray.decorate(base, size, TrayState.STOPPED)
    b, g, r, a = _pixel(icon, size, 8, 8)
    assert b == g == r
    assert 0 < a < 255
    assert _pixel(base, size, 8, 8) != _pixel(icon, size, 8, 8)


@pytest.mark.parametrize("size", [20, 24, 40])
@pytest.mark.parametrize("state", [TrayState.RUNNING, TrayState.STOPPED])
def test_decorate_handles_the_sizes_of_a_scaled_screen(size: int, state: TrayState) -> None:
    base = tray.default_mark(size)
    icon = tray.decorate(base, size, state)
    assert len(icon) == size * size * 4
    assert icon != base
    if state is TrayState.RUNNING:
        radius = max(2, size * 5 // 16)
        centre = size - radius - 1
        assert _pixel(icon, size, centre, centre) == bytes((0x43, 0xA0, 0x2E, 255))
        assert _pixel(icon, size, size - 1, size - 1)[3] in (0, 255)  # inside the base, no overrun


def test_every_state_has_a_distinct_icon() -> None:
    size = 16
    base = tray.default_mark(size)
    icons = {bytes(tray.decorate(base, size, state)) for state in TrayState}
    assert len(icons) == len(TrayState) - 1  # starting and stopping share the amber dot


# ---------------------------------------------------------------------------
# Actions
# ---------------------------------------------------------------------------


class FakePopen:
    def __init__(self) -> None:
        self.calls: list[tuple[list[str], dict[str, Any]]] = []

    def __call__(self, command: list[str], **kwargs: Any) -> FakePopen:
        self.calls.append((command, kwargs))
        stdout = kwargs.get("stdout")
        if hasattr(stdout, "write"):
            stdout.write("Polder doctor: all fine\n")
        return self

    def wait(self, timeout: float | None = None) -> int:
        return 0


def _actions(installation: Installation) -> tuple[tray.TrayActions, FakePopen, list[Any]]:
    popen, seen = FakePopen(), []
    actions = tray.TrayActions(
        installation,
        popen=popen,
        open_browser=lambda url: seen.append(url) or True,
        open_file=seen.append,
        windows=True,
    )
    return actions, popen, seen


@pytest.mark.parametrize("action", [Action.START, Action.STOP, Action.INDEX])
def test_start_stop_and_index_run_the_polder_command_without_a_window(
    installation: Installation, action: Action
) -> None:
    actions, popen, _seen = _actions(installation)
    actions.run(action, view_of(_running(), _body()))
    [(command, kwargs)] = popen.calls
    assert command[1:4] == ["-I", "-m", "polder_launcher.cli"]
    assert command[-1] == action.name.lower()
    assert kwargs["creationflags"] == tray.CREATE_NO_WINDOW
    assert kwargs["env"] is installation.env


def test_open_opens_the_loopback_address(installation: Installation) -> None:
    actions, popen, seen = _actions(installation)
    actions.run(Action.OPEN, view_of(_running(), _body(_service("gateway"))))
    assert seen == [URL]
    assert popen.calls == []


def test_show_the_log_opens_the_newest_log(installation: Installation) -> None:
    actions, _popen, seen = _actions(installation)
    assert actions.show_log() is None
    installation.log_dir.mkdir(parents=True)
    old, new = installation.log_dir / "run-all-1.log", installation.log_dir / "run-all-2.log"
    old.write_text("a\n", encoding="utf-8")
    new.write_text("b\n", encoding="utf-8")
    import os

    os.utime(old, (1, 1))
    assert actions.show_log() == new
    assert seen == [new]


def test_doctor_writes_a_report_and_opens_it(installation: Installation) -> None:
    actions, popen, seen = _actions(installation)
    report = actions.doctor()
    assert popen.calls[0][0][-1] == "doctor"
    assert report.read_text(encoding="utf-8") == "Polder doctor: all fine\n"
    assert seen == [report]


class DictRegistry:
    def __init__(self) -> None:
        self.value: str | None = None

    def get(self) -> str | None:
        return self.value

    def set(self, command: str) -> None:
        self.value = command

    def delete(self) -> None:
        self.value = None


def test_autostart_is_off_by_default_and_reversible(installation: Installation) -> None:
    registry = DictRegistry()
    autostart = tray.Autostart(registry, installation, platform="win32")
    assert not autostart.enabled()
    assert autostart.toggle() is True
    assert registry.value is not None
    assert "polder_launcher.tray_win32" in registry.value
    assert autostart.toggle() is False
    assert registry.value is None


def test_the_tray_prefers_the_windowless_interpreter(
    installation: Installation, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    python = tmp_path / "runtime" / "python.exe"
    python.parent.mkdir()
    python.write_bytes(b"")
    monkeypatch.setattr(sys, "executable", str(python))
    assert tray.tray_python(installation) == str(python)
    (python.parent / "pythonw.exe").write_bytes(b"")
    assert tray.tray_python(installation) == str(python.parent / "pythonw.exe")


# ---------------------------------------------------------------------------
# `polder tray`
# ---------------------------------------------------------------------------


def test_polder_tray_starts_the_icon_outside_this_console_and_job(
    installation: Installation,
) -> None:
    popen, said = FakePopen(), []
    ctx = cli.Context(load=lambda: installation, popen=popen, out=said.append, platform="win32")
    assert cli.main(["tray"], ctx) == cli.EXIT_OK
    [(command, kwargs)] = popen.calls
    assert command[-2:] == ["-m", "polder_launcher.tray_win32"]
    flags = kwargs["creationflags"]
    assert flags & tray.CREATE_BREAKAWAY_FROM_JOB
    assert flags & tray.DETACHED_PROCESS


def test_polder_tray_is_windows_only(installation: Installation) -> None:
    popen, said = FakePopen(), []
    ctx = cli.Context(load=lambda: installation, popen=popen, out=said.append, platform="linux")
    assert cli.cmd_tray(argparse.Namespace(autostart=""), ctx) == cli.EXIT_FAILED
    assert popen.calls == []


# ---------------------------------------------------------------------------
# Win32 layer (Windows only; nothing is shown and the registry is not touched)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(sys.platform != "win32", reason="the tray's Win32 layer exists only on Windows")
def test_win32_structures_and_an_icon_in_memory(installation: Installation) -> None:
    import ctypes

    from polder_launcher import tray_win32

    expected = 976 if ctypes.sizeof(ctypes.c_void_p) == 8 else 956
    assert ctypes.sizeof(tray_win32.NOTIFYICONDATAW) == expected
    size = 32
    icon = tray_win32.make_icon(
        tray.decorate(tray.default_mark(size), size, TrayState.RUNNING), size
    )
    assert icon
    assert tray_win32.user32.DestroyIcon(icon)
    name = tray_win32.mutex_name(installation)
    assert name.startswith("Local\\PolderTray-")
    assert name == tray_win32.mutex_name(installation)


def test_the_bundle_entry_passes_tray_to_the_launcher() -> None:
    script = (Path(__file__).resolve().parents[3] / "deploy" / "bundle" / "Polder.cmd").read_text(
        encoding="utf-8"
    )
    commands = next(line for line in script.splitlines() if line.startswith("for %%c in ("))
    assert " tray " in commands or " tray)" in commands, "else `Polder.cmd tray` would start Polder"


# ---------------------------------------------------------------------------
# Review follow-ups
# ---------------------------------------------------------------------------


def test_polder_tray_starts_without_breakaway_when_the_job_forbids_it(
    installation: Installation,
) -> None:
    calls: list[int] = []
    said: list[str] = []

    def popen(command: list[str], **kwargs: Any) -> None:
        calls.append(kwargs["creationflags"])
        if kwargs["creationflags"] & tray.CREATE_BREAKAWAY_FROM_JOB:
            raise PermissionError("access denied")

    ctx = cli.Context(load=lambda: installation, popen=popen, out=said.append, platform="win32")
    assert cli.main(["tray"], ctx) == cli.EXIT_OK
    assert len(calls) == 2
    assert not calls[1] & tray.CREATE_BREAKAWAY_FROM_JOB
    assert calls[1] & tray.DETACHED_PROCESS
    assert any("job" in line for line in said)


def test_menu_actions_use_the_console_interpreter_next_to_pythonw(
    installation: Installation, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "runtime"
    folder.mkdir()
    (folder / "python.exe").write_bytes(b"")
    (folder / "pythonw.exe").write_bytes(b"")
    monkeypatch.setattr(sys, "executable", str(folder / "pythonw.exe"))
    actions, popen, _seen = _actions(installation)
    actions.run(Action.START, view_of(Supervisor(SupervisorState.NONE), None))
    [(command, kwargs)] = popen.calls
    assert command[0] == str(folder / "python.exe")
    assert kwargs["creationflags"] == tray.CREATE_NO_WINDOW


def test_autostart_of_another_installation_is_not_ours(installation: Installation) -> None:
    registry = DictRegistry()
    registry.value = '"other-polder/pythonw.exe" -I -m polder_launcher.tray_win32'
    autostart = tray.Autostart(registry, installation)
    assert not autostart.enabled()
    assert autostart.toggle() is True  # switching on points it at this installation
    assert registry.value == autostart.command()


def test_a_status_answer_other_than_200_is_a_problem(
    installation: Installation, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ControlClient, "status", lambda self: (500, {"error": "boom"}))
    view = tray.poll(installation, lambda _path: _running())
    assert view.state is TrayState.PROBLEM
    assert "500" in view.tooltip


def test_doctor_that_hangs_still_opens_the_partial_report(installation: Installation) -> None:
    class Hanging(FakePopen):
        killed = False

        def wait(self, timeout: float | None = None) -> int:
            if timeout is None:  # the wait after kill() reaps it
                return -9
            raise subprocess.TimeoutExpired(["doctor"], timeout)

        def kill(self) -> None:
            self.killed = True

    popen, seen = Hanging(), []
    actions = tray.TrayActions(installation, popen=popen, open_file=seen.append, windows=True)
    report = actions.doctor()
    assert popen.killed
    assert seen == [report]
    text = report.read_text(encoding="utf-8")
    assert text.startswith("Polder doctor: all fine")
    assert "incomplete" in text
