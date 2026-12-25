"""Tests for run-all's control channel and stop protocol (ADR 0015).

Offline: the channel listens on 127.0.0.1 on a free port; the controller and every service are
fakes.

    uv run pytest tools/tests/test_control_channel.py -q
"""

from __future__ import annotations

import http.client
import json
import socket
import time
from typing import Any

import pytest

import control_channel
from control_channel import ControlChannel, ParentWatch, StopReport, stop_in_order
from polder_sdk.runfile import channel_proof


class FakeController:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def status(self) -> tuple[int, dict[str, Any]]:
        self.calls.append("status")
        return 200, {"services": []}

    def stop(self, reason: str) -> tuple[int, dict[str, Any]]:
        self.calls.append(f"stop:{reason}")
        return 200, {"status": "stopped", "report": StopReport(clean=["api"]).to_dict()}

    def index(self, retry_failed: bool = False) -> tuple[int, dict[str, Any]]:
        self.calls.append("index:retry" if retry_failed else "index")
        raise RuntimeError("index exploded")


@pytest.fixture
def channel():
    controller = FakeController()
    opened = ControlChannel(controller, token="secret-token-123")
    opened.start()
    yield opened
    opened.close()


def _request(
    channel: ControlChannel,
    method: str,
    path: str,
    *,
    token: str | None = "secret-token-123",
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
) -> tuple[int, dict[str, Any]]:
    connection = http.client.HTTPConnection("127.0.0.1", channel.port, timeout=5)
    sent = dict(headers or {})
    if token is not None:
        sent.setdefault("Authorization", f"Bearer {token}")
    if body is None:
        body = b"" if method == "POST" else None
    connection.request(method, path, body=body, headers=sent)
    response = connection.getresponse()
    body = json.loads(response.read() or b"{}")
    connection.close()
    return response.status, body


def test_status_with_the_token_reaches_the_controller(channel):
    assert _request(channel, "GET", "/status") == (200, {"services": []})
    assert channel.controller.calls == ["status"]


@pytest.mark.parametrize(
    "authorization",
    [None, "Bearer wrong-token", "Basic secret-token-123", "secret-token-123", "Bearer "],
)
def test_a_request_without_the_right_token_is_refused(channel, authorization):
    headers = {"Authorization": authorization} if authorization is not None else {}

    status, body = _request(channel, "POST", "/stop", token=None, headers=headers)

    assert status == 401
    assert channel.controller.calls == [], "nothing may happen without the token"
    assert "secret-token-123" not in json.dumps(body)


def test_the_token_is_compared_in_constant_time(monkeypatch):
    seen: list[tuple[bytes, bytes]] = []

    def compare(a: bytes, b: bytes) -> bool:
        seen.append((a, b))
        return a == b

    monkeypatch.setattr(control_channel.hmac, "compare_digest", compare)

    assert control_channel.token_matches("Bearer abc", "abc") is True
    assert seen == [(b"abc", b"abc")]


def test_a_browser_request_is_refused_even_with_the_token(channel):
    status, _ = _request(channel, "POST", "/stop", headers={"Origin": "https://example.com"})

    assert status == 403
    assert channel.controller.calls == []


def test_a_foreign_host_header_is_refused(channel):
    # DNS rebinding: a page on evil.example.test that resolves to 127.0.0.1.
    status, _ = _request(
        channel, "GET", "/status", headers={"Host": f"evil.example.test:{channel.port}"}
    )

    assert status == 403


def test_a_peer_that_is_not_loopback_is_refused(channel, monkeypatch):
    monkeypatch.setattr(control_channel, "is_loopback", lambda host: False)

    status, body = _request(channel, "GET", "/status")

    assert status == 403
    assert body == {"error": "loopback clients only"}
    assert channel.controller.calls == []


def test_the_channel_never_binds_beyond_loopback():
    with pytest.raises(ValueError, match="loopback"):
        ControlChannel(FakeController(), host="0.0.0.0")


def test_the_channel_listens_on_loopback_on_a_free_port(channel):
    assert channel.host == "127.0.0.1"
    assert channel.port > 0


def test_unknown_routes_and_methods_are_answered_without_the_controller(channel):
    assert _request(channel, "GET", "/nope")[0] == 404
    assert _request(channel, "GET", "/stop")[0] == 405
    assert channel.controller.calls == []


def test_a_failing_route_answers_500_and_the_channel_keeps_serving(channel):
    status, body = _request(channel, "POST", "/index")

    assert status == 500
    assert body == {"error": "RuntimeError"}
    assert _request(channel, "GET", "/status")[0] == 200


def test_index_takes_retry_failed_from_a_json_body_and_a_plain_run_without_one(channel):
    _request(channel, "POST", "/index", body=b'{"retry_failed": true}')
    _request(channel, "POST", "/index", body=b'{"retry_failed": false}')
    _request(channel, "POST", "/index")

    assert channel.controller.calls == ["index:retry", "index", "index"]


@pytest.mark.parametrize(
    "body",
    [b"[]", b"not json", b'{"retry_failed": "yes"}', b'{"retry_failed": 1}', b'{"other": true}'],
)
def test_an_index_body_that_is_not_retry_failed_is_refused_before_the_controller(channel, body):
    status, answer = _request(channel, "POST", "/index", body=body)

    assert status == 400
    assert "error" in answer
    assert channel.controller.calls == []


def test_stop_passes_the_reason_and_returns_the_report(channel):
    status, body = _request(channel, "POST", "/stop")

    assert status == 200
    assert body["report"]["clean"] == ["api"]
    assert channel.controller.calls == ["stop:polder stop"]


def test_the_token_is_never_logged_or_shown(channel, capsys):
    _request(channel, "GET", "/status")
    _request(channel, "GET", "/status", token="wrong")

    captured = capsys.readouterr()
    assert "secret-token-123" not in captured.out + captured.err
    assert captured.err == "", "no request line is logged"
    assert "secret-token-123" not in repr(channel)


def test_wait_idle_returns_once_no_request_is_answered(channel):
    assert channel.wait_idle(0.1) is True


@pytest.mark.parametrize("send_body", [False, True], ids=["headers-only", "with-body"])
def test_a_large_body_is_refused_unread(channel, send_body):
    # The refusal comes before the body is read. A client that sent only the headers must get
    # the 413. A client that has already sent the body may then see the 413 or, once the server
    # closes with data unread, a connection reset: Windows (ConnectionAbortedError /
    # ConnectionResetError) and Linux both do that, and which one arrives first is a race.
    # Either way the controller must not be reached and the channel must keep serving.
    size = control_channel.MAX_BODY_BYTES + 1
    connection = http.client.HTTPConnection("127.0.0.1", channel.port, timeout=10)
    status = None
    try:
        connection.putrequest("POST", "/stop")
        connection.putheader("Authorization", "Bearer secret-token-123")
        connection.putheader("Content-Length", str(size))
        connection.endheaders()
        if send_body:
            connection.send(b"x" * size)
        status = connection.getresponse().status
    except (ConnectionError, http.client.RemoteDisconnected):
        pass  # reset by the refusing server before the response could be read
    finally:
        connection.close()

    if send_body:
        assert status in (None, 413)
    else:
        assert status == 413
    assert channel.controller.calls == []
    assert _request(channel, "GET", "/status")[0] == 200, "the channel keeps serving"


# ---------------------------------------------------------------------------
# Stop protocol
# ---------------------------------------------------------------------------


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class FakeService:
    """Exits ``exit_after`` seconds after its clean stop; None = ignores it."""

    def __init__(self, name: str, clock: Clock, exit_after: float | None, running: bool = True):
        self.name = name
        self.clock = clock
        self.exit_after = exit_after
        self.asked_at: float | None = None
        self.killed_at: float | None = None
        self._running = running

    @property
    def running(self) -> bool:
        if not self._running or self.killed_at is not None:
            return False
        if self.asked_at is None or self.exit_after is None:
            return True
        return self.clock.now < self.asked_at + self.exit_after


def _stop(services, clock, grace=20.0, step=5.0, events=None):
    events = events if events is not None else []

    def clean(service):
        events.append(("clean", service.name, clock.now))
        service.asked_at = clock.now

    def hard(service):
        events.append(("kill", service.name, clock.now))
        service.killed_at = clock.now

    report = stop_in_order(
        services,
        grace_s=grace,
        step_s=step,
        clean_stop=clean,
        hard_stop=hard,
        reason="test",
        clock=clock,
        sleep=clock.sleep,
    )
    return report, events


def test_services_are_asked_the_last_of_the_inventory_first():
    clock = Clock()
    services = [FakeService(n, clock, exit_after=1.0) for n in ("inference", "fusion", "api")]

    report, events = _stop(services, clock)

    assert [name for kind, name, _ in events if kind == "clean"] == ["api", "fusion", "inference"]
    assert report.clean == ["api", "fusion", "inference"]
    assert report.killed == []


def test_each_service_may_finish_before_the_next_is_asked():
    clock = Clock()
    services = [FakeService("inference", clock, 1.0), FakeService("api", clock, 2.0)]

    _report, events = _stop(services, clock, step=5.0)

    asked = {name: at for kind, name, at in events if kind == "clean"}
    assert asked["api"] == 0.0
    assert asked["inference"] == pytest.approx(2.0, abs=0.11)


def test_a_slow_service_does_not_hold_up_the_next_beyond_the_step():
    clock = Clock()
    services = [FakeService("inference", clock, 1.0), FakeService("api", clock, None)]

    _report, events = _stop(services, clock, grace=20.0, step=3.0)

    asked = {name: at for kind, name, at in events if kind == "clean"}
    assert asked["inference"] == pytest.approx(3.0, abs=0.11)


def test_after_the_grace_period_what_still_runs_is_killed():
    clock = Clock()
    stubborn = FakeService("rerank", clock, exit_after=None)
    polite = FakeService("api", clock, exit_after=0.5)

    report, events = _stop([stubborn, polite], clock, grace=10.0, step=2.0)

    kills = [(name, at) for kind, name, at in events if kind == "kill"]
    assert kills == [("rerank", pytest.approx(10.0, abs=0.21))]
    assert report.clean == ["api"]
    assert report.killed == ["rerank"]
    assert "killed after the grace period: rerank" in report.summary()


def test_a_service_that_is_already_down_is_reported_not_signalled():
    clock = Clock()
    services = [FakeService("ollama", clock, 1.0, running=False), FakeService("api", clock, 1.0)]

    report, events = _stop(services, clock)

    assert report.not_running == ["ollama"]
    assert [name for _kind, name, _ in events] == ["api"]


def test_a_failing_clean_stop_still_ends_in_a_kill():
    clock = Clock()
    service = FakeService("api", clock, exit_after=None)

    def clean(_service):
        raise ProcessLookupError("gone")

    def hard(s):
        s.killed_at = clock.now

    report = stop_in_order(
        [service],
        grace_s=2.0,
        step_s=1.0,
        clean_stop=clean,
        hard_stop=hard,
        clock=clock,
        sleep=clock.sleep,
    )

    assert report.killed == ["api"]


# ---------------------------------------------------------------------------
# The parent going away
# ---------------------------------------------------------------------------


def test_the_parent_exiting_triggers_the_stop_once():
    alive = [True]
    stops: list[str] = []
    watch = ParentWatch(lambda: alive[0], lambda: stops.append("stop"))

    assert watch.check_once() is False
    alive[0] = False
    assert watch.check_once() is True
    assert stops == ["stop"]


def test_on_posix_the_parent_is_gone_once_this_process_is_re_parented(monkeypatch):
    monkeypatch.setattr(control_channel.os, "name", "posix")
    monkeypatch.setattr(control_channel.os, "getppid", lambda: 1)

    assert control_channel.parent_alive_check(4242)() is False
    assert control_channel.parent_alive_check(1)() is True


def test_on_windows_a_handle_to_the_parent_is_opened_at_start(monkeypatch):
    opened: list[int] = []

    def watch(pid):
        opened.append(pid)  # at start, not at the first check
        return lambda: pid == 77

    monkeypatch.setattr(control_channel.os, "name", "nt")
    monkeypatch.setattr(control_channel, "process_watch", watch)

    alive = control_channel.parent_alive_check(77)
    assert opened == [77]
    assert alive() is True
    assert control_channel.parent_alive_check(78)() is False


# ---------------------------------------------------------------------------
# Proof of the token, request hygiene
# ---------------------------------------------------------------------------


def _raw(channel, request: bytes) -> bytes:
    with socket.create_connection(("127.0.0.1", channel.port), timeout=5) as conn:
        conn.sendall(request)
        chunks = []
        while chunk := conn.recv(4096):
            chunks.append(chunk)
    return b"".join(chunks)


def test_every_answer_proves_the_token_even_a_refusal(channel):
    nonce = "0123456789abcdef" * 2
    expected = channel_proof("secret-token-123", nonce)

    connection = http.client.HTTPConnection("127.0.0.1", channel.port, timeout=5)
    connection.request("GET", "/status", headers={"X-Polder-Nonce": nonce})
    refused = connection.getresponse()
    refused.read()
    connection.close()

    assert refused.status == 401
    assert refused.getheader("X-Polder-Proof") == expected
    assert channel.controller.calls == []


def test_an_invalid_nonce_gets_no_proof(channel):
    connection = http.client.HTTPConnection("127.0.0.1", channel.port, timeout=5)
    connection.request("GET", "/status", headers={"X-Polder-Nonce": "not hex"})
    response = connection.getresponse()
    response.read()
    connection.close()

    assert response.getheader("X-Polder-Proof") is None


@pytest.mark.parametrize("length", ["\u0661\u0662", "-1", "1e3"])
def test_a_content_length_that_is_not_ascii_digits_is_a_bad_request(channel, length):
    answer = _raw(
        channel,
        (
            f"POST /stop HTTP/1.1\r\nHost: 127.0.0.1:{channel.port}\r\n"
            f"Authorization: Bearer secret-token-123\r\nContent-Length: {length}\r\n\r\n"
        ).encode(),
    )

    assert answer.startswith(b"HTTP/1.0 400") or answer.startswith(b"HTTP/1.1 400")
    assert channel.controller.calls == []


def test_a_slow_client_is_cut_off_at_the_deadline(monkeypatch):
    monkeypatch.setattr(control_channel._Handler, "deadline_s", 0.3)
    opened = ControlChannel(FakeController(), token="secret-token-123")
    opened.start()
    try:
        with socket.create_connection(("127.0.0.1", opened.port), timeout=5) as conn:
            conn.sendall(b"GET /status HTTP/1.1\r\n")  # and then nothing more
            started = time.monotonic()
            closed = conn.recv(4096)
            waited = time.monotonic() - started
    finally:
        opened.close()

    assert closed == b"", "the server closed the connection"
    assert waited < 3
    assert opened.controller.calls == []
