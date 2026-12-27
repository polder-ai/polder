"""The status icon's notifications (#412): what is worth one, once, and the switch in the menu.

Every poll is a fake: a run file's state and a status body, in the order an icon would see them.
The balloon itself (``Shell_NotifyIconW``) needs Windows and is not covered here.

uv run pytest packages/launcher/tests/test_tray_notifications.py -q
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

from polder_launcher import tray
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
