"""Tests for the setup routes of run-all's control channel: /jobs and /reload (#48, ADR 0015).

Offline: the channel listens on 127.0.0.1 on a free port; the controller is a fake that records
what reaches it.

    uv run pytest tools/tests/test_control_channel_jobs.py -q
"""

from __future__ import annotations

import http.client
import json
from typing import Any

import pytest

from control_channel import MAX_BODY_BYTES, ControlChannel

TOKEN = "secret-token-456"
JOB_ID = "0123456789abcdef"


class SetupController:
    """A controller with the setup routes."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []

    def status(self) -> tuple[int, dict[str, Any]]:
        return 200, {"mode": "setup"}

    def stop(self, reason: str) -> tuple[int, dict[str, Any]]:
        return 200, {}

    def index(self, retry_failed: bool = False) -> tuple[int, dict[str, Any]]:
        return 409, {}

    def submit_job(self, kind: str, args: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        self.calls.append(("submit", (kind, args)))
        return 202, {"id": JOB_ID, "kind": kind, "state": "running"}

    def job(self, job_id: str) -> tuple[int, dict[str, Any]]:
        self.calls.append(("job", job_id))
        return 200, {"id": job_id, "state": "running"}

    def cancel_job(self, job_id: str) -> tuple[int, dict[str, Any]]:
        self.calls.append(("cancel", job_id))
        return 200, {"id": job_id, "state": "cancelled"}

    def reload(self) -> tuple[int, dict[str, Any]]:
        self.calls.append(("reload", None))
        return 200, {"status": "reloaded"}


class OldController:
    """A controller from before the setup routes: status, stop, and index only."""

    def status(self) -> tuple[int, dict[str, Any]]:
        return 200, {}

    def stop(self, reason: str) -> tuple[int, dict[str, Any]]:
        return 200, {}

    def index(self, retry_failed: bool = False) -> tuple[int, dict[str, Any]]:
        return 409, {}


@pytest.fixture
def channel():
    opened = ControlChannel(SetupController(), token=TOKEN)
    opened.start()
    yield opened
    opened.close()


def _request(
    channel: ControlChannel,
    method: str,
    path: str,
    body: bytes | None = None,
    *,
    token: str | None = TOKEN,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, Any]]:
    connection = http.client.HTTPConnection("127.0.0.1", channel.port, timeout=5)
    sent = dict(headers or {})
    if token is not None:
        sent.setdefault("Authorization", f"Bearer {token}")
    if body is None and method == "POST":
        body = b""
    if body:
        sent.setdefault("Content-Type", "application/json")
    try:
        connection.request(method, path, body=body, headers=sent)
        response = connection.getresponse()
        answer = json.loads(response.read() or b"{}")
    finally:
        connection.close()
    return response.status, answer


def _json(value: Any) -> bytes:
    return json.dumps(value).encode("utf-8")


def test_a_job_request_reaches_the_controller_with_its_kind_and_args(channel):
    args = {"profile": "cpu-16gb", "accept_licenses": []}

    status, body = _request(
        channel, "POST", "/jobs", _json({"kind": "download-models", "args": args})
    )

    assert status == 202
    assert body == {"id": JOB_ID, "kind": "download-models", "state": "running"}
    assert channel.controller.calls == [("submit", ("download-models", args))]


def test_args_may_be_left_out(channel):
    status, _ = _request(channel, "POST", "/jobs", _json({"kind": "hardware"}))

    assert status == 202
    assert channel.controller.calls == [("submit", ("hardware", {}))]


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"not json",
        b"[1, 2]",
        _json({"args": {}}),
        _json({"kind": 7}),
        _json({"kind": "hardware", "args": []}),
        _json({"kind": "hardware", "extra": 1}),
        b"\xff\xfe",
    ],
    ids=["empty", "junk", "list", "no-kind", "kind-not-text", "args-list", "extra-key", "binary"],
)
def test_a_malformed_job_request_is_a_bad_request(channel, raw):
    status, body = _request(channel, "POST", "/jobs", raw)

    assert status == 400
    assert body["error"]
    assert channel.controller.calls == []


def test_job_status_and_cancel_reach_the_controller(channel):
    assert _request(channel, "GET", f"/jobs/{JOB_ID}")[0] == 200
    assert _request(channel, "POST", f"/jobs/{JOB_ID}/cancel")[0] == 200

    assert channel.controller.calls == [("job", JOB_ID), ("cancel", JOB_ID)]


@pytest.mark.parametrize("path", ["/jobs/../status", "/jobs/XYZ", "/jobs/", "/jobs/abc/stop"])
def test_a_job_path_that_is_no_job_id_is_not_found(channel, path):
    status, _ = _request(channel, "GET", path)

    assert status == 404
    assert channel.controller.calls == []


def test_reload_reaches_the_controller(channel):
    assert _request(channel, "POST", "/reload") == (200, {"status": "reloaded"})
    assert channel.controller.calls == [("reload", None)]


def test_the_setup_routes_need_their_method(channel):
    assert _request(channel, "GET", "/reload")[0] == 405
    assert _request(channel, "GET", "/jobs")[0] == 405
    assert _request(channel, "POST", f"/jobs/{JOB_ID}", b"")[0] == 405
    assert channel.controller.calls == []


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("POST", "/jobs", _json({"kind": "hardware"})),
        ("GET", f"/jobs/{JOB_ID}", None),
        ("POST", f"/jobs/{JOB_ID}/cancel", None),
        ("POST", "/reload", None),
    ],
)
def test_the_setup_routes_refuse_a_request_without_the_token(channel, method, path, body):
    status, answer = _request(channel, method, path, body, token=None)

    assert status == 401
    assert channel.controller.calls == []
    assert TOKEN not in json.dumps(answer)


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [("POST", "/jobs", _json({"kind": "hardware"})), ("POST", "/reload", None)],
)
def test_the_setup_routes_refuse_a_browser_even_with_the_token(channel, method, path, body):
    status, _ = _request(channel, method, path, body, headers={"Origin": "http://127.0.0.1:3000"})

    assert status == 403
    assert channel.controller.calls == []


@pytest.mark.parametrize("send_body", [False, True], ids=["headers-only", "with-body"])
def test_a_job_body_over_the_cap_is_refused_unread(channel, send_body):
    # The refusal comes before the body is read. A client that sent only the headers must get
    # the 413. A client that has already sent the body may then see the 413 or, once the server
    # closes with data unread, a connection reset: Windows (ConnectionAbortedError /
    # ConnectionResetError) and Linux both do that, and which one arrives first is a race.
    # Either way the controller must not be reached and the channel must keep serving.
    size = MAX_BODY_BYTES + 1
    connection = http.client.HTTPConnection("127.0.0.1", channel.port, timeout=10)
    status = None
    try:
        connection.putrequest("POST", "/jobs")
        connection.putheader("Authorization", f"Bearer {TOKEN}")
        connection.putheader("Content-Type", "application/json")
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


def test_a_controller_without_setup_routes_answers_not_found():
    opened = ControlChannel(OldController(), token=TOKEN)
    opened.start()
    try:
        assert _request(opened, "POST", "/jobs", _json({"kind": "hardware"}))[0] == 404
        assert _request(opened, "POST", "/reload")[0] == 404
        assert _request(opened, "GET", "/status")[0] == 200
    finally:
        opened.close()


def test_a_failing_setup_route_answers_500_without_details(channel, monkeypatch):
    def explode(kind: str, args: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        raise RuntimeError("a detail that must not reach the client")

    monkeypatch.setattr(channel.controller, "submit_job", explode)

    status, body = _request(channel, "POST", "/jobs", _json({"kind": "hardware"}))

    assert status == 500
    assert body == {"error": "RuntimeError"}


def test_a_long_non_ascii_path_and_every_license_fit_in_the_body(channel):
    path = "/" + "é" * 1023  # 1024 characters; JSON escapes each as é
    licenses = [f"License-{n:02d}-" + "x" * 100 for n in range(32)]

    assert len(_json({"kind": "import-pack", "args": {"path": path}})) > 4096
    assert (
        _request(channel, "POST", "/jobs", _json({"kind": "import-pack", "args": {"path": path}}))[
            0
        ]
        == 202
    )
    body = _json({"kind": "download-models", "args": {"profile": "p", "accept_licenses": licenses}})
    assert _request(channel, "POST", "/jobs", body)[0] == 202
    assert [kind for _call, (kind, _args) in channel.controller.calls] == [
        "import-pack",
        "download-models",
    ]
