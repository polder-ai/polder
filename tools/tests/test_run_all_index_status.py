"""run-all's status of index runs: how a run ended and how many files failed (#412).

Offline: children are fakes, and the agent is a stub HTTP server on 127.0.0.1.

    uv run pytest tools/tests/test_run_all_index_status.py -q
"""

from __future__ import annotations

import http.server
import json
import threading
import time
from collections.abc import Callable
from typing import Any

import pytest

from polder_sdk.agent_contract import INDEX_RUN_STATES

from .test_run_all_control import (  # noqa: F401 - `children` and `index_marker` are fixtures
    AGENT,
    INDEX,
    _control,
    _pipeline,
    _spec,
    children,
    index_marker,
    run_all,
)

KEY = "POLDER_EXAMPLE_API_KEY"


def _run(run_id: int | str, state: str, failed: int = 0) -> dict[str, Any]:
    return {"id": run_id, "state": state, "files_failed": failed, "error": "offer.docx is broken"}


class Agent:
    """The agent's side: ``run`` is what GET /v1/status names; ``on_start`` runs on a POST."""

    def __init__(self) -> None:
        self.run: dict[str, Any] | None = None
        self.code = 200
        self.answer = "started"
        self.on_start: Callable[[], None] = lambda: None
        self.asked: list[str] = []
        self.port = 0


@pytest.fixture
def agent(monkeypatch):
    stub = Agent()

    class Handler(http.server.BaseHTTPRequestHandler):
        def _reply(self, code: int, body: dict[str, Any]) -> None:
            raw = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            stub.asked.append(self.path)
            self._reply(stub.code, {"index": {"run": stub.run}})

        def do_POST(self):
            stub.on_start()
            self._reply(200, {"status": stub.answer})

        def log_message(self, *args):
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    stub.port = server.server_address[1]
    monkeypatch.setattr(run_all, "INDEX_POLL_S", 0.01)
    yield stub
    server.shutdown()
    server.server_close()


def _entry(control) -> dict[str, Any]:
    (entry,) = control.status()[1]["index"]
    return entry


def _until(check: Callable[[], bool], timeout_s: float = 10.0) -> None:
    deadline = time.monotonic() + timeout_s
    while not check():
        assert time.monotonic() < deadline, "it did not happen in time"
        time.sleep(0.01)


def _followers() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name.startswith("index-status-")]


@pytest.fixture(autouse=True)
def _no_follower_is_left(monkeypatch):
    controls: list[Any] = []
    real = run_all.SupervisorControl.__init__

    def init(self, *args, **kwargs):
        real(self, *args, **kwargs)
        controls.append(self)

    monkeypatch.setattr(run_all.SupervisorControl, "__init__", init)
    yield
    for control in controls:
        control.begin_stop()
    _until(lambda: not _followers())


def test_the_states_are_those_of_the_agent_contract():
    assert run_all.INDEX_RUN_STATES == INDEX_RUN_STATES


def test_a_run_through_the_agent_is_followed_until_it_ends(children, agent, monkeypatch):  # noqa: F811
    monkeypatch.setenv(KEY, "k-123")
    agent.run = _run(4, "failed", 9)  # the previous run: never taken for the new one
    control = _control(children, [_spec(AGENT, agent.port, index=INDEX)])

    assert control.index()[0] == 202
    polls = len(agent.asked)
    _until(lambda: len(agent.asked) > polls + 2)
    assert _entry(control)["state"] == "started"
    assert "files_failed" not in _entry(control)

    agent.run = _run(5, "running", 1)
    _until(lambda: _entry(control)["state"] == "running")
    assert "files_failed" not in _entry(control), "only once the run has ended"

    agent.run = _run(5, "finished", 3)
    _until(lambda: _entry(control)["state"] == "finished")
    entry = _entry(control)
    assert (entry["via"], entry["files_failed"]) == ("agent", 3)
    assert set(entry) == {"service", "via", "state", "at", "files_failed"}, "no error text"
    assert set(agent.asked) == {"/v1/status"}
    _until(lambda: not _followers())


def test_a_run_that_was_going_already_is_followed_too(children, agent, monkeypatch):  # noqa: F811
    monkeypatch.setenv(KEY, "k-123")
    agent.run, agent.answer = _run(4, "running"), "already-running"
    control = _control(children, [_spec(AGENT, agent.port, index=INDEX)])

    control.index()
    agent.run = _run(4, "failed")

    _until(lambda: _entry(control)["state"] == "failed")


def test_a_pipeline_run_gets_the_count_its_exit_code_cannot_give(
    children,  # noqa: F811
    agent,
    monkeypatch,
):
    monkeypatch.delenv(KEY, raising=False)
    _pipeline(monkeypatch, [])
    started, _events, _honors = children
    control = _control(children, [_spec(AGENT, agent.port, index=INDEX)])

    control.index()
    assert _entry(control)["state"] == "running"
    agent.run = _run("first", "finished", 2)
    started[-1].rc = 0
    control.tick()

    _until(lambda: "files_failed" in _entry(control))
    entry = _entry(control)
    assert (entry["state"], entry["rc"], entry["files_failed"]) == ("done", 0, 2)
    assert entry["at"]


def test_a_new_pipeline_run_does_not_show_the_previous_exit_code(children, monkeypatch):  # noqa: F811
    monkeypatch.delenv(KEY, raising=False)
    monkeypatch.setattr(run_all, "agent_index_run", lambda port: None)
    _pipeline(monkeypatch, [])
    started, _events, _honors = children
    control = _control(children, [_spec(AGENT, 7777, index=INDEX)])
    control.index()
    started[-1].rc = 1
    control.tick()
    assert _entry(control)["rc"] == 1

    control.index()
    started[-1].rc = 0  # ended, but tick() has not looked yet

    assert _entry(control)["rc"] is None


@pytest.mark.parametrize(
    "run",
    [
        {"id": 5, "state": "exploded", "files_failed": 1},
        {"id": 5, "state": ["finished"], "files_failed": 1},
        {"id": 5, "state": "finished", "files_failed": True},
        {"id": None, "state": "finished", "files_failed": 1},
        "finished",
    ],
)
def test_a_status_off_the_contract_is_no_answer(agent, run):
    agent.run = run
    assert run_all.agent_index_run(agent.port) is None


def test_an_agent_without_a_usable_status_is_not_followed(children, agent, monkeypatch):  # noqa: F811
    monkeypatch.setenv(KEY, "k-123")
    agent.code = 500
    control = _control(children, [_spec(AGENT, agent.port, index=INDEX)])

    assert control.index()[0] == 202

    assert not _followers()
    assert _entry(control)["state"] == "started"


def test_a_run_that_never_shows_up_is_given_up(children, agent, monkeypatch):  # noqa: F811
    monkeypatch.setenv(KEY, "k-123")
    monkeypatch.setattr(run_all, "INDEX_APPEAR_S", 0.05)
    control = _control(children, [_spec(AGENT, agent.port, index=INDEX)])

    control.index()

    _until(lambda: not _followers())
    assert _entry(control)["state"] == "started"


def test_a_stop_ends_the_following(children, agent, monkeypatch):  # noqa: F811
    monkeypatch.setenv(KEY, "k-123")
    agent.on_start = lambda: setattr(agent, "run", _run(1, "running"))
    control = _control(children, [_spec(AGENT, agent.port, index=INDEX)])
    control.index()
    _until(lambda: _entry(control)["state"] == "running")

    control.begin_stop()

    _until(lambda: not _followers())
