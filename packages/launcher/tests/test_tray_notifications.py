"""The status icon's notifications (#412): what is worth one, once, and the switch in the menu.

Every poll is a fake: a run file's state and a status body, in the order an icon would see them.
The balloon itself (``Shell_NotifyIconW``) needs Windows and is not covered here.

uv run pytest packages/launcher/tests/test_tray_notifications.py -q
"""

from __future__ import annotations

import http.server
import os
import socket
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from polder_launcher import client, tray
from polder_launcher.client import ControlClient, Supervisor, SupervisorState
from polder_launcher.layout import Installation
from polder_launcher.tray import Action, EventWatch
from polder_sdk.runfile import RunInfo

STOPPED = "Polder stopped unexpectedly"
ERRORS = "Indexing finished with errors"
NONE = Supervisor(SupervisorState.NONE)


def _info(pid: int = 4242) -> RunInfo:
    return RunInfo(pid=pid, port=50123, token="t" * 32)


def _up(pid: int = 4242) -> Supervisor:
    return Supervisor(SupervisorState.RUNNING, _info(pid))


def _stale(pid: int = 4242, problem: str = "") -> Supervisor:
    return Supervisor(SupervisorState.STALE, _info(pid), problem)


def _body(*index: dict[str, Any], state: str = "running") -> dict[str, Any]:
    return {"supervisor": {"state": state}, "services": [], "index": list(index)}


def _run(state: str, at: str = "2026-12-27T10:00:00+01:00", **extra: Any) -> dict[str, Any]:
    return {"service": "filesystem-agent", "via": "agent", "state": state, "at": at, **extra}


def _titles(*polls: tuple[Supervisor, dict[str, Any] | None]) -> list[str]:
    """The notifications an icon shows for these polls."""
    watch = EventWatch()
    for found, body in polls:
        watch.observe(found, body)
    return [notice.title for notice in watch.take()]


# --- Polder stopped unexpectedly -----------------------------------------------------------


def test_a_crash_is_told_once_after_two_polls() -> None:
    watch = EventWatch()
    watch.observe(_up(), _body())
    watch.observe(_stale(), None)
    assert watch.take() == [], "one poll may fall into a clean stop"
    watch.observe(_stale(), None)
    assert [n.title for n in watch.take()] == [STOPPED]
    for _ in range(3):
        watch.observe(_stale(), None)
    assert watch.take() == []


def test_a_crash_after_a_new_start_is_told_again() -> None:
    crash = [(_stale(), None)] * 2
    again = [(_stale(7), None)] * 2
    assert _titles((_up(), _body()), *crash, (_up(7), _body()), *again) == [STOPPED, STOPPED]


@pytest.mark.parametrize(
    "polls",
    [
        pytest.param([(_up(), _body()), (NONE, None), (NONE, None)], id="clean-stop"),
        pytest.param([(_stale(), None)] * 3, id="crash-before-the-icon-started"),
        pytest.param(
            [(_up(), _body()), (_up(), _body(state="stopping")), *[(_stale(), None)] * 3],
            id="while-stopping",
        ),
        pytest.param(
            [(_up(), _body()), *[(_stale(problem="another program"), None)] * 3],
            id="another-program-on-the-port",
        ),
        pytest.param([(_up(), _body()), *[(_stale(7), None)] * 3], id="another-run"),
        pytest.param(
            [(_up(), _body()), (_stale(), None), (_up(), _body()), (_stale(), None)],
            id="never-twice-in-a-row",
        ),
    ],
)
def test_no_crash_is_told(polls: list[tuple[Supervisor, dict[str, Any] | None]]) -> None:
    assert _titles(*polls) == []


def test_stopping_belongs_to_one_run_only() -> None:
    polls = [(_up(), _body(state="stopping")), (_up(7), _body()), *[(_stale(7), None)] * 2]
    assert _titles(*polls) == [STOPPED]


# --- Indexing finished with errors ---------------------------------------------------------


@pytest.mark.parametrize(
    ("ended", "told"),
    [
        (_run("finished", files_failed=3), True),
        (_run("failed", files_failed=0), True),
        (_run("interrupted", files_failed=0), True),
        (_run("done", rc=1), True),
        (_run("done", rc=0, files_failed=1), True),
        (_run("finished", files_failed=0), False),
        (_run("done", rc=0), False),
        (_run("done", rc=2), False),
        (_run("done", rc=None), False),
        (_run("started"), False),
        (_run("running", files_failed=4), False),
    ],
)
def test_a_run_that_ended_with_errors_is_told_once(ended: dict[str, Any], told: bool) -> None:
    polls = [(_up(), _body(_run("running"))), *[(_up(), _body(ended))] * 3]
    assert _titles(*polls) == ([ERRORS] if told else [])


def test_the_count_may_come_after_the_exit_code() -> None:
    done, counted = _run("done", rc=0), _run("done", rc=0, files_failed=2)
    assert _titles((_up(), _body()), (_up(), _body(done)), (_up(), _body(counted))) == [ERRORS]
    failed, counted = _run("done", rc=1), _run("done", rc=1, files_failed=2)
    assert _titles((_up(), _body()), (_up(), _body(failed)), (_up(), _body(counted))) == [ERRORS]


def test_a_second_run_is_told_even_when_no_poll_saw_it_running() -> None:
    first, second = _run("done", "10:00", rc=1), _run("done", "10:01", rc=1)
    assert _titles((_up(), _body()), (_up(), _body(first)), (_up(), _body(second))) == [
        ERRORS,
        ERRORS,
    ]


def test_the_first_answer_is_the_baseline() -> None:
    old = _run("done", "10:00", rc=1)
    assert _titles((_up(), None), (_up(), _body(old)), (_up(), _body(old))) == []
    # An icon that was there before Polder started has nothing to skip.
    assert _titles((NONE, None), (_up(), _body(old))) == [ERRORS]


def test_a_run_that_a_stop_ends_is_not_told() -> None:
    ended = _body(_run("done", rc=-15), state="stopping")
    assert _titles((_up(), _body(_run("running"))), (_up(), ended), (NONE, None)) == []


@pytest.mark.parametrize("index", [None, "x", [None, 3, {"state": ["done"]}, {"state": "done"}]])
def test_an_odd_index_block_is_ignored(index: Any) -> None:
    assert _titles((NONE, None), (_up(), {**_body(), "index": index})) == []


def test_the_texts_fit_windows_and_name_no_document() -> None:
    run = {**_run("finished", files_failed=2**63), "error": "offer-acme.docx", "service": "x" * 99}
    counted, broken = tray.index_notice(run), tray.index_notice(_run("failed"))
    assert counted is not None
    assert broken is not None
    for notice in (tray.STOPPED_NOTICE, counted, broken):
        assert len(notice.title) <= 63
        assert len(notice.text) <= 255
        assert "offer-acme" not in notice.text
    one = tray.index_notice(_run("finished", files_failed=1))
    assert one is not None
    assert "1 file." in one.text


# --- Runs that run-all did not start: on a schedule, after an upload ------------------------


class Icon:
    """An icon that looks at one agent, with a clock that moves past the next question."""

    def __init__(self, first: dict[str, Any] | None) -> None:
        self.run = first
        self.now = 0.0
        self.asked: list[int] = []
        self.watch = EventWatch(self._ask, lambda: self.now)

    def _ask(self, port: int) -> dict[str, Any] | None:
        self.asked.append(port)
        return self.run

    def look(
        self,
        run: dict[str, Any] | None,
        *index: dict[str, Any],
        found: Supervisor | None = None,
        **service: Any,
    ) -> int:
        """How many notifications this look gives; ``index`` is what run-all lists."""
        self.run = run
        self.now += tray.AGENT_RUNS_EVERY_S
        self.watch.observe(found or _up(), {**_body(*index), "services": [_service(**service)]})
        return len(self.watch.take())


def _service(**changes: Any) -> dict[str, Any]:
    service = {"name": "filesystem-agent", "state": "running", "health": "ok", "port": 7777}
    return {**service, **changes}


def _agent(run_id: int, state: str, start: str = "09:30", failed: int = 0) -> dict[str, Any]:
    """A run in the agent's status, in UTC: 09:30 is half past ten for run-all here."""
    return {
        "id": run_id,
        "state": state,
        "files_failed": failed,
        "started_at": f"2026-12-27T{start}:00.123456+00:00",
        "ended_at": None if state == "running" else f"2026-12-27T{start}:40.123456+00:00",
        "error": "offer.docx is broken",
    }


@pytest.mark.parametrize(
    ("ended", "told"),
    [
        (_agent(8, "finished", failed=2), 1),
        (_agent(8, "failed"), 1),
        (_agent(8, "interrupted"), 1),
        (_agent(8, "finished"), 0),
    ],
)
@pytest.mark.parametrize("seen_running", [True, False])
def test_a_scheduled_run_that_ended_with_errors_is_told_once(
    ended: dict[str, Any], told: int, seen_running: bool
) -> None:
    icon = Icon(None)
    old = _agent(7, "failed", "08:00")
    assert icon.look(old) == 0, "it had ended before the icon looked"
    if seen_running:
        assert icon.look(_agent(8, "running", failed=1)) == 0
    assert [icon.look(ended) for _ in range(3)] == [told, 0, 0]


def test_the_first_run_of_a_new_installation_is_told() -> None:
    icon = Icon(None)
    assert [icon.look({}), icon.look(_agent(1, "failed"))] == [0, 1]


@pytest.mark.parametrize("agent_first", [True, False])
def test_a_run_started_from_the_page_is_told_once(agent_first: bool) -> None:
    """run-all lists it and the agent names it; the next scheduled run is another one."""
    at = "2026-12-27T10:30:00+01:00"
    icon = Icon(None)
    started, ended = _run("started", at), _run("finished", at, files_failed=1)
    icon.look(_agent(7, "finished", "08:00"))
    assert icon.look(_agent(8, "running"), started) == 0
    both = [
        icon.look(_agent(8, "finished", failed=1) if agent_first else None, _run("running", at)),
        icon.look(_agent(8, "finished", failed=1), ended),
        icon.look(_agent(8, "finished", failed=1), ended),
    ]
    assert sum(both) == 1
    assert both[0] == int(agent_first)
    assert icon.look(_agent(9, "finished", "09:32", failed=1), ended) == 1


def test_a_scheduled_run_long_after_one_from_the_page_is_told() -> None:
    """Also when no look saw the first run at the agent."""
    ended = _run("finished", "2026-12-27T08:00:00+01:00", files_failed=1)
    icon = Icon(None)
    icon.look(_agent(6, "finished", "06:00"))
    assert icon.look(None, ended) == 1
    assert icon.look(_agent(8, "failed"), ended) == 1


def test_a_killed_run_is_not_taken_for_the_one_from_the_page() -> None:
    """It has no end time, and the agent still names it while the new run starts."""
    at = "2026-12-27T10:30:00+01:00"
    icon = Icon(None)
    killed = {**_agent(7, "interrupted", "08:00"), "ended_at": None}
    assert icon.look(killed, _run("started", at)) == 0
    failed = _agent(8, "failed")
    assert icon.look(failed, _run("running", at)) == 1
    assert icon.look(failed, _run("failed", at)) == 0


def test_a_run_that_a_stop_interrupted_is_not_told_after_the_next_start() -> None:
    icon = Icon(None)
    icon.look({})
    icon.look(_agent(8, "running"))
    assert icon.look(_agent(8, "interrupted"), found=_up(7)) == 0
    assert icon.look(_agent(9, "failed", "11:00"), found=_up(7)) == 1


def test_the_agents_are_asked_seldom_and_only_when_they_answer() -> None:
    icon = Icon(None)
    body = {**_body(), "services": [_service(), _service(name="api", port=3000), None]}
    for _ in range(5):
        icon.watch.observe(_up(), body)
    assert icon.asked == [7777]
    icon.look(None, health="down")
    icon.look(None, state="restarting")
    icon.look(None, port=None)
    assert icon.asked == [7777]
    icon.look(None)
    assert icon.asked == [7777, 7777]


def test_an_agent_without_the_route_is_asked_once() -> None:
    asked: list[int] = []

    def ask(port: int) -> dict[str, Any] | None:
        asked.append(port)
        raise LookupError

    clock = iter(range(0, 1000, 100))
    watch = EventWatch(ask, lambda: next(clock))
    for _ in range(3):
        watch.observe(_up(), {**_body(), "services": [_service(name="jira-agent", port=9999)]})
    assert asked == [9999]


@pytest.fixture
def agent_port() -> Iterator[Callable[[int, bytes], int]]:
    """Starts an agent on loopback that gives every request this answer; returns its port."""
    servers: list[http.server.HTTPServer] = []

    def start(code: int, raw: bytes) -> int:
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                self.send_response(code if self.path == "/v1/status" else 500)
                self.send_header("Location", "/v1/status")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, format: str, *args: Any) -> None:
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        servers.append(server)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server.server_port

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize(
    ("code", "raw", "expected"),
    [
        (200, b'{"index": {"run": {"id": 3, "state": "failed"}}}', {"id": 3, "state": "failed"}),
        (200, b'{"index": {"run": null}}', {}),
        (200, b'{"index": {}}', None),
        (200, b'{"index": {"run": {"id": true}}}', None),
        (200, b"[]", None),
        (200, b"\xff not JSON", None),
        (302, b"", None),
        (503, b"", None),
    ],
)
def test_the_agents_status_is_read_with_care(
    agent_port: Callable[[int, bytes], int], code: int, raw: bytes, expected: object
) -> None:
    assert client.agent_index_run(agent_port(code, raw)) == expected


def test_a_missing_route_is_told_from_no_answer(agent_port: Callable[[int, bytes], int]) -> None:
    with pytest.raises(LookupError):
        client.agent_index_run(agent_port(404, b"{}"))
    with socket.socket() as closed:
        closed.bind(("127.0.0.1", 0))
        assert client.agent_index_run(closed.getsockname()[1]) is None


# --- The poll, the menu item, and its setting ----------------------------------------------


@pytest.fixture
def installation(tmp_path: Path) -> Installation:
    root = tmp_path / "polder"
    root.mkdir()
    return Installation(root=root, env={"POLDER_DATA_DIR": str(tmp_path / "data")})


def test_the_icons_poll_feeds_the_watch(
    installation: Installation, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ControlClient, "status", lambda self: (200, _body(_run("failed"))))
    watch = EventWatch()
    tray.poll(installation, lambda _path: NONE, watch)
    tray.poll(installation, lambda _path: _up(), watch)
    assert [n.title for n in watch.take()] == [ERRORS]


def test_the_switch_is_a_checked_item_of_the_windows_menu_only() -> None:
    assert Action.NOTIFICATIONS not in tray.menu("darwin")
    for found in (NONE, _up()):
        view = tray.view_of(found, None)
        for on in (True, False):
            entries = tray.menu_entries(view, False, "win32", notifications_on=on)
            (entry,) = [e for e in entries if e is not None and e.action is Action.NOTIFICATIONS]
            assert (entry.title, entry.enabled, entry.checked) == ("Show notifications", True, on)


def test_the_setting_is_on_by_default_and_kept_next_to_the_run_file(
    installation: Installation,
) -> None:
    path = tray.settings_path(installation)
    assert path == installation.run_file.parent / "tray.json"
    settings = tray.TraySettings.load(path)
    assert settings.notifications is True
    assert not path.exists(), "nothing is written before the user chooses"

    assert settings.toggle() is False
    assert tray.TraySettings.load(path).notifications is False
    if os.name == "posix":
        assert path.stat().st_mode & 0o777 == 0o600
    assert settings.toggle() is True
    assert tray.TraySettings.load(path).notifications is True


@pytest.mark.parametrize("content", [b"", b"[]", b"\xff\xfe", b'{"notifications": "no"}'])
def test_a_broken_setting_reads_as_on(tmp_path: Path, content: bytes) -> None:
    path = tmp_path / "tray.json"
    path.write_bytes(content)
    assert tray.TraySettings.load(path).notifications is True


def test_a_setting_that_cannot_be_written_stays_as_it_was(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tray, "_is_link", lambda _path: True)
    settings = tray.TraySettings.load(tmp_path / "tray.json")
    with pytest.raises(OSError, match="symbolic links"):
        settings.toggle()
    assert settings.notifications is True
    assert list(tmp_path.iterdir()) == []
