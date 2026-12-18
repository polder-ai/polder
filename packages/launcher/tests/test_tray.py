"""Tests for the Windows tray icon (#236): the state mapping, the icon badge, the menu actions.

No supervisor, browser, editor, or registry is touched: the control channel's answer is given,
and every effect goes through a recording fake. The Win32 layer is only loaded on Windows, where
a test builds a real icon in memory (never shown) and checks the structure Windows reads.

uv run pytest packages/launcher/tests/test_tray.py -q
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from polder_launcher import cli, layout, shortcut, tray
from polder_launcher.client import ChannelError, ControlClient, Supervisor, SupervisorState
from polder_launcher.layout import Installation, LauncherError, may_take_over
from polder_launcher.tray import Action, TrayState, view_of
from polder_sdk.redact import PLACEHOLDER_WITHHELD, REPORT_HEADER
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
    """A ``polder`` command that prints ``text`` to its pipe and exits with ``code``."""

    text = "Polder doctor: all fine\n"
    code = 0

    def __init__(self) -> None:
        self.calls: list[tuple[list[str], dict[str, Any]]] = []
        self.returncode: int | None = None

    def __call__(self, command: list[str], **kwargs: Any) -> FakePopen:
        self.calls.append((command, kwargs))
        return self

    def wait(self, timeout: float | None = None) -> int:
        return self.code

    def communicate(self, timeout: float | None = None) -> tuple[bytes, None]:
        self.returncode = self.code
        return self.text.encode("utf-8"), None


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


@pytest.mark.parametrize(
    ("action", "args"),
    [
        # The icon that asks is there already: `start` must not start a second one (#283).
        (Action.START, ["start", "--no-tray"]),
        (Action.STOP, ["stop"]),
        (Action.INDEX, ["index"]),
    ],
)
def test_start_stop_and_index_run_the_polder_command_without_a_window(
    installation: Installation, action: Action, args: list[str]
) -> None:
    actions, popen, _seen = _actions(installation)
    actions.run(action, view_of(_running(), _body()))
    [(command, kwargs)] = popen.calls
    assert command[1:4] == ["-I", "-m", "polder_launcher.cli"]
    assert command[4:] == args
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
    os.utime(old, (1, 1))
    assert actions.show_log() == new
    assert seen == [new]


def test_doctor_writes_a_report_and_opens_it(installation: Installation) -> None:
    actions, popen, seen = _actions(installation)
    report = actions.doctor()
    [(command, kwargs)] = popen.calls
    assert command[-1] == "doctor"
    # Read from a pipe: no file holds the unredacted output, not even for a moment.
    assert kwargs["stdout"] is subprocess.PIPE
    assert kwargs["stderr"] is subprocess.STDOUT
    assert report.read_text(encoding="utf-8") == (f"{REPORT_HEADER}\n\nPolder doctor: all fine\n")
    assert seen == [report]


# ---------------------------------------------------------------------------
# Reports a user can attach to an issue: redacted, never uploaded (#283)
# ---------------------------------------------------------------------------


class WritingPopen(FakePopen):
    """A ``polder`` command that prints ``text`` and exits with ``code``."""

    def __init__(self, text: str, code: int = 0) -> None:
        super().__init__()
        self.text, self.code = text, code


def test_collect_diagnostics_is_on_every_menu_and_always_enabled() -> None:
    for platform in ("win32", "darwin"):
        menu = tray.menu(platform)
        assert menu.index(Action.DIAGNOSTICS) == menu.index(Action.DOCTOR) + 1
    assert tray.label(Action.DIAGNOSTICS) == "Collect diagnostics"
    for found in (Supervisor(SupervisorState.NONE), Supervisor(SupervisorState.UNSAFE)):
        assert Action.DIAGNOSTICS in view_of(found, None).enabled
    assert Action.DIAGNOSTICS in view_of(_running(), _body(_service("gateway"))).enabled


def test_collect_diagnostics_writes_the_report_and_opens_it(installation: Installation) -> None:
    report_json = json.dumps({"diagnostics_version": 1, "polder": {"version": "0.1.0"}})
    popen, seen = WritingPopen(report_json + "\n"), []
    actions = tray.TrayActions(installation, popen=popen, open_file=seen.append, windows=True)

    actions.run(Action.DIAGNOSTICS, view_of(Supervisor(SupervisorState.NONE), None))

    [(command, kwargs)] = popen.calls
    assert command[1:] == ["-I", "-m", "polder_launcher.cli", "diagnostics"]
    assert kwargs["creationflags"] == tray.CREATE_NO_WINDOW
    assert kwargs["stdout"] is subprocess.PIPE
    assert kwargs["stderr"] is subprocess.DEVNULL  # not redacted, so never in the report
    report = installation.log_dir / tray.DIAGNOSTICS_REPORT
    assert seen == [report]
    assert json.loads(report.read_text(encoding="utf-8"))["polder"]["version"] == "0.1.0"


def test_collect_diagnostics_that_fails_names_the_terminal_command(
    installation: Installation,
) -> None:
    popen, seen = WritingPopen("", code=1), []
    actions = tray.TrayActions(installation, popen=popen, open_file=seen.append, windows=True)
    report = actions.collect_diagnostics()
    text = report.read_text(encoding="utf-8")
    assert "exit code 1" in text
    assert installation.polder_command("diagnostics", windows=True) in text
    assert seen == [report]


def test_collect_diagnostics_that_hangs_is_killed_and_says_so(installation: Installation) -> None:
    class Hanging(FakePopen):
        killed = False

        def communicate(self, timeout: float | None = None) -> tuple[bytes, None]:
            if timeout is not None:
                raise subprocess.TimeoutExpired(["diagnostics"], timeout)
            self.returncode = -9
            return b"{", None

        def kill(self) -> None:
            self.killed = True

    popen = Hanging()
    report = tray.TrayActions(
        installation, popen=popen, open_file=lambda _p: None, windows=True
    ).collect_diagnostics()
    assert popen.killed
    assert "incomplete" in report.read_text(encoding="utf-8")


def test_the_doctor_report_is_redacted(installation: Installation) -> None:
    home = Path.home()
    token = "Zm9vYmFyYmF6cXV4cXV1eHF1dXhmb29iYXJiYXo"
    data = installation.data_dir
    assert data is not None
    printed = (
        f"Polder doctor ({installation.root})\n"
        f"OK    data directory: {data}\n"
        f"WARN  cannot read {home / 'Documents' / 'offer-acme.docx'}\n"
        "WARN  agents/filesystem: HTTPSConnectionPool(host='intranet.corp.example.test', "
        "port=443): Max retries exceeded with url: /sites/legal/list?view=salaries\n"
        f"FAIL  gateway: GET http://127.0.0.1:3000/api/ask?q=private+question\n"
        f"      api_key={token} for support@example.com\n"
    )
    popen, seen = WritingPopen(printed, code=1), []
    actions = tray.TrayActions(installation, popen=popen, open_file=seen.append, windows=True)

    report = actions.doctor()

    text = report.read_text(encoding="utf-8")
    for private in (str(installation.root), str(data), str(home), token, "private+question"):
        assert private not in text, private
    assert "support@example.com" not in text
    assert "Polder doctor (<repo>)" in text
    assert "data directory: <data>" in text
    assert "offer-acme" not in text  # a line that names a document is withheld
    assert PLACEHOLDER_WITHHELD in text
    assert "intranet.corp" not in text
    assert "salaries" not in text
    assert "host='<host>'" in text
    assert text.startswith(REPORT_HEADER + "\n")
    assert "api_key=<redacted>" in text
    assert [p for p in installation.log_dir.iterdir()] == [report]  # no raw copy is left
    assert seen == [report]


def test_a_doctor_report_that_cannot_be_redacted_is_withheld(
    installation: Installation, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(self: tray.TrayActions) -> Any:
        raise RuntimeError("no redactor")

    monkeypatch.setattr(tray.TrayActions, "redactor", broken)
    popen = WritingPopen(f"Polder doctor ({installation.root})\n")
    report = tray.TrayActions(
        installation, popen=popen, open_file=lambda _p: None, windows=True
    ).doctor()
    text = report.read_text(encoding="utf-8")
    assert str(installation.root) not in text
    assert tray.DOCTOR_WITHHELD in text


def test_a_report_replaces_a_hard_link_and_never_writes_its_target(
    installation: Installation, tmp_path: Path
) -> None:
    # A3: a hard link in the report's place (another file under another name) stays untouched.
    installation.log_dir.mkdir(parents=True)
    target = tmp_path / "elsewhere.txt"
    target.write_text("untouched", encoding="utf-8")
    report = installation.log_dir / tray.DOCTOR_REPORT
    try:
        os.link(target, report)
    except OSError as exc:  # pragma: no cover - a file system without hard links
        pytest.skip(f"no hard links here: {exc}")
    actions, _popen, _seen = _actions(installation)

    assert actions.doctor() == report

    assert target.read_text(encoding="utf-8") == "untouched"
    assert "Polder doctor: all fine" in report.read_text(encoding="utf-8")
    assert report.stat().st_nlink == 1
    assert sorted(p.name for p in installation.log_dir.iterdir()) == [tray.DOCTOR_REPORT]


def test_a_reparse_point_in_the_reports_place_counts_as_a_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A3: on Windows a junction or another reparse point is not a symbolic link to S_ISLNK.
    plain = tmp_path / "plain.txt"
    plain.write_text("x", encoding="utf-8")
    junction = tmp_path / "junction"
    real_lstat = os.lstat

    def lstat(path: Any) -> Any:
        if Path(path) == junction:
            return SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=0x400)
        return real_lstat(path)

    monkeypatch.setattr(tray.os, "lstat", lstat)
    assert tray._is_link(junction) is True
    assert tray._is_link(plain) is False
    assert tray._is_link(tmp_path / "missing.txt") is False


def test_a_report_that_is_a_reparse_point_is_refused(
    installation: Installation, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tray, "_is_link", lambda _path: True)
    actions, _popen, seen = _actions(installation)
    with pytest.raises(OSError, match="symbolic links"):
        actions.collect_diagnostics()
    assert seen == []
    assert list(installation.log_dir.iterdir()) == []


def test_a_report_that_cannot_be_put_in_place_leaves_no_temporary_file(
    installation: Installation, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(_src: Any, _dst: Any) -> None:
        raise PermissionError("in use")

    monkeypatch.setattr(tray.os, "replace", refuse)
    actions, _popen, seen = _actions(installation)
    with pytest.raises(PermissionError):
        actions.doctor()
    assert seen == []
    assert list(installation.log_dir.iterdir()) == []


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

        def communicate(self, timeout: float | None = None) -> tuple[bytes, None]:
            if timeout is not None:
                raise subprocess.TimeoutExpired(["doctor"], timeout)
            self.returncode = -9  # the communicate after kill() reaps it
            return b"Polder doctor: all fine\n", None

        def kill(self) -> None:
            self.killed = True

    popen, seen = Hanging(), []
    actions = tray.TrayActions(installation, popen=popen, open_file=seen.append, windows=True)
    report = actions.doctor()
    assert popen.killed
    assert seen == [report]
    text = report.read_text(encoding="utf-8")
    assert text.startswith(f"{REPORT_HEADER}\n\nPolder doctor: all fine")
    assert "incomplete" in text


# ---------------------------------------------------------------------------
# `polder start` on Windows: the icon, and an autostart of an older install folder (#283, #453)
# ---------------------------------------------------------------------------


def _win_icon_calls(popen: Any) -> list[tuple[list[str], dict[str, Any]]]:
    return [call for call in popen.calls if "polder_launcher.tray_win32" in call[0]]


def test_a_successful_start_of_a_windows_bundle_shows_the_icon(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from .test_tray_macos import _start

    code, popen, said = _start(tmp_path, monkeypatch, ["start", "--no-browser"], platform="win32")

    assert code == cli.EXIT_OK
    [(command, kwargs)] = _win_icon_calls(popen)
    assert command[-2:] == ["-m", "polder_launcher.tray_win32"]
    assert kwargs["creationflags"] == tray.TRAY_CREATION_FLAGS
    assert popen.calls[-1][0] == command, "the icon comes after run-all"
    assert "The Polder icon is in the notification area of the taskbar." in said.lines


@pytest.mark.parametrize(
    ("argv", "options"),
    [
        pytest.param(["start", "--no-tray"], {}, id="no-tray"),
        pytest.param(["start"], {"bundle": False}, id="checkout"),
        pytest.param(["start"], {"ready": cli.EXIT_FAILED, "exited": 1}, id="run-all-ended"),
    ],
)
def test_no_windows_icon_with_no_tray_from_a_checkout_or_after_a_failed_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, argv: list[str], options: dict[str, Any]
) -> None:
    from .test_tray_macos import _start

    _code, popen, said = _start(
        tmp_path, monkeypatch, [*argv, "--no-browser"], platform="win32", **options
    )

    assert _win_icon_calls(popen) == []
    assert "notification area" not in said.text


TRAY_ARGS = "-I -m polder_launcher.tray_win32"


def _marker(release: str | None) -> str:
    """A usable ``bundle.json`` of ``release`` (no ``release`` key for None)."""
    marker: dict[str, Any] = {
        "version": 1,
        "os": sys.platform,
        "arch": "x86_64",
        "runtime": {"python": "runtime/python"},
    }
    if release is not None:
        marker["release"] = release
    return json.dumps(marker)


def _bundle_folder(folder: Path, *, marker: bool = True, release: str | None = "0.1.0b3") -> Path:
    """A bundle's interpreter folder: ``runtime/python`` with python.exe and pythonw.exe."""
    python = folder / "runtime" / "python"
    python.mkdir(parents=True)
    (python / "python.exe").write_bytes(b"")
    (python / "pythonw.exe").write_bytes(b"")
    if marker:
        (folder / "bundle.json").write_text(_marker(release), encoding="utf-8")
    return python / "python.exe"


@pytest.fixture
def updated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Installation:
    """The new install folder of an update (release 0.1.0b4), running its own interpreter."""
    root = tmp_path / "Polder new"
    python = _bundle_folder(root, release="0.1.0b4")
    (root / "tools").mkdir()
    (root / "tools" / "run-all.py").write_text("# stub\n", encoding="utf-8")
    monkeypatch.setattr(sys, "executable", str(python))
    return Installation(root=root, env={"POLDER_DATA_DIR": str(tmp_path / "data")})


def _old_value(folder: Path) -> str:
    return subprocess.list2cmdline([str(folder / "runtime" / "python" / "pythonw.exe")]) + (
        " " + TRAY_ARGS
    )


def test_autostart_of_the_old_install_folder_follows_the_update(
    updated: Installation, tmp_path: Path
) -> None:
    old = tmp_path / "Polder old"
    _bundle_folder(old)
    registry = DictRegistry()
    registry.value = _old_value(old)
    autostart = tray.Autostart(registry, updated, platform="win32")

    assert autostart.follow() == old
    assert registry.value == autostart.command()
    assert str(updated.root) in registry.value
    assert autostart.follow() is None, "nothing more to do once it starts this folder"


def test_autostart_of_a_deleted_install_folder_follows_too(
    updated: Installation, tmp_path: Path
) -> None:
    registry = DictRegistry()
    registry.value = _old_value(tmp_path / "deleted")
    autostart = tray.Autostart(registry, updated, platform="win32")

    assert autostart.follow() == tmp_path / "deleted"
    assert registry.value == autostart.command()


@pytest.mark.parametrize(
    "value",
    [
        pytest.param(None, id="off"),
        pytest.param("tray.exe", id="another-program"),
        pytest.param("{python} -I -m polder_launcher.tray_win32 --debug", id="more-arguments"),
        pytest.param("{python} -m polder_launcher.tray_win32", id="other-arguments"),
        pytest.param("{elsewhere} " + TRAY_ARGS, id="not-in-a-bundle-layout"),
        pytest.param("{not_polder} " + TRAY_ARGS, id="folder-without-bundle-json"),
        pytest.param("relative/runtime/python/pythonw.exe " + TRAY_ARGS, id="relative"),
    ],
)
def test_autostart_that_is_not_another_polder_install_is_left_alone(
    updated: Installation, tmp_path: Path, value: str | None
) -> None:
    old = tmp_path / "old"
    _bundle_folder(old)
    not_polder = tmp_path / "not-polder"
    _bundle_folder(not_polder, marker=False)
    registry = DictRegistry()
    registry.value = (
        None
        if value is None
        else value.format(
            python=subprocess.list2cmdline([str(old / "runtime" / "python" / "pythonw.exe")]),
            elsewhere=subprocess.list2cmdline([str(old / "pythonw.exe")]),
            not_polder=subprocess.list2cmdline(
                [str(not_polder / "runtime" / "python" / "pythonw.exe")]
            ),
        )
    )
    before = registry.value

    assert tray.Autostart(registry, updated, platform="win32").follow() is None
    assert registry.value == before


def test_autostart_follows_only_on_windows(updated: Installation, tmp_path: Path) -> None:
    old = tmp_path / "old"
    _bundle_folder(old)
    registry = DictRegistry()
    registry.value = _old_value(old)

    assert tray.Autostart(registry, updated, platform="darwin").follow() is None
    assert registry.value == _old_value(old)


@pytest.mark.parametrize(
    "release",
    [
        pytest.param("0.1.0b4", id="same-release"),
        pytest.param("0.1.0b4+4fee473", id="same-release-local-build"),
        pytest.param("0.1.0-rc.1", id="newer-release"),
        pytest.param("0.2.0", id="newer-minor"),
        pytest.param(None, id="no-release"),
        pytest.param("nightly", id="release-that-cannot-be-compared"),
    ],
)
def test_autostart_of_a_live_install_that_is_not_older_is_left_alone(
    updated: Installation, tmp_path: Path, release: str | None
) -> None:
    other = tmp_path / "other"
    _bundle_folder(other, release=release)
    registry = DictRegistry()
    registry.value = _old_value(other)

    assert tray.Autostart(registry, updated, platform="win32").follow() is None
    assert registry.value == _old_value(other), "a newer install is never taken back"


def test_two_live_installs_do_not_take_the_autostart_back_and_forth(
    updated: Installation, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    older_root = tmp_path / "older"
    python = _bundle_folder(older_root, release="0.1.0b3")
    (older_root / "tools").mkdir()
    (older_root / "tools" / "run-all.py").write_text("# stub\n", encoding="utf-8")
    older = Installation(root=older_root, env=updated.env)
    registry = DictRegistry()
    registry.value = _old_value(older_root)

    assert tray.Autostart(registry, updated, platform="win32").follow() == older_root
    taken = registry.value
    assert taken == tray.Autostart(registry, updated, platform="win32").command()
    with monkeypatch.context() as during:
        during.setattr(sys, "executable", str(python))
        assert tray.Autostart(registry, older, platform="win32").follow() is None
    assert registry.value == taken


@pytest.mark.parametrize(
    "program",
    [
        pytest.param("//host.example.test/share/runtime/python/pythonw.exe", id="unc-slashes"),
        pytest.param(r"\\host.example.test\share\runtime\python\pythonw.exe", id="unc"),
        pytest.param(r"\\?\UNC\host.example.test\share\runtime\python\pythonw.exe", id="unc-long"),
        pytest.param(r"\\.\C:\runtime\python\pythonw.exe", id="device"),  # hygiene: allow
    ],
)
def test_autostart_on_a_network_path_is_left_alone_without_a_look(
    updated: Installation, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, program: str
) -> None:
    probed: list[str] = []
    real_exists = Path.exists

    def exists(self: Path, *args: Any, **kwargs: Any) -> bool:
        if not str(self).startswith(str(tmp_path)):
            probed.append(str(self))
        return real_exists(self, *args, **kwargs)

    real_detect = layout.detect_bundle

    def detect(root: Path, **kwargs: Any) -> Any:
        if not str(root).startswith(str(tmp_path)):
            probed.append(str(root))
        return real_detect(root, **kwargs)

    registry = DictRegistry()
    registry.value = f'"{program}" {TRAY_ARGS}'
    before = registry.value

    with monkeypatch.context() as during:  # undone before pytest's own clean-up looks around
        during.setattr(Path, "exists", exists)
        during.setattr(layout, "detect_bundle", detect)
        assert tray.Autostart(registry, updated, platform="win32").follow() is None
    assert probed == []
    assert registry.value == before


@pytest.mark.parametrize(
    ("release", "expected"),
    [
        ("0.1.0b3", True),
        ("0.1.0-beta.3", True),
        ("0.1.0-rc.1", False),
        ("0.1.0", False),
        ("0.1.0b4", False),
        ("0.0.9", True),
        ("0.1.0a9", True),
        ("garbage", False),
    ],
)
def test_a_release_is_older_by_semver_and_pep_440(
    updated: Installation, tmp_path: Path, release: str, expected: bool
) -> None:
    other = tmp_path / "other"
    _bundle_folder(other, release=release)
    assert may_take_over(updated, other) is expected


def test_windows_program_reads_what_list2cmdline_writes() -> None:
    spaced = subprocess.list2cmdline(["/srv/Polder 2/pythonw.exe", "-I"])
    assert spaced.startswith('"'), "list2cmdline quotes a path with a space"
    assert tray.windows_program(spaced, "-I") == Path("/srv/Polder 2/pythonw.exe")
    assert tray.windows_program("/srv/P/pythonw.exe -I", "-I") == Path("/srv/P/pythonw.exe")
    assert tray.windows_program("/srv/P 2/pythonw.exe -I", "-I") is None, "unquoted space"
    assert tray.windows_program('"/srv/P"x" -I', "-I") is None
    assert tray.windows_program("-I", "-I") is None


def test_autostart_stale_folder_only_reads(updated: Installation, tmp_path: Path) -> None:
    old = tmp_path / "Polder old"
    _bundle_folder(old)

    class ReadOnly(DictRegistry):
        def set(self, command: str) -> None:
            raise AssertionError("stale_folder must not write")

        def delete(self) -> None:
            raise AssertionError("stale_folder must not write")

    registry = ReadOnly()
    registry.value = _old_value(old)

    assert tray.Autostart(registry, updated, platform="win32").stale_folder() == old
    assert registry.value == _old_value(old)


def test_a_windows_start_names_the_old_autostart_and_leaves_it(
    updated: Installation, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#453: the start never rewrites the Run value; it says how to point it here."""
    from .test_cli import FakeSupervisor, Recorder, _context
    from .test_tray_macos import FakePopen as StartPopen

    assert updated.bundle.is_bundle
    old = tmp_path / "old"
    _bundle_folder(old)
    registry = DictRegistry()
    registry.value = _old_value(old)
    monkeypatch.setattr(cli, "win_registry", lambda: registry)
    supervisor = FakeSupervisor(updated.run_file)
    try:
        said = Recorder()
        ctx = _context(updated, said, popen=StartPopen(), platform="win32")
        assert cli.main(["start", "--no-browser"], ctx) == cli.EXIT_OK
    finally:
        supervisor.close()

    assert registry.value == _old_value(old), "the start did not touch the Run value"
    note = next(line for line in said.lines if line.startswith("Note:"))
    assert f"the icon's autostart still starts Polder from {old}." in note
    assert '"Use this folder for the shortcut and autostart"' in note
    assert r"`.\Polder.cmd tray --autostart on`" in note
    assert "shortcut`" not in note, "the shortcut is not stale here"


def test_a_registry_that_cannot_be_read_never_fails_the_start(
    updated: Installation, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from .test_cli import FakeSupervisor, Recorder, _context
    from .test_tray_macos import FakePopen as StartPopen

    def refused() -> tray.Registry:
        raise OSError("access denied")

    monkeypatch.setattr(cli, "win_registry", refused)
    supervisor = FakeSupervisor(updated.run_file)
    try:
        said = Recorder()
        ctx = _context(updated, said, popen=StartPopen(), platform="win32")
        assert cli.main(["start", "--no-browser"], ctx) == cli.EXIT_OK
    finally:
        supervisor.close()

    assert not any(line.startswith("Note:") for line in said.lines)
    assert "The Polder icon is in the notification area of the taskbar." in said.lines


# ---------------------------------------------------------------------------
# "Use this folder for the shortcut and autostart" (#453)
# ---------------------------------------------------------------------------


def _with_start_menu(installation: Installation, tmp_path: Path) -> Installation:
    appdata = tmp_path / "AppData" / "Roaming"
    appdata.joinpath("Microsoft", "Windows", "Start Menu", "Programs").mkdir(parents=True)
    return Installation(root=installation.root, env={**installation.env, "APPDATA": str(appdata)})


def _link_of(installation: Installation) -> Path:
    path = shortcut.shortcut_path(installation.env)
    assert path is not None
    return path


def _lnk_writer(calls: list[shortcut.Shortcut]) -> shortcut.Writer:
    from .test_lnk import build_lnk

    def write(made: shortcut.Shortcut) -> None:
        calls.append(made)
        made.path.write_bytes(build_lnk(str(made.target)))

    return write


def test_the_item_is_on_the_windows_menu_only() -> None:
    assert Action.USE_THIS_FOLDER in tray.menu("win32")
    assert Action.USE_THIS_FOLDER not in tray.menu("darwin")
    assert tray.label(Action.USE_THIS_FOLDER, "win32") == (
        "Use this folder for the shortcut and autostart"
    )
    view = view_of(Supervisor(SupervisorState.NONE), None)
    darwin = [e.action for e in tray.menu_entries(view, False, "darwin", True) if e is not None]
    assert Action.USE_THIS_FOLDER not in darwin


@pytest.mark.parametrize("offered", [False, True])
def test_the_item_is_enabled_only_when_there_is_something_to_take_over(offered: bool) -> None:
    for view in (
        view_of(Supervisor(SupervisorState.NONE), None),
        view_of(_running(), _body(_service("gateway"))),
    ):
        entries = tray.menu_entries(view, False, "win32", use_this_folder=offered)
        (entry,) = [e for e in entries if e is not None and e.action is Action.USE_THIS_FOLDER]
        assert entry.enabled is offered
        assert Action.USE_THIS_FOLDER not in view.enabled, "the status never enables it"


def test_other_folders_names_both_and_changes_nothing(
    updated: Installation, tmp_path: Path
) -> None:
    from .test_lnk import build_lnk

    installation = _with_start_menu(updated, tmp_path)
    old = tmp_path / "old"
    _bundle_folder(old)
    (old / "Polder.cmd").write_text("@echo off\r\n", encoding="utf-8")
    link = build_lnk(str(old / "Polder.cmd"))
    _link_of(installation).write_bytes(link)
    registry = DictRegistry()
    registry.value = _old_value(old)

    found = tray.other_folders(installation, lambda: registry, "win32")

    assert found == tray.OtherFolders(shortcut=old, autostart=old)
    assert found
    assert _link_of(installation).read_bytes() == link
    assert registry.value == _old_value(old)
    assert not tray.other_folders(installation, lambda: registry, "darwin")


def test_use_this_folder_points_both_here(updated: Installation, tmp_path: Path) -> None:
    from .test_lnk import build_lnk

    installation = _with_start_menu(updated, tmp_path)
    old = tmp_path / "old"
    _bundle_folder(old)
    _link_of(installation).write_bytes(build_lnk(str(old / "Polder.cmd")))
    registry = DictRegistry()
    registry.value = _old_value(old)
    calls: list[shortcut.Shortcut] = []

    moved = tray.use_this_folder(installation, registry, "win32", write=_lnk_writer(calls))

    assert moved == tray.OtherFolders(shortcut=old, autostart=old)
    assert [made.target for made in calls] == [installation.root / "Polder.cmd"]
    assert registry.value == tray.Autostart(registry, installation, platform="win32").command()
    assert not tray.other_folders(installation, lambda: registry, "win32"), "nothing left"
    assert tray.moved_text(moved, installation.root).splitlines() == [
        f"The Start menu shortcut now starts Polder from {installation.root}.",
        f"The Polder icon now starts with Windows from {installation.root}.",
    ]


def test_use_this_folder_never_makes_either(updated: Installation, tmp_path: Path) -> None:
    installation = _with_start_menu(updated, tmp_path)
    registry = DictRegistry()
    calls: list[shortcut.Shortcut] = []

    moved = tray.use_this_folder(installation, registry, "win32", write=_lnk_writer(calls))

    assert not moved
    assert calls == []
    assert registry.value is None
    assert not _link_of(installation).exists()
    assert tray.moved_text(moved, installation.root).startswith("Nothing to change")


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(OSError("access denied"), id="os-error"),
        pytest.param(ctypes.ArgumentError("access denied"), id="ctypes"),
        pytest.param(ImportError("access denied"), id="import"),
    ],
)
def test_a_failed_shortcut_still_moves_the_autostart(
    updated: Installation, tmp_path: Path, error: Exception
) -> None:
    from .test_lnk import build_lnk

    installation = _with_start_menu(updated, tmp_path)
    old = tmp_path / "old"
    _bundle_folder(old)
    _link_of(installation).write_bytes(build_lnk(str(old / "Polder.cmd")))
    registry = DictRegistry()
    registry.value = _old_value(old)

    def denied(made: shortcut.Shortcut) -> None:
        raise error

    with pytest.raises(LauncherError, match="could not be written: access denied"):
        tray.use_this_folder(installation, registry, "win32", write=denied)

    assert registry.value == tray.Autostart(registry, installation, platform="win32").command()


def test_a_failed_autostart_still_moves_the_shortcut(updated: Installation, tmp_path: Path) -> None:
    from .test_lnk import build_lnk

    installation = _with_start_menu(updated, tmp_path)
    old = tmp_path / "old"
    _bundle_folder(old)
    _link_of(installation).write_bytes(build_lnk(str(old / "Polder.cmd")))

    class Denied(DictRegistry):
        def set(self, command: str) -> None:
            raise PermissionError("access denied")

    registry = Denied()
    registry.value = _old_value(old)
    calls: list[shortcut.Shortcut] = []

    with pytest.raises(LauncherError, match="autostart could not be changed: access denied"):
        tray.use_this_folder(installation, registry, "win32", write=_lnk_writer(calls))

    assert [made.target for made in calls] == [installation.root / "Polder.cmd"]
    assert shortcut.read_target(_link_of(installation)) == installation.root / "Polder.cmd"
    assert registry.value == _old_value(old), "the Run value is as it was"
